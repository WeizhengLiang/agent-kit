"""The map runs as the owner runs it, from a copy of the kit's scripts beside fixture settings, homes and hubs, with a
fake gh and a fake ps."""

import ast
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import partial
from itertools import chain
from pathlib import Path

import pytest

import autopilot_job
import autopilot_merge
import autopilot_review
import kit_map
import merge_pr
import review_grade
from stack_check import CODE_SUFFIXES  # kit_map.py puts checks/ on the path
from test_review_grade import deadline  # noqa: F401 (a fixture)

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
# The only commands that the map may give gh, for one repo. The fake refuses any other. It answers once no file named
# "wait" is beside it.
GH = '''import json, sys, time
from pathlib import Path
here, args = Path(__file__).parent, sys.argv[1:]
with (here / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
while (here / "wait").exists():
    time.sleep(0.02)
github = json.loads((here / "github.json").read_text())
for repo, data in github.items():
    commands = {
        "milestones": ["api", f"repos/{repo}/milestones?state=all&per_page=100", "--paginate", "--slurp"],
        "issues": ["issue", "list", "--repo", repo, "--state", "all", "--limit", "1000000", "--json",
                   "state,milestone"],
        "prs": ["pr", "list", "--repo", repo, "--state", "merged", "--limit", "1000000", "--json",
                "number,body,mergedAt"],
        # The reads of the small map's refresh
        "open_issues": ["issue", "list", "--repo", repo, "--state", "open", "--limit", "1000000", "--json",
                        "number,state,labels"],
        "open_prs": ["pr", "list", "--repo", repo, "--state", "open", "--limit", "1000000", "--json",
                     "number,labels,closingIssuesReferences,statusCheckRollup"],
        "main": ["api", f"repos/{repo}/commits/main/check-runs?per_page=100", "--paginate", "--slurp"],
        "kit": ["api", f"repos/{repo}/git/ref/heads/main"]}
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
        rows.writelines(f"{ago(minutes=5)}\t{row}\treason\tevidence\n"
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


@pytest.mark.parametrize(("engines", "reviewer", "model"), [
    ("claude", "claude reviewer", "claude-test"), ("claude,codex", "codex reviewer", "gpt-test, low effort"),
    (None, "codex reviewer", "gpt-test, low effort")])
def test_the_reviewer_follows_the_engines_saved_by_setup(kit, tools, product, engines, reviewer, model):
    """A kit user's machine has no kit-owner hub. An autopilot that runs without --reviewer shows the same reviewer."""
    (kit.parent / "hub.toml").unlink()
    if engines:
        (kit.parent / "setup.json").write_text(json.dumps({"engines": engines}))
    for _ in range(2):
        assert (loop(kit, "Who", cwd=product)["Review"], loop(kit, "Model", cwd=product)["Review"]) == (reviewer, model)
        tools.run(python(kit / "workers/autopilot.py", "--repo", product / "site", "--hours", "8"))
    assert "It runs now for octo/site." in run_map(kit, cwd=product).stdout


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
              # The workers of fix rounds, in the step's own folder
              f"claude -p --name {site}-wt/logs/item-ab12/worktree",
              f"codex exec -C {site}-wt/logs/item-cd34/worktree -o {site}-wt/logs/item-cd34/fix.md -")
    assert now(kit, cwd=product) == {"Build": "octo/site issue #12, octo/site issue #15, octo/api issue #4"}
    assert now(kit) == {}


def test_now_names_the_pr_that_the_merge_tool_works_on(kit, tools, product):
    tools.run(python(kit / "workers/merge_pr.py", "--repo", "Octo/Site", "--pr", "31", "--check", "ci"))
    assert now(kit, cwd=product) == {"Merge": "octo/site PR #31"}


@pytest.mark.parametrize(("script", "options"), [
    ("review_eval", lambda hub: ("--repo", hub / "site", "--case", "90")),
    ("new_hub", lambda hub: ("--hub", hub, "--repo", "octo/site")), ("cleanup_worktrees", lambda hub: ("--hub", hub)),
    ("review_grade", lambda hub: ("--logs", hub / "site-wt/logs", "list")),
    ("update_kit", lambda hub: ()), ("daily", lambda hub: ("--hub", hub)), ("setup_claude_home", lambda hub: ()),
    ("setup_codex_home", lambda hub: ())])
def test_other_kit_work_is_no_step_of_the_loop(kit, tools, product, script, options):
    """update_kit.py waits for it. It works on no item of the project, so the map stays as it is."""
    before = run_map(kit, cwd=product).stdout
    tools.run(python(kit / f"workers/{script}.py", *options(product)))
    scripts, worktrees = kit_map.kit_processes()
    assert [(folder, found) for _, _, folder, found, _ in scripts] == [(f"{kit}/workers/", script)] and worktrees == []
    assert run_map(kit, cwd=product).stdout == before


@pytest.mark.parametrize("quoted", ["workers/merge_pr.py", "python3 workers/merge_pr.py"])
def test_a_script_that_a_text_mentions_is_not_running(kit, tools, product, quoted):
    script, logs = kit / "workers/review_grade.py", product / "site-wt/logs"
    tools.run(python(script, "--logs", logs, "escape", "--pr", 7, "--text", quoted, "--repo octo/site --pr 31"),
              python("review_grade.py", "--logs", logs, "grade", "a#f1", "wrong",
                     f"--why={quoted} --repo octo/site --pr 32"))
    scripts, worktrees = kit_map.kit_processes()
    assert [row[2:] for row in scripts] == [(f"{kit}/workers/", "review_grade", f"--logs {logs} escape --pr 7"),
                                            ("", "review_grade", f"--logs {logs} grade a#f1 wrong")]
    assert worktrees == [] and now(kit, cwd=product) == {}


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
    (None, None, "No such file"), ("[[row]]", "[[row", "Expected"),
    ('job = "plan-host"\ntool = "claude-code"', 'job = "plan-host"\ntool = ""', "the plan-host row needs a tool"),
    ('job = "build"\n', 'job = "other"\n', "expected one build cli row"),
    ('job = "plan-host"', 'job = "other"', "expected one plan-host row"),
    ("worker_codex_home", "# worker_codex_home", "worker_codex_home must be an absolute path"),
])
def test_a_stack_without_a_map_exits_1_with_one_line(kit, tools, old, new, reason):
    stack = kit / "stack.toml"
    if old is None:
        stack.unlink()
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


@pytest.mark.parametrize("name", ["README.md", "skills/coordinator/guide.md"])
def test_a_phase_is_only_a_project_phase(name):
    """Issue #155: the map called the loop's steps phases."""
    text = (KIT / name).read_text(encoding="utf-8")
    assert "GitHub milestone" in text and "/kit-map" in text
    assert not re.search(r"\d phases|(?:agent|model)[^.]* of each phase|phases? of the (?:kit|loop)", text)


# Issue #186, items 1 and 2: the place of each script

TABLE = "the table PLACES in workers/kit_map.py"


def scripts(kit):
    """The scripts in workers/ and checks/ by name, without the test files."""
    return {path.name: path for folder in ("workers", "checks") for path in sorted((kit / folder).iterdir())
            if path.suffix in CODE_SUFFIXES and not path.name.startswith("test_")}


def misplaced(kit, places):
    """What is wrong with the places of a kit's scripts, in words that say what to do."""
    found, placed = scripts(kit), Counter(chain.from_iterable(places.values()))
    return ([f"{name} has no place: add it to {TABLE}" for name in found if name not in placed]
            + [f"{name} has {n} places: keep one in {TABLE}" for name, n in placed.items() if n > 1]
            + [f"{name} does not exist: remove it from {TABLE}" for name in placed if name not in found])


def unused(kit, places, loop):
    """The scripts under the loop's steps that no other script imports or names. A comment or a docstring does not use
    a script, and neither does kit_map.py, whose table names them all."""
    used = set()
    for name, path in scripts(kit).items():
        if name == "kit_map.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        named = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                named |= {f"{alias.name}.py" for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                named |= {f"{module}.py" for module in (node.module, *(alias.name for alias in node.names))}
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                named |= set(re.findall(r"[\w-]+\.py\b", node.value))
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                node.value.value = None  # a docstring, which ast.walk() visits after its statement
        used |= named - {name}
    return [f"no other script uses {name}, which {TABLE} puts under {step}"
            for step in loop for name in places[step] if name not in used]


def test_each_script_has_one_place():
    problems = misplaced(KIT, kit_map.PLACES)
    assert not problems, "\n".join(problems)


def test_each_script_of_a_step_is_used():
    problems = unused(KIT, kit_map.PLACES, kit_map.LOOP)
    assert not problems, "\n".join(problems)


def test_the_loop_of_the_table_is_the_loop_of_the_map():
    assert list(kit_map.LOOP) == STEPS and set(STEPS) < set(kit_map.PLACES)


def test_a_wrong_place_is_named_with_what_to_do(tmp_path):
    for name in ("workers/one.py", "workers/new.py", "workers/test_one.py", "checks/two.py", "checks/notes.txt"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).touch()
    assert misplaced(tmp_path, {"Plan": ("one.py",), "Setup": ("two.py", "one.py", "gone.py")}) == [
        "new.py has no place: add it to the table PLACES in workers/kit_map.py",
        "one.py has 2 places: keep one in the table PLACES in workers/kit_map.py",
        "gone.py does not exist: remove it from the table PLACES in workers/kit_map.py"]
    assert misplaced(tmp_path, {"Plan": ("one.py", "new.py"), "Setup": ("two.py",)}) == []


@pytest.mark.parametrize(("user", "is_used"), [
    ("import step", True), ("from step import work", True), ("from . import step", True),
    ("def later():\n    import step as s", True), ('command = ["python3", "workers/step.py"]', True),
    ("import steps", False), ('"""It works like step.py."""', False), ("# step.py is old", False),
    ('def work():\n    """See step.py."""\n    return 1', False),
])
def test_a_script_of_a_step_needs_a_user(tmp_path, user, is_used):
    for folder in ("workers", "checks"):
        (tmp_path / folder).mkdir()
    (tmp_path / "workers/step.py").write_text('NAME = "step.py"\n')  # its own name is no use
    (tmp_path / "workers/kit_map.py").write_text('import step\nPLACES = {"Plan": ("step.py",)}\n')
    (tmp_path / "workers/test_step.py").write_text("import step\n")
    (tmp_path / "checks/user.py").write_text(user + "\n")
    problems = unused(tmp_path, {"Plan": ("step.py",), "Setup": ("user.py",)}, ["Plan"])
    assert problems == ([] if is_used else [
        "no other script uses step.py, which the table PLACES in workers/kit_map.py puts under Plan"])


def test_the_issue_guide_allows_the_table_for_a_new_script():
    guide = (KIT / "skills/coordinator/references/issues.md").read_text(encoding="utf-8")
    line, = [line for line in guide.splitlines() if "workers/kit_map.py" in line]
    assert "new script" in line and "Allowed paths" in line


# Items 3 and 4: the small map

LOOP_ROWS = [
    "Plan        → Build       → Check        → Review           → Fix           → Merge    → Report",
    "issue_check   run_workers   autopilot_ci   autopilot_review   autopilot_fix   merge_pr   daily"]
QUIET = "Kit map · Waiting 0 · For you 0 · Problems none"
MERGE_IDLE = "Kit map · Waiting 0 · For you 0 · Problems Merge idle"


@pytest.fixture(scope="module", autouse=True)
def hidden_width():
    """Start with a width that os.environ does not show but a child process gets, as on GitHub's runner."""
    os.putenv("COLUMNS", "80")


@pytest.fixture(autouse=True)
def no_width(monkeypatch):
    monkeypatch.delenv("COLUMNS", raising=False)
    os.unsetenv("COLUMNS")  # delenv() does nothing for a hidden width


def ago(**time):
    return (datetime.now(timezone.utc) - timedelta(**time)).isoformat(timespec="seconds")


def logs_of(repo):
    logs = repo.with_name(f"{repo.name}-wt") / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs


def store(repo, minutes=0, waiting=(), checking=(), needs_owner=(), main_failed=False):
    """Write the facts that a refresh stored so many minutes ago. Fresh facts start no other refresh."""
    path = logs_of(repo) / "kit-map.json"
    path.write_text(json.dumps({"read_at": time.time() - 60 * minutes, "waiting": waiting, "checking": checking,
                                "needs_owner": needs_owner, "main_failed": main_failed}))
    return path


def tail(kit, hub, *args):
    result = run_map(kit, "--tail", "--hub", hub, *args)
    assert (result.returncode, result.stderr) == (0, "")
    return result.stdout.splitlines()


@pytest.fixture
def quiet(product):
    """The product hub, with fresh facts that hold nothing."""
    for name in ("site", "api"):
        store(product / name)
    return product


def test_the_small_map_shows_the_loop_and_its_main_scripts(kit, tools, quiet):
    assert tail(kit, quiet) == [QUIET, *LOOP_ROWS]
    assert [name.strip() for name in LOOP_ROWS[0].split("→")] == STEPS
    assert LOOP_ROWS[1].split() == [kit_map.PLACES[step][0].removesuffix(".py") for step in STEPS]
    assert run_map(kit, "--tail", cwd=quiet).stdout.splitlines() == [QUIET, *LOOP_ROWS]  # the current hub
    assert tools.calls() == []


def build(repo, issue):
    """The command of a worker that builds an issue."""
    return f"claude -p --verbose --name {repo}-wt/{issue}-add-users"


def test_the_numbers_of_running_work_stand_under_their_steps(kit, tools, quiet):
    tools.run(work_item(kit, quiet / "api", "pr#7", "merge"),
              work_item(kit, quiet / "site", "pr#90", "review", name="ef45"), build(quiet / "site", 10),
              build(quiet / "api", 4), build(quiet / "api", 123456))
    first, steps, names, numbers = tail(kit, quiet)
    assert first == QUIET
    # The numbers are wider than their step here, so the column grows.
    assert steps.index("Check") - steps.index("Build") == len("#10 #4 #123456") + 3
    for step, shown in (("Build", "#10 #4 #123456"), ("Review", "#90"), ("Merge", "#7")):
        assert numbers[steps.index(step):].startswith(shown)
        assert names[steps.index(step):].startswith(kit_map.PLACES[step][0].removesuffix(".py"))
    assert numbers.split() == ["#10", "#4", "#123456", "#90", "#7"]


def test_waiting_counts_the_approved_issues_that_nothing_works_on(kit, tools, quiet):
    store(quiet / "site", waiting=[10, 11, 12])
    store(quiet / "api", waiting=[10])
    assert tail(kit, quiet)[0] == "Kit map · Waiting 4 · For you 0 · Problems none"
    tools.run(build(quiet / "site", 10))  # the api's issue of that number still waits
    assert tail(kit, quiet)[0] == "Kit map · Waiting 3 · For you 0 · Problems none"


def test_an_autopilot_launch_waits_until_its_worker_runs(kit, tools, quiet):
    """Issue #194: with three launches and two Claude slots, the third launch only waits for a slot."""
    store(quiet / "site", waiting=[10, 11, 12])
    tools.run(*(work_item(kit, quiet / "site", f"issue#{n}", "launch", "started", name=f"n{n}") for n in (10, 11, 12)))
    launches = {"Build": "octo/site issue #10, octo/site issue #11, octo/site issue #12"}
    assert tail(kit, quiet) == ["Kit map · Waiting 3 · For you 0 · Problems none", *LOOP_ROWS]
    assert now(kit, cwd=quiet) == launches
    tools.run(build(quiet / "site", 10), build(quiet / "site", 11))
    first, *_, numbers = tail(kit, quiet)
    assert numbers.split() == ["#10", "#11"] and first == "Kit map · Waiting 1 · For you 0 · Problems none"
    assert now(kit, cwd=quiet) == launches  # the full map names each launch once, also the one that waits
    tools.run(build(quiet / "site", 12))
    first, *_, numbers = tail(kit, quiet)
    assert numbers.split() == ["#10", "#11", "#12"] and first == QUIET


def test_an_issue_whose_worker_ended_waits_while_its_launcher_runs(kit, tools, quiet):
    """Review of PR #193: a launcher names all its issues until its last worker ends."""
    store(quiet / "api", waiting=[4, 5])
    launcher = python(kit / "workers/run_workers.py", "--repo", quiet / "api", "4", "5")
    tools.run(launcher, build(quiet / "api", 4), build(quiet / "api", 5))
    first, *_, numbers = tail(kit, quiet)
    assert numbers.split() == ["#4", "#5"] and first == QUIET
    tools.listed.pop()
    tools.run()
    first, *_, numbers = tail(kit, quiet)
    assert numbers.split() == ["#4"] and first == "Kit map · Waiting 1 · For you 0 · Problems none"
    assert now(kit, cwd=quiet) == {"Build": "octo/api issue #4, octo/api issue #5"}  # the full map names the launch


def test_the_prs_whose_checks_run_stand_under_check(kit, tools, quiet):
    """Review of PR #193: GitHub runs the checks, so no process shows them."""
    store(quiet / "site", checking=[31, 90])
    store(quiet / "api", checking=[90])
    first, steps, _, numbers = tail(kit, quiet)
    assert numbers[steps.index("Check"):].split() == ["#31", "#90", "#90"] and first == QUIET
    # A review starts only after the checks end, so the stored number of the site's PR is old. A merge waits for them.
    tools.run(work_item(kit, quiet / "site", "pr#90", "review"), work_item(kit, quiet / "site", "pr#31", "merge", name="m"))
    _, steps, _, numbers = tail(kit, quiet)
    shown = [numbers[steps.index(a):steps.index(b)].split() for a, b in (("Check", "Review"), ("Review", "Fix"))]
    assert shown == [["#31", "#90"], ["#90"]] and numbers[steps.index("Merge"):].split() == ["#31"]


def test_for_you_adds_the_open_items_and_needs_owner(kit, tools, quiet):
    logs = logs_of(quiet / "site")
    (logs / "autopilot-2026-12-27.tsv").write_text(
        f"{ago(hours=1)}\tissue#10\topened\t#10: https://github.com/octo/site/pull/20\t{logs}/10.log\n")
    (logs / "10.result.md").write_text(f"## Choices\n\n1. {TOKEN}\n2. Dots.\n")
    assert tail(kit, quiet)[0] == "Kit map · Waiting 0 · For you 2 · Problems none"
    store(quiet / "site", needs_owner=[8, 20])
    store(quiet / "api", needs_owner=[5])
    shown = tail(kit, quiet)
    assert shown[0] == "Kit map · Waiting 0 · For you 5 · Problems needs-owner #8 #20 #5"
    assert TOKEN not in "".join(shown)


def test_a_failed_main_is_a_problem(kit, tools, quiet):
    store(quiet / "api", main_failed=True, needs_owner=[5])
    assert tail(kit, quiet)[0] == "Kit map · Waiting 0 · For you 1 · Problems main check failed, needs-owner #5"


@pytest.mark.parametrize(("action", "step"), [("launch", "Build"), ("review", "Review"), ("merge", "Merge")])
def test_a_step_without_a_run_for_30_days_is_a_problem(kit, tools, quiet, action, step):
    def log(name, repo, **time):
        (logs_of(quiet / repo) / f"autopilot-{name}.tsv").write_text(
            f"{ago(**time)}\titem#1\t{action}\treason\tevidence\n"
            f"{ago(minutes=1)}\titem#1\tskip\t{action}\tevidence\n")  # not a run of the step
    log("2026-01-01", "site", days=30, hours=1)
    assert tail(kit, quiet)[0] == f"Kit map · Waiting 0 · For you 0 · Problems {step} idle"
    log("2026-01-02", "api", days=29, hours=23)  # the hub's newest run counts, in any repo
    assert tail(kit, quiet)[0] == QUIET


def merged_long_ago(repo):
    """The log of a run whose last merge is older than 30 days."""
    log = logs_of(repo) / "autopilot-2026-01-01.tsv"
    log.write_text(f"{ago(days=31)}\tpr#90\tmerge\tapproved 1a2b3c, merged 1a2b3c\tevidence\n")
    return log


@pytest.mark.parametrize(("row", "is_run"), [
    ("wait\tup to 900 s for ci to pass on the PR head and a clean merge state", True),
    ("merge\tkept approval of 1a2b3c; head checks passed", True),
    ("wait\tworker active or at capacity", False),
    ("wait\twaiting for all head checks to end and ci to succeed, merge state BLOCKED", False),
    ("skip\tbranch moved before checkout", False),
    ("failure\tCommand '['git', 'fetch', '--quiet', 'origin']' timed out after 60 seconds", False)])
def test_a_row_of_a_merge_step_that_did_not_merge_is_a_run_of_merge(kit, tools, quiet, row, is_run):
    """Issue #194: a merge step after a review writes a merge row only when the merge succeeds."""
    log = merged_long_ago(quiet / "site")
    before = log.read_text()
    for days, is_idle in ((29, not is_run), (31, True)):
        log.write_text(f"{before}{ago(days=days)}\tpr#91\t{row}\tevidence\n")
        assert tail(kit, quiet)[0] == (MERGE_IDLE if is_idle else QUIET)


@pytest.mark.parametrize(("verdict", "is_run"), [("approve", True), ("changes", False), (None, False)])
def test_an_approval_is_a_run_of_merge(kit, tools, quiet, monkeypatch, verdict, is_run):
    """Review of PR #195: the merge step starts right after an approval, whatever row it writes first."""
    logs = merged_long_ago(quiet / "site").parent
    for days, is_idle in ((31, True), (29, not is_run)):
        monkeypatch.setattr(review_grade, "stamp", partial(ago, days=days))
        kept = review_grade.reserve(logs, 91, "c" * 40)  # it stays empty after a review without a valid verdict
        if verdict:
            review_grade.store(kept, {"verdict": verdict, "findings": [], "notes": []})
        assert tail(kit, quiet)[0] == (MERGE_IDLE if is_idle else QUIET)


@pytest.mark.parametrize(("fault", "end"), [
    ("ls-tree", ["failure"]), ("update-branch", ["failure"]), ("ls-remote", ["skip"]),  # each runs out of time
    ("conflict", ["skip"]),
    ("full disk", ["updated", "wait", "skip"])])  # without a stored verdict, the wait row still shows the merge step
def test_a_merge_step_that_fails_after_a_review_is_a_run_of_merge(kit, tools, quiet, tmp_path, monkeypatch, fault, end):
    """Review of PR #195: the real job writes the rows and the verdict here. Only its commands and its review are
    fake."""
    log = merged_long_ago(quiet / "site")

    def run(command, **_):
        if fault in command:
            raise subprocess.TimeoutExpired(command, 60)
        return subprocess.CompletedProcess(command, int(fault == "conflict"), f"{'d' * 40}\trefs/heads/main", "")

    def fails(error):
        def fail(*_, **__):
            raise error
        return fail

    monkeypatch.setattr(autopilot_job, "run", run)
    monkeypatch.setattr(autopilot_merge, "run", run)
    monkeypatch.setattr(merge_pr, "merge_pr", fails(merge_pr.CheckFailed("ci failed")))
    monkeypatch.setattr(autopilot_review, "main_lens", lambda *_: None)
    monkeypatch.setattr(autopilot_review, "run_review",
                        lambda *_, **__: {"verdict": "approve", "findings": [], "notes": []})
    monkeypatch.setattr(autopilot_job.Job, "live", lambda job, **_: (job.issue, job.pr))
    monkeypatch.setattr(autopilot_job.Job, "checkout", lambda *_: None)
    if fault == "full disk":
        monkeypatch.setattr(review_grade, "reserve", fails(OSError("No space left on device")))
    url = "https://github.com/octo/site"
    job = autopilot_job.Job(
        str(quiet / "site"), "octo/site", url, "codex", str(log), {"number": 10, "url": f"{url}/issues/10"}, "review",
        {"number": 91, "url": f"{url}/pull/91", "headRefOid": "c" * 40, "mergeable": "CONFLICTING"}, engine="claude",
        required_check="ci", main="d" * 40)
    job.record("review", "head checks passed")  # as the queue does
    assert tail(kit, quiet)[0] == MERGE_IDLE
    recorded = len(log.read_text().splitlines())
    (tmp_path / "scratch").mkdir()
    autopilot_job.worker(job, tmp_path / "scratch")
    assert [row.split("\t")[2] for row in log.read_text().splitlines()[recorded:]] == end
    assert tail(kit, quiet)[0] == QUIET


def test_an_old_daily_report_of_the_owner_hub_is_a_problem(kit, tools, quiet):
    notes = kit.parent / "notes"
    notes.mkdir()
    (notes / "daily-owner.md").touch()  # no report
    assert tail(kit, quiet)[0] == QUIET
    for hours, problems in ((1, "Report idle"), (-1, "none")):
        report = notes / f"daily-{date.today() - timedelta(days=30, hours=hours)}.md"
        report.touch()
        os.utime(report, (time.time() - 30 * 86400 - 3600 * hours,) * 2)
        assert tail(kit, quiet)[0] == f"Kit map · Waiting 0 · For you 0 · Problems {problems}"


def test_the_small_map_has_at_most_six_rows_with_everything_in_it(kit, tools, quiet):
    store(quiet / "site", minutes=120, waiting=[1], needs_owner=[2], main_failed=True)
    tried_just_now(quiet / "site")
    tools.run(work_item(kit, quiet / "site", "pr#90", "review"))
    assert len(tail(kit, quiet)) == 4


# Item 5: the stored facts


def lock_of(repo):
    return logs_of(repo) / "kit-map.lock"


def tried_just_now(repo):
    """Leave the lock file of a refresh that began just now, so no other one starts."""
    lock_of(repo).write_text("tried\n")


def wait_for_refresh(repo):
    """Wait until no refresh runs. It holds the lock until it ends."""
    with lock_of(repo).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)


def label(*names):
    return [{"name": name} for name in names]


def closes(*issues, repo="octo/site"):
    return [{"number": n, "url": f"https://github.com/{repo}/issues/{n}"} for n in issues]


def rollup(*states):
    """The checks of a PR's head as gh lists them. A commit status, such as another service sets, has only a state."""
    return [{"__typename": "StatusContext", "context": "x", "state": state} if state in ("PENDING", "SUCCESS") else
            {"__typename": "CheckRun", "name": "x", "status": state, "conclusion": "SUCCESS" * (state == "COMPLETED")}
            for state in states]


SITE = {
    "open_issues": [
        {"number": 1, "state": "OPEN", "labels": label("autopilot")},
        {"number": 2, "state": "OPEN", "labels": label("autopilot", "needs-owner")},
        {"number": 3, "state": "OPEN", "labels": label("autopilot")},  # PR 30 closes it
        {"number": 4, "state": "OPEN", "labels": []},
        {"number": 5, "state": "OPEN", "labels": label("autopilot")}],  # only another repo's issue 5 has a PR
    "open_prs": [
        {"number": 30, "labels": label("needs-owner"), "closingIssuesReferences": closes(3),
         "statusCheckRollup": rollup("COMPLETED", "SUCCESS")},
        {"number": 31, "labels": [], "closingIssuesReferences": closes(5, repo="octo/other"),
         "statusCheckRollup": rollup("COMPLETED", "IN_PROGRESS")},
        {"number": 32, "labels": [], "closingIssuesReferences": [], "statusCheckRollup": rollup("SUCCESS", "PENDING")},
        {"number": 33, "labels": [], "closingIssuesReferences": [], "statusCheckRollup": rollup("QUEUED")},
        {"number": 34, "labels": [], "closingIssuesReferences": [], "statusCheckRollup": None}],  # no check yet
    "main": [{"check_runs": [{"name": "ci", "status": "completed", "conclusion": "failure"}]}]}


@pytest.fixture
def site(kit, tools):
    """A hub with the one repo octo/site."""
    hub = kit.parent.parent / "site hub"
    write_hub(hub, kit, {"octo/site": "ci"})
    tools.github({"octo/site": SITE})
    return hub


def test_the_small_map_starts_one_refresh_and_does_not_wait_for_it(kit, tools, site, deadline):  # noqa: F811
    (tools.folder / "wait").touch()  # GitHub does not answer yet
    unread = ["Kit map · Waiting 0? · For you 0? · Problems ?", *LOOP_ROWS]
    assert tail(kit, site) == tail(kit, site) == unread
    sessions = [subprocess.Popen([sys.executable, str(kit / "workers/kit_map.py"), "--tail", "--hub", str(site)],
                                 stdout=subprocess.PIPE, text=True) for _ in range(4)]
    assert [session.communicate()[0].splitlines() for session in sessions] == [unread] * 4
    (tools.folder / "wait").unlink()
    wait_for_refresh(site / "site")
    assert len(tools.calls()) == 3 and len({tuple(call) for call in tools.calls()}) == 3
    assert tail(kit, site) == ["Kit map · Waiting 2 · For you 2 · Problems main check failed, needs-owner #2 #30",
                               *LOOP_ROWS, " " * LOOP_ROWS[0].index("Check") + "#31 #32 #33"]
    assert len(tools.calls()) == 3  # fresh facts


def test_the_stored_facts_hold_only_numbers_and_a_time(kit, tools, site):
    tail(kit, site)
    wait_for_refresh(site / "site")
    facts = json.loads((logs_of(site / "site") / "kit-map.json").read_text())
    assert 0 <= time.time() - facts.pop("read_at") < 60
    assert facts == {"waiting": [1, 5], "checking": [31, 32, 33], "needs_owner": [2, 30], "main_failed": True}


@pytest.mark.parametrize(("runs", "is_failed"), [
    ([], False), ([("ci", "completed", "success")], False), ([("ci", "in_progress", None)], False),
    ([("lint", "completed", "failure")], False), ([("ci", "completed", "timed_out")], True)])
def test_only_the_required_check_of_main_counts(kit, tools, site, runs, is_failed):
    tools.github({"octo/site": {"main": [{"check_runs": [
        dict(zip(("name", "status", "conclusion"), run))]} for run in runs]}})
    tail(kit, site)
    wait_for_refresh(site / "site")
    assert tail(kit, site)[0].endswith("Problems main check failed" if is_failed else "Problems none")


def test_facts_older_than_ten_minutes_are_refreshed(kit, tools, site):
    store(site / "site", minutes=9, waiting=[7])
    assert tail(kit, site)[0] == "Kit map · Waiting 1 · For you 0 · Problems none"
    assert not lock_of(site / "site").exists()
    store(site / "site", minutes=11, waiting=[7])
    # The old facts stay until the new ones are there.
    assert tail(kit, site)[0] == "Kit map · Waiting 1 · For you 0 · Problems none"
    wait_for_refresh(site / "site")
    assert tail(kit, site)[0].startswith("Kit map · Waiting 2 ·")


def test_a_failed_refresh_is_tried_again_after_ten_minutes(kit, tools, site):
    tools.github({"octo/site": SITE | {"down": ["open_issues"]}})
    store(site / "site", minutes=50, waiting=[7])
    for _ in range(2):
        assert tail(kit, site)[0] == "Kit map · Waiting 1 · For you 0 · Problems none"
        wait_for_refresh(site / "site")
    assert len(tools.calls()) == 1
    lock = lock_of(site / "site")
    for minutes, calls in ((9, 1), (11, 2)):
        os.utime(lock, (time.time() - 60 * minutes,) * 2)
        tail(kit, site)
        wait_for_refresh(site / "site")
        assert len(tools.calls()) == calls


@pytest.mark.parametrize(("minutes", "is_shown"), [(59, False), (61, True)])
def test_facts_older_than_one_hour_show_their_time(kit, tools, quiet, minutes, is_shown):
    facts = store(quiet / "api", minutes=minutes)  # the oldest facts of the hub count
    tried_just_now(quiet / "api")
    read_at = datetime.fromtimestamp(json.loads(facts.read_text())["read_at"])
    shown = f" · GitHub at {read_at:%m-%d %H:%M}" if is_shown else ""
    assert tail(kit, quiet)[0] == f"Kit map · Waiting 0 · For you 0{shown} · Problems none"


def test_an_unreadable_facts_file_is_refreshed(kit, tools, site):
    store(site / "site").write_text("{")
    assert tail(kit, site)[0] == "Kit map · Waiting 0? · For you 0? · Problems ?"
    wait_for_refresh(site / "site")
    assert tail(kit, site)[0].startswith("Kit map · Waiting 2 ·")


# Item 7: the status line


def own_status_line(command):
    settings = Path.home() / ".claude/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"env": {"API_TOKEN": TOKEN}, "statusLine": {"type": "command", "command": command}}))
    return settings


def status_line(kit, hub, stdin="{}"):
    """What Claude Code shows: the output, when the command ends with status 0."""
    result = subprocess.run(["sh", "-c", f"python3 '{kit}/workers/kit_map.py' --tail --hub '{hub}' --status-line || true"],
                            input=stdin, capture_output=True, text=True)
    assert result.returncode == 0
    return result.stdout.splitlines()


MAP = [QUIET, *LOOP_ROWS]


def test_the_status_line_prints_the_owners_rows_above_the_map(kit, tools, quiet):
    settings = own_status_line("cat; printf ' end\\n\\033[31mred\\033[0m'")  # no newline at the end
    before = settings.read_bytes()
    assert status_line(kit, quiet, '{"model": "x"}') == ['{"model": "x"} end', "\033[31mred\033[0m", *MAP]
    assert settings.read_bytes() == before and [p.name for p in settings.parent.iterdir()] == ["settings.json"]
    assert tail(kit, quiet) == MAP  # only the status line adds the owner's rows


@pytest.mark.parametrize("content", [None, "{", "[]", "{}", '{"statusLine": null}', '{"statusLine": {"command": 3}}'])
def test_without_a_status_line_of_the_owner_the_map_stands_alone(kit, tools, quiet, content):
    settings = own_status_line("")
    settings.unlink() if content is None else settings.write_text(content)
    assert status_line(kit, quiet) == MAP


@pytest.mark.parametrize(("command", "rows"), [("exit 3", []), ("no-such-command", []), ("echo half; exit 1", ["half"]),
                                               ("printf '\\377\\n'", ["\ufffd"])])
def test_the_map_stays_when_the_owners_command_fails(kit, tools, quiet, command, rows):
    own_status_line(command)
    assert status_line(kit, quiet) == [*rows, *MAP]


def test_the_kits_own_command_in_the_owners_settings_does_not_start_itself(kit, tools, quiet):
    own_status_line(f"echo again; python3 '{kit}/workers/kit_map.py' --tail --status-line --hub '{quiet}'")
    assert status_line(kit, quiet) == MAP


@pytest.mark.parametrize("end", ["; true", " & true"])
def test_the_map_stays_when_the_owners_command_hangs(kit, tools, quiet, tmp_path, end):
    """The shell starts a program that would outlive it. A shell that gets a single command can become that program."""
    edit(kit / "workers/kit_map.py", "timeout=5", "timeout=1")
    pid = tmp_path / "pid"
    own_status_line(f"sh -c 'echo $$ > \"{pid}\"; exec sleep 30'{end}")
    start = time.monotonic()
    assert status_line(kit, quiet) == MAP
    assert time.monotonic() - start < 20  # the program would hold the error output open
    with pytest.raises(ProcessLookupError):
        for _ in range(100):  # its new parent takes a moment to collect it
            os.kill(int(pid.read_text()), 0)
            time.sleep(0.05)


def break_hub(kit, hub, tools):
    (hub / "hub.toml").write_text("[repos\n")


def break_ps(kit, hub, tools):
    (tools.folder / "processes").unlink()


def break_import(kit, hub, tools):
    (kit / "workers/review_grade.py").write_text("raise RuntimeError('first\\nsecond')\n")


def crash(kit, hub, tools):
    (kit / "workers/open_items.py").write_text("def open_items(hub):\n    raise KeyError('synthetic')\n")


@pytest.mark.parametrize(("spoil", "problem"), [
    (break_hub, "Expected"), (break_ps, "['ps', "), (break_import, "RuntimeError: first second"),
    (crash, "KeyError: 'synthetic'")])
def test_the_owners_rows_stay_when_the_map_fails(kit, tools, quiet, monkeypatch, spoil, problem):
    own_status_line("echo mine")
    spoil(kit, quiet, tools)
    mine, row = status_line(kit, quiet)
    assert mine == "mine" and row.startswith("kit_map: ") and problem in row
    monkeypatch.setenv("COLUMNS", "24")
    assert status_line(kit, quiet) == [mine, row[:20]]


# Item 9: the diagram


def test_the_map_ends_with_the_diagram_of_every_script(kit, tools, product):
    for args in ((), ("--all",)):
        result = run_map(kit, *args, cwd=product)
        assert (result.returncode, result.stderr) == (0, "")
        body, _, diagram = result.stdout.partition("\n### The scripts\n\n```text\n")
        assert "### The loop\n" in body and diagram.endswith("\n```\n")
        loop, groups = diagram.removesuffix("\n```\n").split("\n\n")
        assert [line.split()[0] for line in loop.splitlines()] == list(chain.from_iterable((s, "↓") for s in STEPS))[:-1]
        rows = [line for line in [*loop.splitlines(), *groups.splitlines()] if line.strip() != "↓"]
        assert [re.split(r"  +", row)[0] for row in rows] == list(kit_map.PLACES)
        assert [re.split(r"  +", row)[1].split(", ") for row in rows] == list(map(list, kit_map.PLACES.values()))
        assert set(re.findall(r"\w+\.py", diagram)) == set(scripts(kit))


# Item 10: the width


STEPS_ROW = "Plan → Build → Check → Review → Fix → Merge → Report"  # without the script names


@pytest.mark.parametrize(("columns", "loop_rows"), [
    (99, LOOP_ROWS), (98, [STEPS_ROW]), (84, [STEPS_ROW]), (56, [STEPS_ROW]), (55, [STEPS_ROW[:-1]])])
def test_a_narrow_terminal_shows_every_step_without_script_names(kit, tools, quiet, monkeypatch, columns, loop_rows):
    """Issue #196: a terminal with fewer than 99 columns lost the last steps."""
    monkeypatch.setenv("COLUMNS", str(columns))
    assert tail(kit, quiet) == [QUIET, *loop_rows]


def test_the_numbers_stand_under_their_steps_in_a_narrow_terminal(kit, tools, quiet, monkeypatch):
    tools.run(work_item(kit, quiet / "api", "pr#7", "merge"),
              work_item(kit, quiet / "site", "pr#90", "review", name="ef45"), build(quiet / "site", 10),
              build(quiet / "api", 4), build(quiet / "api", 123456))
    full = tail(kit, quiet)
    monkeypatch.setenv("COLUMNS", "102")  # the numbers under Build are three characters wider than its script name
    assert tail(kit, quiet) == full
    monkeypatch.setenv("COLUMNS", "101")
    assert tail(kit, quiet) == [QUIET, "Plan → Build          → Check → Review → Fix → Merge → Report",
                                "       #10 #4 #123456           #90            #7"]


@pytest.mark.parametrize(("columns", "is_narrow"), [(120, False), (60, True), (24, True)])
def test_a_row_is_cut_at_the_width_of_claude_code(kit, tools, quiet, monkeypatch, columns, is_narrow):
    """Claude Code itself cuts a line that is not four columns narrower than COLUMNS, and marks it with an ellipsis.
    Only the rows of the loop decide about the script names, not a long first row."""
    store(quiet / "site", needs_owner=list(range(100, 140)))
    first, *loop_rows = tail(kit, quiet)
    assert loop_rows == LOOP_ROWS and len(first) > 120
    monkeypatch.setenv("COLUMNS", str(columns))
    assert tail(kit, quiet) == [row[:columns - 4] for row in (first, *([STEPS_ROW] if is_narrow else LOOP_ROWS))]


@pytest.mark.parametrize("columns", [None, "", "0", "wide"])
def test_without_a_width_in_columns_a_row_stays_whole(monkeypatch, columns):
    """Only COLUMNS holds the width of Claude Code. The size that Python finds for a terminal does not count."""
    monkeypatch.setattr(os, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    if columns is not None:
        monkeypatch.setenv("COLUMNS", columns)
    assert kit_map.fit("x" * 200) == "x" * 200


@pytest.mark.parametrize("columns", [None, 60])
def test_the_status_line_keeps_the_spaces_before_a_number(kit, tools, quiet, monkeypatch, columns):
    """Issue #205: Claude Code removes the spaces at the start of a row, so the first number stood under Plan. It keeps
    the spaces after a reset code."""
    tools.run(build(quiet / "site", 10))
    if columns:
        monkeypatch.setenv("COLUMNS", str(columns))
    loop_rows = [STEPS_ROW] if columns else LOOP_ROWS
    numbers = " " * loop_rows[0].index("Build") + "#10"
    assert status_line(kit, quiet) == [QUIET, *loop_rows, f"\x1b[0m{numbers}"]
    assert tail(kit, quiet) == [QUIET, *loop_rows, numbers]  # plain text


def test_the_reset_code_does_not_count_for_the_width(kit, tools, quiet, monkeypatch):
    tools.run(build(quiet / "site", 1234))
    for columns in range(5, 20):
        monkeypatch.setenv("COLUMNS", str(columns))
        *others, numbers = [row[:columns - 4] for row in (QUIET, STEPS_ROW, " " * STEPS_ROW.index("Build") + "#1234")]
        assert tail(kit, quiet) == [*others, numbers]
        # When the cut leaves only spaces, the code would show an empty row.
        assert status_line(kit, quiet) == [*others, *[f"\x1b[0m{numbers}"] * bool(numbers.strip())]


def test_the_owners_rows_are_not_cut(kit, tools, quiet, monkeypatch):
    monkeypatch.setenv("COLUMNS", "24")
    own_status_line("echo $COLUMNS a row of the owner that is longer")
    assert status_line(kit, quiet)[0] == "24 a row of the owner that is longer"


def test_an_error_of_the_small_map_is_one_row(kit, tools, tmp_path):
    for args, problem in ((("--hub", tmp_path), "hub.toml is missing"), (("--hub", tmp_path / "no"), "hub folder")):
        result = run_map(kit, "--tail", *args)
        assert (result.returncode, result.stderr) == (1, "")
        row, = result.stdout.splitlines()
        assert row.startswith("kit_map: ") and problem in row


# Issue #202, item 7: the row of a newer kit


READY = "Kit update ready: /kit-update"


@pytest.fixture
def commits(kit, tools, site):
    """Make the kit a checkout of team/agent-kit with two commits. GitHub's main is at the newer one."""
    def git(*args):
        done = subprocess.run(["git", "-C", str(kit), "-c", "user.name=kit", "-c", "user.email=kit@localhost", *args],
                              check=True, capture_output=True, text=True)
        return done.stdout.strip()
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", "https://github.com/team/agent-kit.git")
    for title in ("old", "new"):
        git("commit", "-q", "--allow-empty", "-m", title)
    old, new = git("rev-parse", "HEAD~"), git("rev-parse", "HEAD")
    tools.github({"octo/site": {}, "team/agent-kit": {"kit": {"object": {"sha": new}}}})
    return lambda commit: git("reset", "-q", "--hard", {"old": old, "new": new}[commit])


def test_a_newer_kit_on_github_is_the_last_row_until_the_update(kit, tools, site, commits):
    commits("old")
    assert READY not in tail(kit, site)  # the first refresh runs now
    wait_for_refresh(site / "site")
    count = len(tools.calls())
    assert count == 4 and tools.calls().count(["api", "repos/team/agent-kit/git/ref/heads/main"]) == 1
    assert tail(kit, site) == [QUIET, *LOOP_ROWS, READY]
    tools.run(build(site / "site", 10))
    rows = tail(kit, site)
    assert len(rows) == 5 and rows[-1] == READY and "#10" in rows[-2]
    commits("new")  # what the update does. The row goes at once
    assert READY not in tail(kit, site)
    assert len(tools.calls()) == count  # the map itself reads nothing from GitHub


def test_a_commit_that_the_checkout_does_not_have_is_a_newer_kit(kit, tools, site, commits):
    tools.github({"octo/site": {}, "team/agent-kit": {"kit": {"object": {"sha": "f" * 40}}}})
    tail(kit, site)
    wait_for_refresh(site / "site")
    assert tail(kit, site)[-1] == READY


def test_a_kit_with_a_commit_after_the_last_read_is_not_old(kit, tools, site, commits):
    """The stored commit can be older than the checkout, as after a merge and a pull within ten minutes."""
    tail(kit, site)
    wait_for_refresh(site / "site")
    subprocess.run(["git", "-C", str(kit), "-c", "user.name=kit", "-c", "user.email=kit@localhost", "commit", "-q",
                    "--allow-empty", "-m", "newest"], check=True)
    assert READY not in tail(kit, site)


def test_a_kit_that_github_cannot_show_costs_only_its_row(kit, tools, site, commits):
    commits("old")
    tools.github({"octo/site": SITE, "team/agent-kit": {"down": ["kit"]}})
    tail(kit, site)
    wait_for_refresh(site / "site")
    rows = tail(kit, site)
    assert rows[0].startswith("Kit map · Waiting 2 · For you 2 ·") and READY not in rows
