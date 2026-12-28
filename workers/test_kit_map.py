"""The map runs as the owner runs it, from a copy of the kit's scripts beside fixture settings, homes and hubs, with a
fake gh and a fake ps."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
STEPS = ["Plan", "Build", "Check", "Review", "Fix", "Merge", "Report"]
TOKEN = "synthetic-token-c3ludGhldGlj"
CODEX_CONFIG = f'''model = "gpt-test"
model_reasoning_effort = "low"
[mcp_servers.example.env]
API_TOKEN = "{TOKEN}"
'''
CLAUDE_SETTINGS = {"model": "claude-test", "env": {"API_TOKEN": TOKEN}}
ROW = '''kind = "cli"
version = "1.2.3"
version_cmd = "tool --version"
source = "https://example.org/tool"
why = "Synthetic."
conflicts = []
'''
# The only commands that the map may give gh, for one repo. The fake refuses any other.
GH = '''import json, sys
from pathlib import Path
here, args = Path(__file__).parent, sys.argv[1:]
with (here / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
github = json.loads((here / "github.json").read_text())
for repo, data in github.items():
    commands = {
        "milestones": ["api", f"repos/{repo}/milestones?state=all&per_page=100", "--paginate", "--slurp"],
        "issues": ["issue", "list", "--repo", repo, "--state", "all", "--limit", "1000000", "--json",
                   "state,milestone"],
        "prs": ["pr", "list", "--repo", repo, "--state", "merged", "--limit", "1000000", "--json",
                "number,body,mergedAt"]}
    for name, command in commands.items():
        if args == command:
            if name in data.get("down", ()):
                sys.exit("gh: Service Unavailable (HTTP 503)")
            print(json.dumps(data.get(name, [])))
            sys.exit()
sys.exit(f"unexpected gh command: {args}")
'''
PS = '''import sys
from pathlib import Path
if sys.argv[1:] != ["-axww", "-o", "pid=,ppid=,command="]:
    sys.exit(f"unexpected ps command: {sys.argv[1:]}")
listed = Path(__file__).parent / "processes"
print(listed.read_text() if listed.exists() else sys.exit("ps: operation not permitted"))
'''


def write_kit(kit, homes):
    """Copy the kit's scripts to kit, and write a stack and worker homes with values that the real kit does not use."""
    for folder in ("workers", "checks"):
        shutil.copytree(KIT / folder, kit / folder, ignore=shutil.ignore_patterns("test_*", "__pycache__"))
    codex, claude = homes / "codex home", homes / "claude home"
    codex.mkdir(parents=True)
    claude.mkdir()
    (codex / "config.toml").write_text(CODEX_CONFIG)
    (codex / "auth.json").write_text(json.dumps({"token": TOKEN}))
    (claude / "settings.json").write_text(json.dumps(CLAUDE_SETTINGS))
    (claude / ".credentials.json").write_text(json.dumps({"token": TOKEN}))
    (kit / "stack.toml").write_text(f'''schema = 1
worker_codex_home = "{codex}"
worker_claude_home = "{claude}"
claude_max_workers = 7
[[row]]
job = "build"
tool = "claude-code"
model = "opus-test"
effort = "medium"
{ROW}[[row]]
job = "build-option"
tool = "codex"
model = "latest"
model_reasoning_effort = "high"
{ROW}[[row]]
job = "plan-host"
tool = "claude-code"
{ROW}''')


def write_hub(hub, kit, repos):
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "hub.toml").write_text(f"kit = {json.dumps(str(kit))}\nkit_owner = {str(hub == kit.parent).lower()}\n"
                                  "[repos]\n" + "".join(f'"{repo}" = "{check}"\n' for repo, check in repos.items()))


class Tools:
    """The fake gh and ps, first on PATH: what GitHub has for each repo, and the processes that run."""

    def __init__(self, folder, repos):
        self.folder, self.listed = folder, []
        folder.mkdir()
        for name, script in (("gh", GH), ("ps", PS)):
            (folder / f"{name}.py").write_text(script)
            (folder / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{folder}/{name}.py" "$@"\n')
            (folder / name).chmod(0o755)
        self.github({repo: {} for repo in repos})
        self.run()

    def github(self, repos):
        (self.folder / "github.json").write_text(json.dumps(repos))

    def run(self, *commands):
        """List each command as a process. A command can be a pair with its parent's place in the list."""
        self.listed += commands
        rows = [command if isinstance(command, tuple) else (command, -99) for command in self.listed]
        (self.folder / "processes").write_text("".join(
            f"{100 + i:5} {100 + parent:5} {command}\n" for i, (command, parent) in enumerate(rows)))

    def calls(self):
        path = self.folder / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def use_tools(folder, monkeypatch, repos):
    monkeypatch.setenv("PATH", str(folder), prepend=":")
    return Tools(folder, repos)


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A kit in an owner hub, with one product hub of two repos."""
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    owner, product = tmp_path / "production", tmp_path / "product hub"
    kit = owner / "agent-kit"
    write_kit(kit, tmp_path)
    write_hub(owner, kit, {"team/agent-kit": "check"})
    write_hub(product, kit, {"octo/site": "ci", "octo/api": "unit | lint"})
    (owner / "hubs.toml").write_text(f"hubs = {json.dumps([str(owner), str(product)])}")
    return kit


@pytest.fixture
def tools(kit, tmp_path, monkeypatch):
    return use_tools(tmp_path / "bin", monkeypatch, ["team/agent-kit", "octo/site", "octo/api"])


@pytest.fixture
def product(kit, tools):
    return kit.parent.parent / "product hub"


def run_map(kit, *args, cwd=None):
    return subprocess.run([sys.executable, str(kit / "workers/kit_map.py"), *map(str, args)], cwd=cwd or kit.parent,
                          capture_output=True, text=True)


def tables(text):
    """Each table as rows of cells with the header first, by its heading. A project's tables have its folder too."""
    found, project = {}, None
    for section in re.split(r"(?m)^(?=###)", text)[1:]:
        heading, _, body = section.partition("\n")
        level, _, title = heading.partition(" ")
        rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
                for line in body.splitlines() if line.startswith("|")]
        if not rows:
            project = title.removeprefix("Project ").strip("`")
            continue
        assert set(rows[1]) == {"---"} and {len(row) for row in rows} == {len(rows[0])}
        key = title if level == "###" else (project, title)
        assert key not in found
        found[key] = [rows[0], *rows[2:]]
    return found


def read_map(kit, *args, cwd=None):
    result = run_map(kit, *args, cwd=cwd)
    assert (result.returncode, result.stderr) == (0, "")
    return tables(result.stdout)


def loop(kit, column, *args, cwd=None):
    """One column of the loop's table, by step."""
    head, *rows = read_map(kit, *args, cwd=cwd)["The loop"]
    return {row[0]: row[head.index(column)] for row in rows}


def models(kit):
    return loop(kit, "Model")


def now(kit, *args, cwd=None):
    """The steps that work on something now."""
    return {step: cell for step, cell in loop(kit, "Now", *args, cwd=cwd).items() if cell != "-"}


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def python(script, *args):
    return " ".join(["/opt/tools/Python.app/Contents/MacOS/Python", str(script), *map(str, args)])


def work_item(kit, repo, item, *actions, name="ab12_cd3", run="autopilot-2026-12-27"):
    """Write what a running autopilot step leaves in the logs of a repo's checkout. Return the step's command."""
    logs = repo.with_name(f"{repo.name}-wt") / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{run}-{item}-item-{name}.log").touch()
    with (logs / f"{run}.tsv").open("a") as rows:
        rows.writelines(f"2026-12-27T08:00:00+00:00\t{row}\treason\tevidence\n"
                        for row in (f"{item}\t{action}" if "\t" not in action else action for action in actions))
    return python(kit / "workers/autopilot.py", "--work-item", logs / f"item-{name}")


def milestone(number, title, state="open"):
    # GitHub's own counts include PRs, so the map must not show them.
    return {"number": number, "title": title, "state": state, "open_issues": 70, "closed_issues": 80}


def issues(number, *states):
    return [{"state": state, "milestone": number and {"number": number, "title": "x"}} for state in states]


def merged(*prs):
    """PRs as gh lists them, the newest number first. They are given as (number, body), in the order of their merges."""
    return sorted(({"number": number, "body": body, "mergedAt": f"2026-12-{day:02}T08:00:00Z"}
                   for day, (number, body) in enumerate(prs, 1)), key=lambda pr: pr["number"], reverse=True)


# Item 1: which hubs the map shows


def test_map_shows_the_current_hub(kit, tools, product):
    nested = product / "notes/today"
    nested.mkdir(parents=True)
    result = run_map(kit, cwd=nested)
    assert (result.returncode, result.stderr) == (0, "")
    found = tables(result.stdout)
    assert list(found) == [(str(product), "Project phases"), (str(product), "Who did the work"), "The loop"]
    assert {row[0] for key in list(found)[:2] for row in found[key][1:]} == {"octo/site", "octo/api"}
    assert "team/agent-kit" not in result.stdout
    [limit] = [line for line in result.stdout.splitlines() if "claude_max_workers" in line]
    assert "7" in limit


def test_hub_option_maps_another_hub(kit, tools, product, tmp_path):
    for cwd in (kit.parent, tmp_path):
        assert [key for key in read_map(kit, "--hub", product, cwd=cwd) if key != "The loop"] == [
            (str(product), "Project phases"), (str(product), "Who did the work")]
    assert list(read_map(kit, "--hub", "product hub", cwd=tmp_path))[0] == (str(product), "Project phases")


def test_all_maps_every_registered_hub_with_one_loop(kit, tools, product, tmp_path):
    result = run_map(kit, "--all", cwd=tmp_path)
    assert (result.returncode, result.stderr) == (0, "")
    assert list(tables(result.stdout)) == [
        (str(hub), title) for hub in (kit.parent, product) for title in ("Project phases", "Who did the work")
    ] + ["The loop"]
    assert result.stdout.count("### The loop") == 1


def test_outside_a_hub_the_error_names_both_options(kit, tools, tmp_path):
    result = run_map(kit, cwd=tmp_path)
    assert (result.returncode, result.stdout) == (1, "")
    [line] = result.stderr.splitlines()
    assert line.startswith("kit_map: ") and "--hub DIR" in line and "--all" in line
    assert tools.calls() == []


@pytest.mark.parametrize(("content", "reason"), [(None, "hub.toml is missing"), ("repos = [", "Invalid value")])
def test_a_named_hub_that_cannot_be_read_exits_1(kit, tools, tmp_path, content, reason):
    folder = tmp_path / "other"
    folder.mkdir()
    if content:
        (folder / "hub.toml").write_text(content)
    result = run_map(kit, "--hub", folder)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.startswith("kit_map: ") and str(folder) in result.stderr and reason in result.stderr


@pytest.mark.parametrize(("fault", "reason"), [
    ("no folder", "hub folder is missing"), ("no hub.toml", "hub.toml is missing"),
    ("repos = [", "Invalid value"), ("kit_owner = true", "hub.toml needs a [repos] table"),
])
def test_an_unreadable_hub_keeps_the_others(kit, tools, product, fault, reason):
    owner, broken = kit.parent, kit.parent.parent / "broken hub"
    (owner / "hubs.toml").write_text(f"hubs = {json.dumps([str(owner), str(broken), str(product)])}")
    if fault != "no folder":
        broken.mkdir()
        if fault != "no hub.toml":
            (broken / "hub.toml").write_text(fault)
    result = run_map(kit, "--all")
    assert (result.returncode, result.stderr) == (0, "")
    found = tables(result.stdout)
    assert {key[0] for key in found if key != "The loop"} == {str(owner), str(product)}
    assert [row[0] for row in found["The loop"][1:]] == STEPS
    section = result.stdout.split(f"### Project `{broken}`\n", 1)[1].split("\n###", 1)[0]
    assert section.strip().startswith("Unreadable: ") and reason in section and "Errno" not in section


@pytest.mark.parametrize("registry", [None, "hubs = 3"])
def test_an_unreadable_registry_keeps_the_loop(kit, tools, registry):
    path = kit.parent / "hubs.toml"
    path.unlink()
    if registry:
        path.write_text(registry)
    result = run_map(kit, "--all")
    assert (result.returncode, result.stderr) == (0, "")
    assert list(tables(result.stdout)) == ["The loop"]
    [line] = [line for line in result.stdout.splitlines() if str(path) in line]
    assert "unreadable: " in line


# Item 2: project phases


def test_phases_come_from_milestones_in_the_order_of_their_numbers(kit, tools, product):
    """GitHub lists milestones by due date, over several pages. Issue #155: the first open one is now."""
    tools.github({"octo/api": {"issues": issues(None, "OPEN", "CLOSED", "OPEN")}, "octo/site": {
        "milestones": [[milestone(12, "Launch"), milestone(3, "Beta | public")],
                       [milestone(1, "Draft", "closed"), milestone(4, "Pilot", "closed"), milestone(5, "Polish")]],
        "issues": [*issues(1, "CLOSED", "CLOSED"), *issues(3, "OPEN", "CLOSED", "OPEN"), *issues(4, "CLOSED"),
                   *issues(12, "OPEN"), *issues(None, "OPEN", "CLOSED")]}})
    assert read_map(kit, cwd=product)[str(product), "Project phases"] == [
        ["Repo", "Phase", "Issues", "State"],
        ["octo/site", "Draft", "2 of 2 closed", "finished"],
        ["octo/site", r"Beta \| public", "1 of 3 closed", "now"],
        ["octo/site", "Pilot", "1 of 1 closed", "finished"],
        ["octo/site", "Polish", "0 of 0 closed", "next"],
        ["octo/site", "Launch", "0 of 1 closed", "next"],
        ["octo/site", "Open issues without a phase", "1", "-"],
        ["octo/api", "none set", "-", "-"],
        ["octo/api", "Open issues without a phase", "2", "-"],
    ]


# Item 3: the loop


def test_loop_shows_the_seven_steps(kit, tools):
    head, *rows = read_map(kit)["The loop"]
    assert head == ["Step", "Who", "Model", "Now"]
    assert rows == [
        ["Plan", "the owner with claude-code", "claude-code session model", "-"],
        ["Build", "claude-code worker; option: codex", "opus-test, medium effort; option: latest (gpt-test), high effort",
         "-"],
        ["Check", "GitHub Actions", "no model", "-"],
        ["Review", "codex reviewer", "gpt-test, low effort", "-"],
        ["Fix", "claude-code worker", "opus-test, medium effort", "-"],
        ["Merge", "script", "no model", "-"],
        ["Report", "script", "no model", "-"],
    ]


def test_models_follow_the_stack(kit, tools):
    """With Codex as the default engine, the home's model stands beside the build row's, and Fix follows Build."""
    stack = kit / "stack.toml"
    edit(stack, '"build"', '"swap"')
    edit(stack, '"build-option"', '"build"')
    edit(stack, '"swap"', '"build-option"')
    found = models(kit)
    assert found["Build"] == "latest (gpt-test), high effort; option: opus-test, medium effort"
    assert found["Fix"] == "latest (gpt-test), high effort"
    rows = re.split(r"(?=\[\[row\]\])", stack.read_text())
    stack.write_text("".join(row for row in rows if '"build-option"' not in row))
    assert models(kit)["Build"] == "latest (gpt-test), high effort"


def test_claude_reviewer_shows_its_home_model(kit, tools):
    edit(kit / "workers/autopilot.py", 'DEFAULT_REVIEWER = "codex"', 'DEFAULT_REVIEWER = "claude"')
    assert models(kit)["Review"] == "claude-test"
    settings = kit.parent.parent / "claude home/settings.json"
    settings.write_text(json.dumps({"env": {"API_TOKEN": TOKEN}}))
    assert models(kit)["Review"] == "home default"
    settings.unlink()
    assert models(kit)["Review"] == "home default"
    settings.write_text(f'{{"env": "{TOKEN}"')
    assert models(kit)["Review"] == "settings.json unreadable"


@pytest.mark.parametrize(("config", "option", "review"), [
    (None, "latest", "home default"),
    ('model_reasoning_effort = "low"\n', "latest", "home default, low effort"),
    ('model = "gpt-test"\n', "latest (gpt-test)", "gpt-test"),
    (f'model = "{TOKEN}\n', "latest (config.toml unreadable)", "config.toml unreadable"),
    (f'[model]\ntoken = "{TOKEN}"\n', "latest", "home default"),
], ids=["missing", "no-model", "no-effort", "invalid", "table"])
def test_codex_home_without_a_usable_model(kit, tools, config, option, review):
    path = kit.parent.parent / "codex home/config.toml"
    path.unlink()
    if config is not None:
        path.write_text(config)
    result = run_map(kit)
    assert (result.returncode, result.stderr) == (0, "") and TOKEN not in result.stdout
    found = {row[0]: row[2] for row in tables(result.stdout)["The loop"][1:]}
    assert found["Build"] == f"opus-test, medium effort; option: {option}, high effort"
    assert found["Review"] == review


@pytest.mark.parametrize(("item", "actions", "step"), [
    ("issue#10", ["launch", "started"], "Build"),
    ("issue#10", ["launch", "started", "wait"], "Build"),  # the queue adds a wait row for an issue whose worker runs
    ("pr#90", ["review", "started", "lens"], "Review"),
    ("pr#90", ["fix", "push", "review", "started"], "Review"),
    ("pr#90", ["review", "started", "notes", "fix", "label"], "Fix"),
    ("pr#90", ["update", "started", "label"], "Fix"),
    ("pr#90", ["merge", "started"], "Merge"),
    ("pr#90", ["review", "started", "wait"], "Merge"),  # an approved PR waits for its check on the updated head
    ("pr#90", ["review", "started", "pr#91\tfix"], "Review"),  # another item's row
])
def test_now_names_the_item_of_a_running_autopilot_step(kit, tools, product, item, actions, step):
    tools.run(work_item(kit, product / "site", item, *actions))
    kind, number = item.split("#")
    label = f"octo/site {'PR' if kind == 'pr' else 'issue'} #{number}"
    assert now(kit, cwd=product) == {step: label}
    assert now(kit) == {} and now(kit, "--all") == {step: label}


def test_now_reads_the_log_of_the_run_that_started_the_step(kit, tools, product):
    """A second run on one day has a log of its own. A step that ended has no process, although its log stays."""
    work_item(kit, product / "site", "pr#90", "review", name="ended")
    tools.run(work_item(kit, product / "site", "pr#90", "fix", name="later", run="autopilot-2026-12-27-1"),
              work_item(kit, product / "api", "pr#90", "review"))
    assert now(kit, cwd=product) == {"Fix": "octo/site PR #90", "Review": "octo/api PR #90"}


def test_a_step_without_a_readable_log_is_still_named(kit, tools, product):
    tools.run(work_item(kit, product / "site", "pr#90"))
    result = run_map(kit, cwd=product)
    assert (result.returncode, result.stderr) == (0, "")
    [line] = [line for line in result.stdout.splitlines() if "PR #90" in line]
    assert "octo/site PR #90" in line and not line.startswith("|")
    for log in (product / "site-wt/logs").iterdir():
        log.unlink()
    assert now(kit, cwd=product) == {}


def test_now_names_the_issues_of_workers_started_by_hand(kit, tools, product):
    launcher, site = kit / "workers/run_workers.py", product / "site"
    tools.run(python(launcher, "--repo", site, "12", "15", "--pstack", "15", "--engine", "codex"),
              python(launcher, "--repo", product / "api", "--dry-run", "3"),
              f"/bin/zsh -c {python(launcher, '--repo', site, '77')}",
              f"grep {launcher} --repo {site} 78",
              # The engine of a launch from the hub folder, with a relative --repo
              python(launcher, "--repo", "api", "4"),
              f"claude -p --verbose --add-dir {product}/api-wt/4-add-users --name {product}/api-wt/4-add-users",
              f"codex exec -C {site}-wt/12-new-menu -o {site}-wt/logs/12.result.md -",
              # A fix round's worker, in the step's own folder
              f"claude -p --name {site}-wt/logs/item-ab12/worktree")
    assert now(kit, cwd=product) == {"Build": "octo/site issue #12, octo/site issue #15, octo/api issue #4"}
    assert now(kit) == {}


def test_now_names_the_pr_that_the_merge_tool_works_on(kit, tools, product):
    tools.run(python(kit / "workers/merge_pr.py", "--repo", "Octo/Site", "--pr", "31", "--check", "ci"))
    assert now(kit, cwd=product) == {"Merge": "octo/site PR #31"}


@pytest.mark.parametrize("target", ["path", "relative"])
def test_a_running_autopilot_replaces_the_engine_and_the_reviewer(kit, tools, product, target):
    """A relative --repo does not name its checkout, but the autopilot's running steps do."""
    repo = product / "site" if target == "path" else "site"
    tools.run(python(kit / "workers/autopilot.py", "--repo", repo, "--hours", "8", "--reviewer", "claude",
                     "--engine=codex"))
    tools.run((work_item(kit, product / "site", "pr#90", "review"), 0))
    who, model = loop(kit, "Who", cwd=product), loop(kit, "Model", cwd=product)
    assert who["Build"] == who["Fix"] == "codex worker" and who["Review"] == "claude reviewer"
    assert model["Build"] == model["Fix"] == "latest (gpt-test), high effort" and model["Review"] == "claude-test"
    assert "It runs now for octo/site." in run_map(kit, cwd=product).stdout
    assert loop(kit, "Who")["Review"] == "codex reviewer" and "It runs now" not in run_map(kit).stdout


def test_an_autopilot_without_options_and_a_preview_keep_the_defaults(kit, tools, product):
    default = loop(kit, "Who", cwd=product), loop(kit, "Model", cwd=product)
    tools.run(python(kit / "workers/autopilot.py", "--repo", product / "site", "--hours", "8"),
              python(kit / "workers/autopilot.py", "--repo", product / "api", "--engine", "codex", "--dry-run"))
    assert (loop(kit, "Who", cwd=product), loop(kit, "Model", cwd=product)) == default


def test_autopilots_that_differ_name_their_repos(kit, tools, product):
    script = kit / "workers/autopilot.py"
    tools.run(python(script, "--repo", kit, "--engine", "codex"),
              python(script, "--repo", product / "site", "--engine", "codex", "--reviewer", "claude"),
              python(script, "--repo", product / "api", "--engine", "claude", "--reviewer", "codex"))
    who, model = loop(kit, "Who", "--all"), loop(kit, "Model", "--all")
    assert who["Fix"] == "codex worker (team/agent-kit, octo/site); claude-code worker (octo/api)"
    assert model["Fix"] == ("latest (gpt-test), high effort (team/agent-kit, octo/site); "
                            "opus-test, medium effort (octo/api)")
    assert who["Review"] == "codex reviewer (team/agent-kit, octo/api); claude reviewer (octo/site)"


def test_an_engine_that_left_the_stack_keeps_the_map(kit, tools):
    stack = kit / "stack.toml"
    stack.write_text("".join(row for row in re.split(r"(?=\[\[row\]\])", stack.read_text())
                             if '"build-option"' not in row))
    tools.run(python(kit / "workers/autopilot.py", "--repo", kit, "--engine", "codex"))
    assert loop(kit, "Who")["Build"] == "codex worker" and models(kit)["Build"] == "no stack.toml row"


# Item 4: who did the work


def test_work_counts_the_last_merged_prs(kit, tools, product):
    worker = "Closes #4.\n\nWorker: {}.\n\nWorker usage: 9.8 min.\n\n## Worker report\n\nDone."
    bodies = [worker.format("claude -p"), worker.format("codex exec, pstack poteto-mode").replace("\n", "\r\n"),
              "Closes #5.\n\nMade by the session: the owner asked for it here.", "Closes #6.",
              "The line `Made by the session: <reason>` is missing.\nA Worker: did not do this.", ""]
    tools.github({"octo/site": {"prs": merged(*enumerate(reversed(bodies), 85))},
                  "octo/api": {"prs": merged((7, bodies[2]))}})
    assert read_map(kit, cwd=product)[str(product), "Who did the work"] == [
        ["Repo", "By a worker", "By the session", "No reason given"],
        ["octo/site", "2", "4", "3: #87, #86, #85"],
        ["octo/api", "0", "1", "0"],
    ]


def test_the_last_merged_prs_are_the_last_by_merge_time(kit, tools, product):
    """Review of PR #158: gh lists PRs by creation, so its first 20 can miss an old PR that merged today."""
    # 25 PRs. The two newest merged first and the oldest merged last, so #5 to #23 and #1 are the last 20.
    order, session = [25, 24, *range(2, 24), 1], {25, 24, 4, 5, 1}
    tools.github({"octo/site": {"prs": merged(*((n, "Closes #40." if n in session else "Worker: claude -p.")
                                               for n in order))}, "octo/api": {}})
    assert read_map(kit, cwd=product)[str(product), "Who did the work"][1] == ["octo/site", "18", "2", "2: #1, #5"]


def test_the_launcher_writes_the_line_that_the_map_counts():
    assert 'Closes #{n}.\\n\\nWorker: {mode}.' in (KIT / "workers/run_workers.py").read_text(encoding="utf-8")


# Item 5: reads only, and what cannot be read


@pytest.mark.parametrize("down", [["milestones"], ["issues"], ["prs"], ["milestones", "issues", "prs"]])
def test_a_section_says_that_github_cannot_be_read(kit, tools, product, down):
    prs = merged((9, "Worker: claude -p."))
    tools.github({"octo/site": {"down": down, "prs": prs}, "octo/api": {"prs": prs}})
    tools.run(work_item(kit, product / "site", "pr#90", "review"))
    found = read_map(kit, cwd=product)
    unreadable = ["octo/site", "GitHub cannot be read: gh: Service Unavailable (HTTP 503)", "-", "-"]
    phases, work = found[str(product), "Project phases"], found[str(product), "Who did the work"]
    assert (unreadable in phases) == (down != ["prs"]) and (unreadable in work) == ("prs" in down)
    assert ["octo/api", "none set", "-", "-"] in phases and ["octo/api", "1", "0", "0"] in work
    assert [row[0] for row in found["The loop"][1:]] == STEPS and now(kit, cwd=product) == {"Review": "octo/site PR #90"}


def test_the_map_prints_without_gh_and_ps(kit, tools, product, monkeypatch):
    monkeypatch.setenv("PATH", str(product))
    result = run_map(kit, cwd=product)
    assert (result.returncode, result.stderr) == (0, "")
    found = tables(result.stdout)
    for title in ("Project phases", "Who did the work"):
        assert all(row[1].startswith("GitHub cannot be read: ") for row in found[str(product), title][1:])
    assert [(row[0], row[3]) for row in found["The loop"][1:]] == [(step, "unknown") for step in STEPS]


def test_processes_that_cannot_be_read_are_unknown(kit, tools):
    (tools.folder / "processes").unlink()
    result = run_map(kit)
    assert (result.returncode, result.stderr) == (0, "")
    assert {row[3] for row in tables(result.stdout)["The loop"][1:]} == {"unknown"}
    assert "ps: operation not permitted" in result.stdout


@pytest.mark.parametrize(("old", "new", "reason"), [
    (None, None, "No such file"), ("[[row]]", "[[row", "Expected"), ("whole", "row = 3", "at least one [[row]]"),
    ("schema = 1", "schema = 2", "schema must be 1"), ("schema = 1", "", "schema must be 1"),
    ('job = "build"\n', 'job = "other"\n', "unknown field 'model'"),
    ('job = "plan-host"\ntool = "claude-code"', 'job = "plan-host"\ntool = ""', "the plan-host row needs a tool"),
    ('job = "build"\ntool = "claude-code"\nmodel = "opus-test"\neffort = "medium"',
     'job = "other"\ntool = "claude-code"', "expected one build cli row"),
    ('job = "plan-host"', 'job = "other"', "expected one plan-host row"),
    ('tool = "codex"', 'tool = "other"', "build tool must be one of"),
    ('tool = "codex"', 'tool = ["codex"]', "a row has a value of the wrong type"),
    ('tool = "codex"', 'tool = "claude-code"', "must name different engines"),
    ('model = "opus-test"', "model = 3", "'model' must be str"),
    ('model = "latest"', 'model = "not a slug"', "'model' must be \"latest\" or an exact model slug"),
    ("claude_max_workers = 7", "claude_max_workers = 0", "claude_max_workers must be a positive integer"),
    ("claude_max_workers", "# claude_max_workers", "claude_max_workers is required"),
    ("worker_claude_home", "# worker_claude_home", "worker_claude_home is required"),
    ("worker_codex_home", "# worker_codex_home", "worker_codex_home must be an absolute path"),
    ("worker_codex_home", "other_home", "unknown top-level keys: ['other_home']"),
])
def test_an_invalid_stack_exits_1_with_one_line(kit, tools, old, new, reason):
    """Review of PR #146: the map printed for stacks that checks/stack_check.py rejects."""
    stack = kit / "stack.toml"
    if old is None:
        stack.unlink()
    elif old == "whole":
        stack.write_text(new)
    else:
        edit(stack, old, new)
    result = run_map(kit)
    assert (result.returncode, result.stdout) == (1, "")
    [line] = result.stderr.splitlines()
    assert line.startswith("kit_map: ") and str(stack) in line and reason in line


# Print each file that the map opens below the root, except the kit's scripts, and each process or connection it starts.
AUDIT = """import json, runpy, sys
root, scripts, checks, *options = sys.argv[1:]
def hook(event, args):
    if event == "open" and str(args[0]).startswith(root) and not str(args[0]).startswith((scripts, checks)):
        print("open", args[0], args[1], file=sys.stderr)
    elif event == "subprocess.Popen":
        print("run", json.dumps(args[1]), file=sys.stderr)
    elif event.startswith(("socket.", "os.exec", "os.fork", "os.posix_spawn", "os.system")):
        print(event, args, file=sys.stderr)
sys.path.insert(0, scripts)
sys.argv = [scripts + "/kit_map.py", *options]
sys.addaudithook(hook)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_map_only_reads_and_prints_no_other_key(kit, tools, product, reviewer):
    root = kit.parent.parent
    edit(kit / "workers/autopilot.py", 'DEFAULT_REVIEWER = "codex"', f'DEFAULT_REVIEWER = "{reviewer}"')
    tools.run(work_item(kit, product / "site", "pr#90", "review"), f"claude -p --settings {TOKEN}")

    def files():
        return {path: path.read_bytes() for path in root.rglob("*")
                if path.is_file() and path.name != "calls" and "__pycache__" not in path.parts}
    before = files()
    result = subprocess.run([sys.executable, "-c", AUDIT, str(root), str(kit / "workers"), str(kit / "checks"), "--all"],
                            cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    expected = {kit / "stack.toml", kit.parent / "hubs.toml", kit.parent / "hub.toml", product / "hub.toml",
                root / "codex home/config.toml", product / "site-wt/logs/autopilot-2026-12-27.tsv"}
    if reviewer == "claude":
        expected.add(root / "claude home/settings.json")
    events = result.stderr.splitlines()
    assert {line for line in events if not line.startswith("run ")} == {f"open {path} r" for path in expected}
    # The fake gh refuses every command but three reads, and then the map would say that it cannot read GitHub.
    commands = [json.loads(line.removeprefix("run ")) for line in events if line.startswith("run ")]
    assert sorted(command[0] for command in commands) == ["gh"] * 9 + ["ps"]
    assert "cannot be read" not in result.stdout and "unknown" not in result.stdout
    assert files() == before
    assert "gpt-test" in result.stdout and TOKEN not in result.stdout


# Items 6 to 8: the skills and the guides. test_daily.py covers the report.


def document(name):
    return (KIT / name).read_text(encoding="utf-8")


def test_kit_map_skill_maps_the_current_hub_and_all_on_request():
    commands = [line for line in document("skills/kit-map/SKILL.md").splitlines() if line.startswith("python3 ")]
    assert commands == ['python3 "$kit/workers/kit_map.py"', 'python3 "$kit/workers/kit_map.py" --all']


def test_coordinator_uses_the_map_and_the_phases():
    folder = "skills/coordinator/"
    assert "`Made by the session: <reason>`" in document(folder + "SKILL.md")
    start, note = document(folder + "references/start.md"), document(folder + "references/milestone.md")
    assert "closingIssuesReferences" not in start
    for text in (start, note):
        assert 'python3 "$kit/workers/kit_map.py" --hub "$hub"' in text
        assert "missing reason" in text and "missing phase" in text and "tell the owner" in text
        assert "blocks work" in text
    assert note.index("kit_map.py") < note.index("Write a complete replacement")
    issues = document(folder + "references/issues.md")
    assert '"repos/$repo/milestones"' in issues
    [create] = re.findall(r"`(gh issue create [^`]+)`", issues)
    assert '--milestone "$phase"' in create


def test_readme_diagram_has_the_steps_and_the_fix_loop():
    section = document("README.md").split("\n## How the kit works\n", 1)[1].split("\n## ")[0]
    diagram = section.split("```mermaid\n", 1)[1].split("```", 1)[0]
    assert diagram.startswith("flowchart") and re.findall(r"\w+\[(\w+)", diagram) == STEPS
    assert re.search(r"Review -->.* Fix\b", diagram) and "7 steps" in section
    assert "python3 workers/kit_map.py --all" in section and "--hub" in section


@pytest.mark.parametrize("name", ["README.md", "skills/coordinator/guide.md"])
def test_a_phase_is_only_a_project_phase(name):
    """Issue #155: the map called the loop's steps phases."""
    text = document(name)
    assert "GitHub milestone" in text and "/kit-map" in text
    assert not re.search(r"\d phases|(?:agent|model)[^.]* of each phase|phases? of the (?:kit|loop)", text)
