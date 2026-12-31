"""Exercise the hub commands with local Git checkouts and an offline gh executable."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import review_lens
from test_review_grade import NOW, REPORT, opened
from test_setup_codex_home import isolate_machine_settings, ready_worker_home

KIT = Path(__file__).resolve().parents[1]
LABELS = ["autopilot", "needs-owner", "autopilot-fix-1", "autopilot-fix-2",
          "autopilot-invalid-review-1", "autopilot-invalid-review-2"]

FAKE_GH = '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FAKE_GH"])
state = json.loads((root / "state").read_text())
remote = root / "remote.git"
with (root / "calls").open("a") as log:
    print(json.dumps(args), file=log)
for part, error in state.get("errors", {}).items():  # GitHub does not answer a call that holds the part
    if part in " ".join(args):
        if state.get("errors_once"):  # GitHub answers the same call again
            (root / "state").write_text(json.dumps(state | {"errors": {}}))
        sys.exit(error)
if args == ["--version"]:
    print("gh version " + state.get("version", "2.104.0") + " (2026-11-12)")
elif args == ["api", "user", "--jq", ".login"]:
    print(state.get("user", "team"))
elif args[:2] == ["repo", "create"]:
    if state["exists"] or args[3:] not in (["--private"], ["--public"]):
        sys.exit("repository already exists or has no visibility")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
    state["exists"] = True
    state["visibility"] = args[3][2:]
elif args[:2] == ["repo", "clone"]:
    if not state["exists"]:
        sys.exit("repository not found")
    repo, path = args[2:]
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "remote", "add", "origin", "https://github.com/" + repo + ".git"], check=True)
    if remote.exists():
        push_repo = state.get("push_repo", repo)
        subprocess.run(["git", "-C", path, "remote", "set-url", "--push", "origin",
                        "git@github.com:" + push_repo + ".git"], check=True)
elif args[:2] == ["repo", "edit"]:
    # Inspect the receiving end at the moment setup first changes merge settings.
    subprocess.run(["git", "--git-dir", remote, "cat-file", "-e", "main:.github/ISSUE_TEMPLATE/task.yml"], check=True)
    state["form"] = True
    state["merge"] = {"allow_squash_merge": "--enable-squash-merge" in args,
                      "allow_merge_commit": "--enable-merge-commit=false" not in args,
                      "allow_rebase_merge": "--enable-rebase-merge=false" not in args,
                      "delete_branch_on_merge": "--delete-branch-on-merge" in args}
elif args[:3] == ["api", "--method", "PUT"]:
    if state.get("protection_error"):
        sys.exit(state["protection_error"])
    context, = [a.split("=", 1)[1] for a in args if a.startswith("required_status_checks[contexts][]=")]
    state["protection"] = {"strict": "required_status_checks[strict]=true" in args, "contexts": [context]}
elif args == ["auth", "status"]:
    sys.exit(int(not state["login"]))
elif args[:2] == ["auth", "status"] and "--json" in args:
    account = {"state": "success", "active": True, "host": "github.com", "tokenSource": "keyring",
               "gitProtocol": state.get("protocol", "https"),
               "scopes": state.get("scopes", "gist, read:org, repo, workflow")}
    print(json.dumps({"hosts": {"github.com": [account]} if state["login"] else {}}))
elif args[:3] == ["api", "graphql", "-f"] and args[4:] == [
        "--jq", '[.data.repository.object.entries[]? | select(.name | test("[.]ya?ml$")) | .object.text // empty]']:
    # The text of each workflow file: the one that --create-repo pushed, else the state's, by name or only the text.
    query = args[3]
    assert query.startswith('query={ repository(owner: "') and query.count("{") == query.count("}"), query
    assert 'object(expression: "refs/heads/main:.github/workflows")' in query, query
    assert "entries { name object {" in query, query
    if remote.exists():
        files = {"ci.yml": subprocess.check_output(
            ["git", "--git-dir", remote, "show", "main:.github/workflows/ci.yml"], text=True)}
    else:
        workflow = state.get("workflow") or {}
        files = workflow if isinstance(workflow, dict) else {"ci.yml": workflow}
    print(json.dumps([text for name, text in files.items() if name.endswith((".yml", ".yaml"))]))
elif args[0] == "api" and args[1:-1] in ([], ["-H", "Accept: application/vnd.github.raw+json"]):
    endpoint = args[-1]
    if endpoint.endswith("/branches/main/protection"):
        if state.get("read_error"):
            sys.exit(state["read_error"])
        if state["protection"] is None:
            sys.exit("gh: Branch not protected (HTTP 404)")
        print(json.dumps({"required_status_checks": state["protection"]}))
    elif "/contents/.github/ISSUE_TEMPLATE/task.yml?ref=main" in endpoint:
        if state.get("read_error"):
            sys.exit(state["read_error"])
        if not state["form"]:
            sys.exit("gh: Not Found (HTTP 404)")
        print('{"type":"file"}')
    elif endpoint.endswith(("/contents/AGENTS.md?ref=main", "/contents/CLAUDE.md?ref=main")):
        # The state's guides, else the files that --create-repo pushed, else a complete guide.
        name = endpoint.split("/contents/")[1].removesuffix("?ref=main")
        if name in state.get("guide_errors", {}):
            sys.exit(state["guide_errors"][name])
        if "guides" in state:
            content = state["guides"].get(name)
        elif remote.exists():
            shown = subprocess.run(["git", "--git-dir", remote, "show", "main:" + name], capture_output=True, text=True)
            content = shown.stdout if shown.returncode == 0 else None
        else:
            content = {"AGENTS.md": "# Agent guide\\n", "CLAUDE.md": "@AGENTS.md\\n"}[name]
        if not state["exists"] or content is None:
            sys.exit("gh: Not Found (HTTP 404)")
        print(content, end="")
    elif endpoint.count("/") == 2:
        if not state["exists"]:
            sys.exit(state.get("lookup_error", "gh: Not Found (HTTP 404)"))
        print(json.dumps(state["merge"] | {"visibility": state.get("visibility", "private")}))
    else:
        sys.exit("unexpected endpoint " + endpoint)
elif args[:2] == ["label", "list"]:
    key = "kit_labels" if args[args.index("--repo") + 1] == "team/agent-kit" else "labels"
    print(json.dumps([{"name": name} for name in state[key]]))
elif args[:2] == ["label", "create"]:
    key = "kit_labels" if args[args.index("--repo") + 1] == "team/agent-kit" else "labels"
    state[key].append(args[2])
else:
    sys.exit("unexpected gh call: " + repr(args))
if args[:2] in (["repo", "create"], ["repo", "edit"], ["label", "create"]) or "PUT" in args:
    (root / "state").write_text(json.dumps(state))
'''

# Git runs this as ssh, so a push to github.com reaches only the fixture's local receive-pack.
FAKE_SSH = '''#!/usr/bin/env python3
import json, os, shlex, sys
from pathlib import Path
root = Path(os.environ["FAKE_GH"])
receive = shlex.split(sys.argv[-1])
assert sys.argv[-2] == "git@github.com" and receive[0] == "git-receive-pack"
with (root / "calls").open("a") as log:
    print(json.dumps(receive), file=log)
os.execlp("git", "git", "receive-pack", root / "remote.git")
'''


@pytest.fixture
def kit(tmp_path):
    kit = tmp_path / "production/agent-kit"
    for name in ("workers", "checks", "templates", "skills", "hooks"):
        shutil.copytree(KIT / name, kit / name, ignore=shutil.ignore_patterns("__pycache__", "test_*.py"))
    return kit


@pytest.fixture
def offline(tmp_path, monkeypatch, ready_worker_home, kit):
    import new_hub
    shutil.copyfile(ready_worker_home.parent / "stack.toml", kit / "stack.toml")
    subprocess.run(["git", "init", "-q", str(kit)], check=True)
    subprocess.run(["git", "-C", str(kit), "remote", "add", "origin", "https://github.com/team/agent-kit"], check=True)
    monkeypatch.setattr(new_hub, "KIT", kit)
    monkeypatch.setattr(new_hub, "NEW_PROJECT", kit / "skills/new-project")
    monkeypatch.setattr(sys.modules[__name__], "KIT", kit)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    fake = tmp_path / "gh"
    fake.write_text(FAKE_GH)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_GH", str(tmp_path))
    ssh = tmp_path / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH", str(ssh))
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setenv("GIT_SSH_VARIANT", "ssh")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
    claude = tmp_path / "claude"
    claude.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if os.environ.get("CLAUDE_CONFIG_DIR"):  # the worker Claude home is ready
    if sys.argv[1:] == ["auth", "status", "--json"]:
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}))
        sys.exit()
    assert sys.argv[1:] == ["plugin", "list", "--json"]
    print(json.dumps([{"id": "pstack@cursor-plugins", "enabled": True, "version": "1.2.3"}]))
    sys.exit()
assert sys.argv[1:] == ["plugin", "list", "--json"]
print((Path.cwd() / "plugins.json").read_text() if Path("plugins.json").exists() else "[]")
""")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    claude.chmod(0o755)
    codex = tmp_path / "codex"
    codex.write_text("""#!/usr/bin/env python3
import json, sys
assert sys.argv[1:] == ["plugin", "list", "--marketplace", "cursor-plugins", "--json"]
print(json.dumps({"installed": [{"pluginId": "pstack@cursor-plugins", "enabled": True, "version": "1.2.3"}]}))
""")
    codex.chmod(0o755)
    state = {"exists": True, "login": True, "protection": {"strict": True, "contexts": ["ci"]},
             "merge": {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False},
             "form": True, "workflow": "on: pull_request\njobs:\n  ci:\n  check:\n  build:\n", "labels": LABELS,
             "kit_labels": [*LABELS, "from:hub with spaces"]}
    (tmp_path / "state").write_text(json.dumps(state))
    return tmp_path / "hub with spaces"


def run(hub, *args):
    from new_hub import main
    return main(["--hub", str(hub), *args])


def calls(hub):
    return [json.loads(line) for line in (hub.parent / "calls").read_text().splitlines()]


def project(hub, *options):
    return subprocess.run([sys.executable, str(KIT / "skills/new-project/run.py"),
                           "team/product", str(hub), *options], cwd=hub.parent, capture_output=True, text=True)


def repo_state(hub, **updates):
    path = hub.parent / "state"
    state = json.loads(path.read_text())
    if updates:
        state.update(updates)
        path.write_text(json.dumps(state))
    return state


def owner_hub():
    """Install the kit-owner hub, as on the owner's machine, where product hubs label kit issues."""
    assert run(KIT.parent, "--kit-owner", "--adopt", "--repo", "team/agent-kit") == 0


def test_offline_rerun_makes_zero_gh_calls(offline):
    args = ("--repo", "team/product")
    assert run(offline, *args) == 0
    (offline.parent / "calls").write_text("")
    repo_state(offline, exists=False, lookup_error="error connecting to api.github.com")
    assert run(offline, *args) == 0
    assert calls(offline) == []


def test_kit_owner_create_skips_from_label(offline):
    repo_state(offline, exists=False, labels=[], kit_labels=[])
    assert run(KIT.parent, "--repo", "team/product", "--kit-owner", "--adopt", "--create-repo") == 0
    assert repo_state(offline)["labels"] == LABELS
    assert repo_state(offline)["kit_labels"] == []


def test_only_missing_protection_prints_steps_4_and_5(offline):
    repo_state(offline, protection=None)
    result = project(offline)
    assert result.returncode == 1
    steps = result.stdout.split("First setup for team/product\n")[1].splitlines()
    assert [line.split()[:2] for line in steps] == [["4.", "Protect"], ["5.", "Create"]]
    assert "ci" in steps[0] and "--create-labels" in steps[1]


def test_interrupted_create_hints_to_rerun_without_flag(offline):
    repo_state(offline, exists=False, form=False, protection=None, protection_error="protection unavailable")
    interrupted = project(offline, "--create-repo")
    assert interrupted.returncode == 1 and "protection unavailable" in interrupted.stderr
    retry = project(offline, "--create-repo")
    assert retry.returncode == 1 and "already exists" in retry.stderr
    assert "rerun without --create-repo" in retry.stderr.lower()
    resumed = project(offline)
    assert resumed.returncode == 1 and "FAIL team/product main protection" in resumed.stdout
    assert (offline / "CLAUDE.md").is_file()


@pytest.mark.parametrize(("check", "visibility"), [("ci", "private"), ("product-build", "private"), ("ci", "public")])
def test_create_repo_seeds_main_before_protection_and_labels(offline, check, visibility):
    owner_hub()
    repo_state(offline, exists=False, form=False, protection=None, merge={}, labels=[], kit_labels=[])
    options = [] if check == "ci" else ["--required-check", check]
    if visibility == "public":
        options.append("--public")
    result = project(offline, "--create-repo", *options)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "FAIL " not in result.stdout

    commands = calls(offline)
    create = commands.index(["repo", "create", "team/product", f"--{visibility}"])
    assert repo_state(offline)["visibility"] == visibility
    edit = next(i for i, cmd in enumerate(commands) if cmd[:2] == ["repo", "edit"])
    protect = next(i for i, cmd in enumerate(commands) if "PUT" in cmd)
    labels = [cmd for cmd in commands if cmd[:2] == ["label", "create"]]
    receive = commands.index(["git-receive-pack", "team/product.git"])
    assert create < receive < edit < protect < commands.index(labels[0])
    assert commands[edit][2] == "team/product"
    assert "repos/team/product/branches/main/protection" in commands[protect]
    assert {"required_pull_request_reviews[required_approving_review_count]=0",
            "enforce_admins=true", "restrictions=null"} <= set(commands[protect])
    expected_labels = [["label", "create", label, "--repo", "team/product"] for label in LABELS]
    expected_labels.append(["label", "create", f"from:{offline.name}", "--repo", "team/agent-kit"])
    assert sorted(labels) == sorted(expected_labels)
    state = repo_state(offline)
    assert state["merge"] == {"allow_squash_merge": True, "allow_merge_commit": False,
                              "allow_rebase_merge": False, "delete_branch_on_merge": True}
    assert state["protection"] == {"strict": True, "contexts": [check]}

    def remote_git(*args):
        return subprocess.check_output(["git", "--git-dir", offline.parent / "remote.git", *args])

    assert remote_git("rev-list", "--count", "main").strip() == b"1"
    form = ".github/ISSUE_TEMPLATE/task.yml"
    files = remote_git("ls-tree", "-r", "--name-only", "main").decode().splitlines()
    workflow, = [path for path in files if path.startswith(".github/workflows/")]
    assert set(files) == {form, workflow, "CONTRIBUTING.md", ".github/review-lens.md", "AGENTS.md", "CLAUDE.md"}
    assert remote_git("show", f"main:{form}") == (KIT / "templates/github/ISSUE_TEMPLATE/task.yml").read_bytes()
    lens = remote_git("show", "main:.github/review-lens.md")
    assert lens == (KIT / "templates/github/review-lens.md").read_bytes()
    seeded = review_lens.parse_lens(lens.decode())
    assert seeded.checks == ()  # reviews stay as they were until the owner adds checks
    assert seeded.blocking == "contract"  # then only the Done check and the [required] checks block
    # The templates name the default check `ci`. The seeded guides name the hub's required check instead.
    for name, mentions in (("CONTRIBUTING.md", 2), ("AGENTS.md", 1)):
        guide = (KIT / "templates/github" / name).read_text(encoding="utf-8")
        assert guide.count("`ci`") >= mentions
        expected = guide if check == "ci" else guide.replace("`ci`", f"`{check}`")
        assert remote_git("show", f"main:{name}").decode() == expected
    assert remote_git("show", "main:CLAUDE.md") == b"@AGENTS.md\n"
    text = remote_git("show", f"main:{workflow}").decode()
    config = yaml.load(text, Loader=yaml.BaseLoader)
    assert {"push", "pull_request"} <= set(config["on"])
    assert set(config["jobs"]) == {check}
    # A public repo runs every PR branch's code, so no runner variable can send its jobs to a self-hosted runner.
    if visibility == "public":
        assert config["jobs"][check]["runs-on"] == "ubuntu-latest" and "CI_RUNS_ON" not in text
    else:
        assert "vars.CI_RUNS_ON" in config["jobs"][check]["runs-on"]
    assert "from:<hub>" not in (offline / "CLAUDE.md").read_text()  # the owner's machine labels kit issues
    steps = config["jobs"][check]["steps"]
    assert any("placeholder" in s["name"].lower() and "test" in s["name"].lower() for s in steps)
    for step in steps:
        subprocess.run(["sh", "-ec", step["run"]], cwd=offline, check=True)
    assert ["auth", "status"] in commands  # /new-project also ran --check.


def test_create_repo_refuses_existing_without_changes(offline):
    before = repo_state(offline)
    result = project(offline, "--create-repo")
    assert result.returncode == 1 and "already exists" in result.stderr
    assert calls(offline) == [["api", "repos/team/product"]]
    assert not offline.exists() and not (KIT.parent / "hubs.toml").exists()
    assert repo_state(offline) == before


def test_missing_repo_names_create_flag_on_one_line(offline):
    repo_state(offline, exists=False)
    result = project(offline)
    line, = (result.stdout + result.stderr).splitlines()
    assert result.returncode == 1 and "team/product" in line and "--create-repo" in line
    assert calls(offline) == [["api", "repos/team/product"]]
    assert not offline.exists()


def test_create_repo_stops_on_lookup_error(offline):
    repo_state(offline, exists=False, lookup_error="gh: Service Unavailable (HTTP 503)")
    result = project(offline, "--create-repo")
    assert result.returncode == 1 and "503" in result.stderr
    assert calls(offline) == [["api", "repos/team/product"]]
    assert not offline.exists()


def test_create_repo_only_pushes_to_created_repo(offline):
    repo_state(offline, exists=False, push_repo="other/existing")
    result = project(offline, "--create-repo")
    assert result.returncode == 1 and "other/existing" in result.stderr
    assert not any(cmd[0] == "git-receive-pack" for cmd in calls(offline))


def test_create_repo_rejects_invalid_job_id_before_create(offline):
    repo_state(offline, exists=False)
    result = project(offline, "--create-repo", "--required-check", "two words")
    assert result.returncode == 1 and "job ID" in result.stderr
    assert not repo_state(offline)["exists"] and not offline.exists()


@pytest.mark.parametrize(("updates", "step_numbers"), [
    ({"merge": {}, "form": False, "protection": None}, [1, 2, 3, 4, 5]),
    ({"form": False, "protection": None}, [2, 3, 4, 5]),
    ({"form": False, "labels": []}, [2, 3, 5]),
])
def test_existing_repo_ends_with_ordered_fix_steps(offline, capsys, updates, step_numbers):
    state = {"protection": {"strict": True, "contexts": ["build"]}}
    repo_state(offline, **(state | updates))
    result = project(offline, "--required-check", "build")
    assert result.returncode == 1 and "FAIL " in result.stdout
    assert run(offline, "--check") == 1
    instructions = {
        1: ("gh repo edit team/product", "--delete-branch-on-merge"),
        2: ("PR", "task.yml", "workflow", "build"),
        3: ("merge", "green"),
        4: ("Protect", "build"),
        5: ("--create-labels",),
    }
    for output in (result.stdout, capsys.readouterr().out):
        steps = output.split("First setup for team/product\n")[1].splitlines()
        assert [line.split()[0] for line in steps] == [f"{number}." for number in step_numbers]
        for number, line in zip(step_numbers, steps):
            assert all(text in line for text in instructions[number])
    assert not any("PUT" in cmd or "edit" in cmd or "create" in cmd for cmd in calls(offline))


@pytest.mark.parametrize("check", ["ci", "build"])
def test_existing_repo_step_2_puts_the_guides_at_the_repository_root(offline, capsys, check):
    assert run(offline, "--repo", "team/product", "--required-check", check) == 0
    repo_state(offline, form=False, protection={"strict": True, "contexts": [check]})
    capsys.readouterr()
    assert run(offline, "--check") == 1
    step, = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip().startswith("2. ")]
    assert f"CLAUDE.md, and a CONTRIBUTING.md and an AGENTS.md that name the {check!r} check" in step
    assert "CONTRIBUTING.md, AGENTS.md and CLAUDE.md go at the repository root, not in .github/." in step
    assert f"Copy missing files from {KIT / 'templates/github'}." in step
    assert ".github/review-lens.md" in step and (KIT / "templates/github/review-lens.md").is_file()


def test_check_does_not_require_a_review_lens(offline, capsys):
    """A repository that exists can have no lens on main. Its reviews then run as without one."""
    assert run(offline, "--repo", "team/product") == 0
    capsys.readouterr()
    assert run(offline, "--check") == 0
    assert "review-lens" not in capsys.readouterr().out
    assert not any("review-lens" in arg for cmd in calls(offline) for arg in cmd)


TEMPLATE_GUIDE = "<!-- agent-kit template: fill in each TODO, then delete this line. -->\n# Agent guide\n"
GUIDE = {"AGENTS.md": "# Agent guide\n", "CLAUDE.md": "@AGENTS.md\n"}
NO_AGENTS, NO_CLAUDE = "AGENTS.md is missing", "CLAUDE.md is missing"
HAS_TEMPLATE_LINE = "AGENTS.md still has its template line"
NO_IMPORT = "CLAUDE.md has no line @AGENTS.md"


def guide_warnings(out):
    return [line for line in out.splitlines() if "agent guide" in line]


@pytest.mark.parametrize(("guides", "problems"), [
    pytest.param(GUIDE, [], id="complete"),
    pytest.param(GUIDE | {"CLAUDE.md": "# Notes\r\n@AGENTS.md\r\nUse uv.\r\n"}, [], id="import-among-other-lines"),
    pytest.param({}, [NO_AGENTS, NO_CLAUDE], id="no-guide"),
    pytest.param({"CLAUDE.md": "@AGENTS.md\n"}, [NO_AGENTS], id="no-AGENTS.md"),
    pytest.param(GUIDE | {"AGENTS.md": TEMPLATE_GUIDE}, [HAS_TEMPLATE_LINE], id="template-line"),
    pytest.param({"AGENTS.md": "# Agent guide\n"}, [NO_CLAUDE], id="no-CLAUDE.md"),
    pytest.param(GUIDE | {"CLAUDE.md": "Read AGENTS.md first.\n"}, [NO_IMPORT], id="no-import"),
    pytest.param({"AGENTS.md": TEMPLATE_GUIDE, "CLAUDE.md": ""}, [HAS_TEMPLATE_LINE, NO_IMPORT], id="two-problems"),
])
def test_check_warns_once_about_each_problem_of_an_agent_guide(offline, capsys, guides, problems):
    assert run(offline, "--repo", "team/product") == 0
    repo_state(offline, guides=guides)
    capsys.readouterr()
    assert run(offline, "--check") == 0
    expected = [f"WARN team/product agent guide on main: {', '.join(problems)}"] if problems else []
    assert guide_warnings(capsys.readouterr().out) == expected


def test_check_warns_about_a_seeded_guide_until_the_repo_fills_it_in(offline, capsys):
    repo_state(offline, exists=False, form=False, protection=None, merge={}, labels=[])
    assert project(offline, "--create-repo").returncode == 0
    assert run(offline, "--check") == 0
    assert guide_warnings(capsys.readouterr().out) == [
        f"WARN team/product agent guide on main: {HAS_TEMPLATE_LINE}"]


def test_check_says_when_it_could_not_read_the_agent_guide(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    error = "gh: Service Unavailable (HTTP 503)"
    repo_state(offline, guides={}, guide_errors={"CLAUDE.md": error})
    capsys.readouterr()
    assert run(offline, "--check") == 0
    assert guide_warnings(capsys.readouterr().out) == [
        f"WARN team/product agent guide on main: {NO_AGENTS}, could not read CLAUDE.md: {error}"]


@pytest.mark.parametrize("guides", [GUIDE, {}], ids=["complete", "missing"])
def test_check_reads_each_file_of_the_agent_guide_with_one_call(offline, guides):
    assert run(offline, "--repo", "team/product") == 0
    repo_state(offline, guides=guides)
    (offline.parent / "calls").write_text("")
    assert run(offline, "--check") == 0
    assert [cmd for cmd in calls(offline) if any(name in cmd[-1] for name in GUIDE)] == [
        ["api", "-H", "Accept: application/vnd.github.raw+json", f"repos/team/product/contents/{name}?ref=main"]
        for name in GUIDE]
    assert calls(offline).count(["api", "repos/team/product"]) == 1  # only the read of the merge settings


@pytest.mark.parametrize(("updates", "status"), [({}, 0), ({"form": False, "protection": None, "labels": []}, 1)],
                         ids=["ready-repo", "first-setup"])
def test_the_agent_guide_warning_changes_no_exit_status_or_setup_step(offline, capsys, updates, status):
    assert run(offline, "--repo", "team/product") == 0
    outputs = []
    for guide in ({"guides": GUIDE}, {"guides": {}}, {"guide_errors": dict.fromkeys(GUIDE, "gh: HTTP 503")}):
        repo_state(offline, **updates, **guide)
        capsys.readouterr()
        assert run(offline, "--check") == status
        out = capsys.readouterr().out
        warnings = guide_warnings(out)
        assert len(warnings) == (guide != {"guides": GUIDE})
        outputs.append([line for line in out.splitlines() if line not in warnings])
    assert outputs[0] == outputs[1] == outputs[2]
    assert ("First setup for team/product" in outputs[0]) == bool(status)


def test_check_expects_no_agent_guide_in_the_kits_own_repo(offline, capsys):
    """stack_check.py keeps agent guides out of the kit, so a warning there could never go away."""
    owner_hub()
    with (KIT.parent / "hub.toml").open("a") as config:
        config.write('"team/other" = "ci"\n')
    repo_state(offline, guides={})
    capsys.readouterr()
    run(KIT.parent, "--check")
    assert guide_warnings(capsys.readouterr().out) == [
        f"WARN team/other agent guide on main: {NO_AGENTS}, {NO_CLAUDE}"]


def test_private_review_references_stay_in_the_folder_that_no_repo_can_take():
    """A hub can hold a repo named review-refs, whose checkout could commit $hub/review-refs. Codex review of PR #128."""
    import new_hub
    guide = (KIT / "skills/coordinator/references/review-lens.md").read_text(encoding="utf-8")
    assert {path.split("/")[1] for path in re.findall(r"\$hub/[\w./-]+", guide)} == {"notes"}
    assert "`$hub/notes/review-refs/`" in guide
    new_hub.validate_config({"repos": {"team/review-refs": "ci"}, "kit": str(KIT), "kit_owner": False})
    with pytest.raises(ValueError, match="conflicts with the hub layout"):
        new_hub.validate_config({"repos": {"team/notes": "ci"}, "kit": str(KIT), "kit_owner": False})


def test_contributing_template_lists_every_automation_label():
    import new_hub
    guide = (KIT / "templates/github/CONTRIBUTING.md").read_text(encoding="utf-8")
    assert [label for label in new_hub.LABELS if f"`{label}`" not in guide] == []


def test_existing_repo_read_error_reports_failure_without_first_setup(offline):
    repo_state(offline, read_error="gh: Service Unavailable (HTTP 503)")
    result = project(offline)
    assert result.returncode == 1 and "503" in result.stdout
    assert "first PR" not in result.stdout


# Issue #224, items 1 and 2: the test run apart from the issue form, and an error apart from a missing part


def failures_of_check(hub, capsys, check="ci", **updates):
    """The FAIL lines of a hub check, and the numbers of the first setup steps after them."""
    assert run(hub, "--repo", "team/product", "--required-check", check) == 0
    repo_state(hub, protection={"strict": True, "contexts": [check]}, **updates)
    capsys.readouterr()
    status = run(hub, "--check")
    out, _, steps = capsys.readouterr().out.partition("First setup for team/product\n")
    failures = [line for line in out.splitlines() if line.startswith("FAIL")]
    assert status == bool(failures)
    return failures, [line.split()[0] for line in steps.splitlines()]


MATRIX = "    strategy:\n      matrix:\n        python: ['3.11', '3.12']\n"
NO_TEST_RUN = (["FAIL team/product test run on main: no job in .github/workflows reports the check 'ci' for a pull "
                "request"], ["2.", "3."])


def on_pull_requests(workflow):
    """The same workflow, or each of the files, with the trigger that makes GitHub run it for a pull request."""
    if isinstance(workflow, dict):
        return {name: on_pull_requests(text) for name, text in workflow.items()}
    return workflow and "on: pull_request\n" + workflow


@pytest.mark.parametrize("workflow", [
    None, "name: ci\njobs:\n  lint:\n", "jobs:\n  ci-lint:\n    name: ci lint\n", "jobs:\n#  ci:\n  lint:\n",
    "defaults:\n  ci:\njobs:\n  lint:\n    env:\n      ci: true\n",
    "jobs:\n  ci:\n    name: Tests\n", "jobs:\n  ci:  # the tests\n\n # old\n    steps: []\n    name: 'Tests' # ci\n",
    "jobs:\n  lint:\n    steps:\n    - uses: a/b\n      name: ci\n      with:\n        name: ci\n",
    "jobs:\n  ci:\n" + MATRIX, "jobs:\n  ci:\n    uses: ./.github/workflows/test.yml\n",
    "jobs:\n  test:\n    name: ${{ matrix.name }}\n" + MATRIX,
    {"a.yml": "jobs:\n  ci:\n    name: Tests\n", "b.yml": "name: ci\njobs:\n  lint:\n    steps: []\nenv:\n  ci:\n"}],
    ids=["no-workflow", "workflow-name", "longer-names", "comment", "other-places", "name-replaces-id",
         "name-after-other-keys", "step-name", "matrix", "called-workflow", "name-from-matrix", "two-workflows"])
def test_check_names_a_test_run_that_is_missing_beside_the_issue_form(offline, capsys, workflow):
    assert failures_of_check(offline, capsys, workflow=on_pull_requests(workflow)) == NO_TEST_RUN


@pytest.mark.parametrize(("check", "workflow"), [
    ("ci", "jobs:\n  ci:\n"), ("ci", "jobs:\r\n    'ci':  # the tests\r\n"), ("ci", 'jobs:\n  test:\n    name: "ci"\n'),
    ("ci", "jobs:\n  ci:\n    steps:\n      - name: Tests\n        with:\n          name: Tests\n"),
    ("ci", "jobs:\n  lint:\n    name: Lint\n\n  ci: &tests\n    # name: Tests\n    name:\n    steps: []\n"),
    ("ci", {"a.yml": "jobs:\n  lint:\n    steps: []\n", "b.yml": "jobs:\n    test:\n        name: ci # the tests\n"}),
    ("Tests", "jobs:\n  ci:\n    name: Tests\n"), ("ci (3.11)", "jobs:\n  ci:\n" + MATRIX),
    ("ci (3.11)", "jobs:\n  test:\n    name: ci\n" + MATRIX),
    ("ci (3.11)", "jobs:\n  test:\n    name: ci (${{ matrix.python }})\n" + MATRIX),
    ("ci / test", "jobs:\n  ci:\n    uses: ./.github/workflows/test.yml\n"), ("a.b", "jobs:\n  x:\n    name: a.b\n")])
def test_check_finds_the_job_of_the_required_check(offline, capsys, check, workflow):
    """The name of a job replaces its ID. A matrix and a called workflow add to the name."""
    assert failures_of_check(offline, capsys, check, workflow=on_pull_requests(workflow)) == ([], [])


@pytest.mark.parametrize(("names", "found"), [
    (["ci.yml"], True), (["ci.yaml"], True), (["ci.yml.disabled", "ci.yml"], True), (["ci.yml.disabled"], False),
    (["ci.yaml.bak", "ci.yml~", "README.md", "ciyml", "yml"], False)])
def test_only_a_file_that_github_runs_counts_as_a_test_run(offline, capsys, names, found):
    assert failures_of_check(offline, capsys, workflow=on_pull_requests({
        "lint.yml": "jobs:\n  lint:\n", **dict.fromkeys(names, "jobs:\n  ci:\n")})) == (
        ([], []) if found else NO_TEST_RUN)


# Issue #232, item 1: a workflow that never runs for a pull request is no test run

JOBS = "jobs:\n  ci:\n    steps: []\n"


def reports_ci(workflow):
    from new_hub import check_names
    return any(re.fullmatch(pattern, "ci") for pattern in check_names(workflow))


@pytest.mark.parametrize("trigger", [
    pytest.param("on:\n  push:\n    branches: [main]\n", id="main"),
    pytest.param("on:\n  push:\n    branches:\n    - main\n    - 'release/*'\n", id="list-of-branches"),
    pytest.param("on:\n  push: {branches: [main]}\n", id="branches-in-flow-style"),
    pytest.param("on: {push: {branches: [main]}, workflow_dispatch: {}}\n", id="flow-style"),
    pytest.param("'on':\r\n  push:\r\n    branches: [main]\r\n", id="quoted-key-and-crlf"),
    pytest.param("on:\n  push:  # not for a pull_request\n    # all\n    branches: [main]\n", id="comments"),
    pytest.param("on: workflow_dispatch  # no push, no pull_request\n", id="comment-after-the-event"),
    pytest.param("on:\n  push:\n    tags: ['*']\n", id="tags"),
    pytest.param("on:\n  push:\n    branches: [main]\n    tags: ['*']\n", id="main-and-tags"),
    pytest.param("on: [workflow_dispatch, workflow_call]\n", id="other-events"),
    pytest.param("on:\n  - schedule\n  - pull_request_review\n", id="list-of-other-events"),
    pytest.param("on:\n  workflow_dispatch:\n    inputs:\n      push:\n      pull_request:\n", id="names-of-inputs"),
    pytest.param("", id="no-event")])
def test_a_workflow_that_never_runs_for_a_pull_request_is_no_test_run(trigger):
    """GitHub reports no check for a pull request then, so autopilot would wait for it without an end."""
    assert not reports_ci(trigger + JOBS) and not reports_ci(JOBS + trigger)


@pytest.mark.parametrize("trigger", [
    pytest.param("on: pull_request\n", id="pull_request"), pytest.param("on: push\n", id="push"),
    pytest.param("on: [workflow_dispatch, push]\n", id="events-in-flow-style"),
    pytest.param("on: [\n  workflow_dispatch,\n  pull_request\n]\n", id="events-on-more-lines"),
    pytest.param("on:\n  - push\n  - workflow_dispatch\n", id="list"),
    pytest.param("on:\n- workflow_dispatch\n- pull_request\n", id="list-without-indent"),
    pytest.param("on:\n  push:\n    branches: [main]\n  pull_request:\n", id="main-and-pull_request"),
    pytest.param("on:\n  pull_request:\n    branches: [main]\n  push:\n    branches: [main]\n", id="base-branch"),
    pytest.param("on: {push: {branches: [main]}, pull_request: {branches: [main]}}\n", id="flow-style"),
    pytest.param("on:\n  pull_request_target:\n", id="pull_request_target"),
    pytest.param('"on":\r\n  pull_request:\r\n', id="quoted-key-and-crlf"),
    pytest.param("on:\n    push:  # branches: all\n    workflow_dispatch:\n", id="push-in-block-style"),
    pytest.param("on:\n  push:\n    paths: ['src/**']\n", id="push-with-paths"),
    pytest.param("on:\n  push:\n    branches: ['**']\n    tags: [v1]\n", id="every-branch"),
    pytest.param("on:\n  push:\n    branches-ignore: [main]\n", id="every-branch-but-main")])
def test_a_workflow_that_runs_for_a_pull_request_is_a_test_run(trigger):
    assert reports_ci(trigger + JOBS) and reports_ci(JOBS + trigger)


@pytest.mark.parametrize(("on_main", "on_each", "expected"), [("ci", "lint", NO_TEST_RUN), ("lint", "ci", ([], []))])
def test_the_events_of_one_workflow_do_not_count_for_another(offline, capsys, on_main, on_each, expected):
    assert failures_of_check(offline, capsys, workflow={
        "a.yml": f"on:\n  push:\n    branches: [main]\njobs:\n  {on_main}:\n",
        "b.yml": f"jobs:\n  {on_each}:\non: [push, pull_request]\n"}) == expected


def test_the_report_of_a_hub_check_keeps_the_reads_that_github_did_not_answer(offline, capsys):
    """Setup starts nothing after such a read. A missing part and a problem on this Mac are no failed read."""
    import new_hub
    owner_hub()
    assert run(offline, "--repo", "team/product") == 0
    repo_state(offline, protection=None, kit_labels=[])
    shutil.rmtree(offline / "product")
    (offline / "CLAUDE.md").unlink()

    def unanswered():
        new_hub.check_hub(report := new_hub.Report(), offline, create_labels=False)
        assert report.failed and report.needs_setup["team/product"] >= {"protection"}
        return report.unanswered
    assert unanswered() == []
    error = "gh: Bad Gateway (HTTP 502)"
    repo_state(offline, errors={"label list": error, "contents/AGENTS.md": error, "graphql": error})
    assert unanswered() == [f"{name}: {error}" for name in (
        f"kit issue label from:{offline.name}", "team/product test run on main", "team/product autopilot label list",
        "team/product agent guide on main, AGENTS.md")]


def test_an_unanswered_read_of_the_workflows_is_no_missing_test_run(offline, capsys):
    error = "gh: Bad Gateway (HTTP 502)"
    assert failures_of_check(offline, capsys, errors={"graphql": error}) == (
        [f"FAIL team/product test run on main: {error}"], [])


PLAN = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"


@pytest.mark.parametrize(("error", "steps"), [(PLAN, ["4.", "5."]), ("gh: API rate limit exceeded (HTTP 403)", [])])
def test_only_a_refusal_because_of_the_plan_is_a_missing_protection(offline, capsys, error, steps):
    (failure,), found = failures_of_check(offline, capsys, errors={"/branches/main/protection": error})
    assert failure.startswith(f"FAIL team/product main protection (ci, strict): {error}. Owner can verify with: ")
    assert found == steps


@pytest.mark.parametrize(("occupied", "folder", "launch", "machine"), [
    (False, None, "Restart", "owner"),
    (False, "chosen folder", "Start", "owner"),
    (True, "chosen folder", "Start", "owner"),
    pytest.param(True, None, "Start", "owner", id="default-beside-kit-owner"),
    pytest.param(True, None, "Start", "user", id="default-beside-registered-hubs"),
])
def test_new_project_via_symlink(tmp_path, kit, occupied, folder, launch, machine):
    installed = tmp_path / "installed"
    installed.symlink_to(kit / "skills/new-project", target_is_directory=True)
    worker = kit / "workers/new_hub.py"
    worker.write_text("import json, sys\nfrom pathlib import Path\n"
                      "with (Path(__file__).parent / 'calls').open('a') as f:\n"
                      "    print(json.dumps(sys.argv[1:]), file=f)\n"
                      "print('OK hub.toml' if '--check' in sys.argv else 'create hub.toml')\n")
    if machine == "user":  # no kit-owner hub. Setup saved the hub folder, and a later hub sorts first in the registry.
        (kit.parent / "setup.json").write_text(json.dumps({"hubs": str(tmp_path / "dev"), "engines": "claude"}))
        hubs = [str(tmp_path / "archive/old"), str(tmp_path / "dev/first")]
        (kit.parent / "hubs.toml").write_text("hubs = " + json.dumps(hubs) + "\n")
    start = tmp_path / "session/start"
    start.mkdir(parents=True)
    if occupied:
        (start / ".hidden").touch()
    repo = "team/product"
    args = [sys.executable, str(installed / "run.py"), repo]
    if folder:
        args.append(folder)
    options = ["--create-repo", "--public"] if machine == "user" else []
    result = subprocess.run([*args, *options], cwd=start, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    hub = start
    if folder:
        hub = start / folder
    elif occupied:
        hub = tmp_path / ("dev/product" if machine == "user" else "product")
    install, check = [json.loads(line) for line in worker.with_name("calls").read_text().splitlines()]
    assert install[install.index("--hub") + 1] == check[check.index("--hub") + 1] == str(hub)
    assert install[install.index("--repo") + 1] == repo and "--check" not in install and "--check" in check
    assert all(option in install for option in options)
    assert launch in result.stdout and str(hub) in result.stdout
    assert "OK hub.toml" not in result.stdout and "create hub.toml" not in result.stdout


def test_install_only_new_project_for_user_and_check_link(offline, capsys):
    from new_hub import main
    assert run(offline, "--repo", "team/product") == 0
    assert run(offline, "--check") == 0
    assert any("WARN" in line and "new-project" in line for line in capsys.readouterr().out.splitlines())
    assert main(["--install-user-skills"]) == 0
    link = Path.home() / ".claude/skills/new-project"
    assert list(link.parent.iterdir()) == [link]
    assert link.is_symlink() and link.samefile(KIT / "skills/new-project")
    before = link.lstat()
    assert main(["--install-user-skills"]) == 0
    assert link.lstat().st_mtime_ns == before.st_mtime_ns
    assert run(offline, "--check") == 0
    assert not any("WARN" in line and "new-project" in line for line in capsys.readouterr().out.splitlines())


@pytest.mark.parametrize("kind", ["file", "directory", "dangling symlink"])
def test_user_skill_conflict_is_preserved(tmp_path, monkeypatch, kind):
    from new_hub import main
    monkeypatch.setenv("HOME", str(tmp_path))
    link = tmp_path / ".claude/skills/new-project"
    link.parent.mkdir(parents=True)
    if kind == "file":
        link.write_text("custom")
    elif kind == "directory":
        link.mkdir()
    else:
        link.symlink_to("elsewhere")
    before = link.lstat()
    assert main(["--install-user-skills"]) == 1
    after = link.lstat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (before.st_ino, before.st_mode, before.st_mtime_ns)


@pytest.mark.parametrize("legacy", [False, True])
def test_guide_lists_every_declared_repo_on_adoption(offline, legacy):
    args = ("--repo", "team/product", "--adopt")
    assert run(offline, *args) == 0
    guide = offline / "CLAUDE.md"
    if legacy:
        guide.write_text(f"# product coordinator\n\nProduct repository: `team/product`\n"
                         f"Kit checkout: `{KIT}`\nKit-owner hub: **no**\n"
                         "The coordinator skill handles setup, session start and product work.\n\nOwner instructions.\n")
    else:
        guide.unlink()
    with (offline / "hub.toml").open("a") as config:
        config.write('"team/agent-kit" = "check"\n"another/third" = "build"\n')
    before = guide.read_bytes() if legacy else None
    assert run(offline, *args, "--dry-run") == 0
    assert (guide.read_bytes() if guide.exists() else None) == before
    assert run(offline, *args) == 0
    content = guide.read_text()
    assert all(f"`{repo}`" in content for repo in ("team/product", "team/agent-kit", "another/third"))
    if legacy:
        assert content.endswith("Owner instructions.\n")
    mtime = guide.stat().st_mtime_ns
    assert run(offline, *args) == 0
    assert guide.stat().st_mtime_ns == mtime


def test_install_check_and_reinstall(offline):
    hub = offline
    args = ["--repo", "team/product"]
    cli = [sys.executable, str(KIT / "workers/new_hub.py"), "--hub", str(hub), *args]
    subprocess.run([*cli, "--dry-run"], cwd=hub.parent, check=True)
    assert not hub.exists() and not (hub.parent / "calls").exists()
    subprocess.run(cli, cwd=hub.parent, check=True)
    assert (hub / "product/.git").is_dir()
    guide = (hub / "CLAUDE.md").read_text()
    assert len(guide.splitlines()) <= 7  # six lines, and one more on a machine without a kit-owner hub
    assert not any(name in guide for name in ("/coord-", "/kit-help", "/kit-map", "/tidy-memory"))
    for item in ("team/product", str(KIT), "Kit-owner hub: **no**", "coordinator skill"):
        assert item in guide
    assert (hub / "notes/coordinator-resume.md").is_file()
    for source in (KIT / "skills").glob("*/SKILL.md"):
        link = hub / ".claude/skills" / source.parent.name
        assert link.is_symlink() and link.resolve() == source.parent
    before = {p: p.lstat().st_mtime_ns for p in hub.rglob("*")}
    assert run(hub, *args) == 0
    assert {p: p.lstat().st_mtime_ns for p in hub.rglob("*")} == before
    assert calls(hub) == [["api", "repos/team/product"], ["repo", "clone", "team/product", str(hub / "product")]]
    assert run(hub, "--check") == 0


def test_adopt_preserves_files_and_remembers_sibling_clones(offline, capsys):
    hub = offline
    (hub / "notes").mkdir(parents=True)
    for path in ("CLAUDE.md", "notes/coordinator-resume.md"):
        (hub / path).write_bytes(b"owner text\r\n")
    other = hub / "second"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "git@github.com:other/second.git"], check=True)
    assert run(hub, "--adopt", "--repo", "team/product") == 0
    for path in ("CLAUDE.md", "notes/coordinator-resume.md"):
        assert (hub / path).read_bytes() == b"owner text\r\n"
    assert run(hub, "--check") == 0
    shutil.rmtree(other)
    assert run(hub, "--check") == 1
    assert any("FAIL" in s and "other/second" in s and "clone" in s for s in capsys.readouterr().out.splitlines())


def test_check_requires_the_worker_claude_home(offline, ready_worker_home, capsys):
    hub = offline
    assert run(hub, "--repo", "team/product") == 0
    assert run(hub, "--check") == 0
    (ready_worker_home.parent / "claude worker home/settings.json").write_text("{}")
    capsys.readouterr()
    assert run(hub, "--check") == 1
    assert any("FAIL" in line and "Claude home" in line for line in capsys.readouterr().out.splitlines())


def test_check_reports_independent_failures_and_only_creates_missing_labels(offline, ready_worker_home, capsys):
    hub = offline
    assert run(hub, "--repo", "team/product", "--required-check", "build") == 0
    state_file = hub.parent / "state"
    state = json.loads(state_file.read_text())
    state.update(login=False, form=False, labels=[*LABELS[1:], "from:hub with spaces"])
    state["protection"]["strict"] = False
    state["merge"]["allow_rebase_merge"] = True
    state_file.write_text(json.dumps(state))
    (ready_worker_home / "auth.json").unlink()
    (hub / "CLAUDE.md").unlink()
    link = hub / ".claude/skills/coordinator"
    link.unlink()
    link.symlink_to(hub)
    assert run(hub, "--check") == 1
    out = capsys.readouterr().out
    for item in ("auth", "protection", "squash", "issue form", "autopilot", "Codex", "CLAUDE.md", "skill coordinator"):
        assert any("FAIL" in line and item in line for line in out.splitlines()), out
    assert "required check 'build'" in out and "strict" in out and "gh repo edit" in out
    assert state == json.loads(state_file.read_text())
    state["login"] = True
    state_file.write_text(json.dumps(state))
    assert run(hub, "--check", "--create-labels") == 1  # Other failures remain.
    assert [cmd[2] for cmd in calls(hub) if cmd[:2] == ["label", "create"]] == ["autopilot"]
    assert not any("PATCH" in cmd or "PUT" in cmd or "edit" in cmd for cmd in calls(hub))


NO_CHECK, NOT_STRICT = "the required check 'ci'", "strict updates"


def protection_failure(hub, capsys, protection):
    assert run(hub, "--repo", "team/product") == 0
    repo_state(hub, protection=protection)
    capsys.readouterr()
    assert run(hub, "--check") == 1
    line, = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL")]
    return line


def test_an_unprotected_main_prints_the_owner_command(offline, capsys):
    assert protection_failure(offline, capsys, None) == (
        "FAIL team/product main protection (ci, strict): missing strict protection for 'ci'. Owner command: "
        "gh api --method PUT repos/team/product/branches/main/protection -F 'required_status_checks[strict]=true' "
        "-f 'required_status_checks[contexts][]=ci' -F enforce_admins=true "
        "-F 'required_pull_request_reviews[required_approving_review_count]=0' -F restrictions=null")


@pytest.mark.parametrize(("protection", "missing", "present"), [
    ({"strict": False, "contexts": ["ci"]}, [NOT_STRICT], [NO_CHECK]),
    ({"strict": True, "contexts": ["wrong"]}, [NO_CHECK], [NOT_STRICT]),
    ({"strict": False, "contexts": []}, [NO_CHECK, NOT_STRICT], []),
    ({}, [NO_CHECK, NOT_STRICT], []),
], ids=["not-strict", "other-check", "neither", "no-status-checks"])
def test_other_protection_names_what_is_missing_without_a_command(offline, capsys, protection, missing, present):
    line = protection_failure(offline, capsys, protection)
    assert all(text in line for text in missing) and not any(text in line for text in present)
    assert "GitHub's settings" in line and "gh api" not in line and "command" not in line


def test_protection_accepts_a_check_that_is_bound_to_an_app(offline):
    assert run(offline, "--repo", "team/product") == 0
    repo_state(offline, protection={"strict": True, "checks": [{"context": "ci", "app_id": 15368}]})
    assert run(offline, "--check") == 0


def test_refuses_an_occupied_clone_path(offline):
    product = offline / "product"
    product.mkdir(parents=True)
    (product / "keep").write_bytes(b"mine")
    assert run(offline, "--adopt", "--repo", "team/product") == 1
    assert (product / "keep").read_bytes() == b"mine"
    assert not (offline.parent / "calls").exists()


def test_reports_retired_kit_skill_but_keeps_custom_skills(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    skills = offline / ".claude/skills"
    (skills / "my-skill").mkdir()
    assert run(offline, "--check") == 0
    retired = skills / "old-action"
    retired.symlink_to(KIT / "skills/old-action")
    assert run(offline, "--check") == 1
    assert any("FAIL" in line and "old-action" in line for line in capsys.readouterr().out.splitlines())
    assert retired.is_symlink()


def test_conflicting_clone_and_guidance_name_is_refused_before_install(offline):
    assert run(offline, "--repo", "team/CLAUDE.md") == 1
    assert not offline.exists()


def test_invalid_check_cannot_create_a_broken_inventory(offline):
    assert run(offline, "--repo", "team/product", "--required-check", "ci\nsecond line") == 1
    assert not offline.exists()


@pytest.mark.parametrize(("plugins", "warn"), [
    ([], True),
    ([{"id": "pstack@cursor-plugins", "enabled": False}], True),
    ([{"id": "pstack@cursor-plugins", "enabled": True}], False),
    ([{"id": "pstack@cursor-plugins", "scope": "project", "projectPath": "/elsewhere", "enabled": True}], True),
])
def test_claude_pstack_warning_is_hub_specific_and_nonfatal(offline, capsys, plugins, warn):
    assert run(offline, "--repo", "team/product") == 0
    (offline / "plugins.json").write_text(json.dumps(plugins))
    assert run(offline, "--check") == 0
    warnings = [line for line in capsys.readouterr().out.splitlines() if "WARN" in line and "pstack" in line]
    assert bool(warnings) == warn


def test_adopt_refreshes_old_kit_links_and_preserves_custom_links(offline):
    args = ("--repo", "team/product", "--adopt")
    assert run(offline, *args) == 0
    skills = offline / ".claude/skills"
    retired = skills / "coord-start"
    retired.symlink_to(KIT / "skills/coord-start")
    custom = skills / "coord-custom"
    custom.symlink_to(offline / "custom")
    assert run(offline, *args, "--dry-run") == 0
    assert retired.is_symlink()
    assert run(offline, *args) == 0
    assert not retired.is_symlink()
    assert custom.is_symlink()
    assert (skills / "coordinator/SKILL.md").is_file()


CODEX_RULES = ".codex/rules/agent-kit.rules"


def codex_paths():
    return ["AGENTS.md", *(f".agents/skills/{source.parent.name}" for source in sorted(KIT.glob("skills/*/SKILL.md"))),
            CODEX_RULES]


def codex_warnings(out):
    return [line for line in out.splitlines() if line.startswith("WARN") and "Codex" in line]


def remove_codex_items(hub):
    """Turn the hub into one from before the kit supported Codex sessions."""
    (hub / "AGENTS.md").unlink()
    shutil.rmtree(hub / ".agents")
    shutil.rmtree(hub / ".codex")


@pytest.mark.parametrize("existing", [False, True], ids=["new-hub", "existing-hub"])
def test_install_adds_what_a_codex_session_loads(offline, capsys, existing):
    args = ("--repo", "team/product")
    if existing:
        assert run(offline, *args) == 0
        remove_codex_items(offline)
        args += ("--adopt",)
    before = {path: path.lstat().st_mtime_ns for path in (offline / ".claude").rglob("*")}
    capsys.readouterr()
    assert run(offline, *args, "--dry-run") == 0
    planned = capsys.readouterr().out
    assert [path for path in codex_paths() if f" {offline / path}" not in planned] == []
    assert not any(os.path.lexists(offline / path) for path in (*codex_paths(), ".agents", ".codex"))

    assert run(offline, *args) == 0
    assert capsys.readouterr().err == ""
    guide = offline / "AGENTS.md"
    assert guide.is_symlink() and guide.readlink() == Path("CLAUDE.md")  # the link survives a move of the hub
    assert guide.read_bytes() == (offline / "CLAUDE.md").read_bytes()
    links = sorted((offline / ".agents/skills").iterdir())
    assert [link.name for link in links] == [source.parent.name for source in sorted(KIT.glob("skills/*/SKILL.md"))]
    assert all(link.is_symlink() and link.readlink() == KIT / "skills" / link.name for link in links)
    # A .codex/config.toml could make require_profiles_apply() refuse worker runs.
    assert [path for path in (offline / ".codex").rglob("*") if path.is_file()] == [offline / CODEX_RULES]
    assert f'"{KIT}/workers/kit_map.py"], decision="allow"' in (offline / CODEX_RULES).read_text()
    if existing:
        assert {path: path.lstat().st_mtime_ns for path in (offline / ".claude").rglob("*")} == before
    assert run(offline, "--check") == 0
    assert codex_warnings(capsys.readouterr().out) == []


def test_reinstall_without_adopt_leaves_a_hub_from_before_codex_support_unchanged(offline, capsys):
    """The rules let commands run outside the sandbox, so an existing hub gets them only with --adopt."""
    args = ("--repo", "team/product")
    assert run(offline, *args) == 0
    remove_codex_items(offline)
    before = {path: path.lstat().st_mtime_ns for path in (offline, *offline.rglob("*"))}
    capsys.readouterr()
    for options in (("--dry-run",), ()):
        assert run(offline, *args, *options) == 0
        assert capsys.readouterr() == ("", "")
        assert {path: path.lstat().st_mtime_ns for path in (offline, *offline.rglob("*"))} == before
    assert run(offline, "--check") == 0
    warning, = codex_warnings(capsys.readouterr().out)
    assert f"missing: {', '.join(codex_paths())}." in warning and "--adopt" in warning


def test_rerun_without_adopt_finishes_an_interrupted_new_hub_with_its_codex_files(offline, capsys):
    """setup.py and the --create-repo hint finish a new hub with a plain rerun, which must not lose these files."""
    repo_state(offline, exists=False, form=False, protection=None, protection_error="protection unavailable")
    assert run(offline, "--repo", "team/product", "--create-repo") == 1
    assert not (offline / "CLAUDE.md").exists()
    assert run(offline, "--repo", "team/product") == 0
    capsys.readouterr()
    run(offline, "--check")
    assert codex_warnings(capsys.readouterr().out) == []
    assert (offline / "AGENTS.md").read_bytes() == (offline / "CLAUDE.md").read_bytes()


def test_repeated_adopt_names_each_codex_file_that_it_keeps(offline, capsys):
    args = ("--adopt", "--repo", "team/product")
    assert run(offline, *args) == 0
    before = {path: path.lstat().st_mtime_ns for path in offline.rglob("*")}
    capsys.readouterr()
    for options in (("--dry-run",), ()):
        assert run(offline, *args, *options) == 0
        assert capsys.readouterr().err.splitlines() == [
            f"keep {offline / path}: it matches the kit's version" for path in codex_paths()]
    assert {path: path.lstat().st_mtime_ns for path in offline.rglob("*")} == before

    (offline / CODEX_RULES).write_text("custom")
    (offline / ".agents/skills/kit-map").unlink()
    (offline / "CLAUDE.md").unlink()  # AGENTS.md still links to it, and the same run writes it again
    assert run(offline, *args) == 0
    out, err = capsys.readouterr()
    assert f"link {offline / '.agents/skills/kit-map'} -> " in out
    assert err.splitlines() == [
        *(f"keep {offline / path}: it matches the kit's version" for path in codex_paths()[:-1]
          if path != ".agents/skills/kit-map"),
        f"keep {offline / CODEX_RULES}: it differs from the kit's version"]
    assert (offline / CODEX_RULES).read_text() == "custom"


def test_adopt_keeps_and_names_codex_files_that_are_already_there(offline, capsys):
    own = {"AGENTS.md": b"owner text\r\n", ".agents/skills/kit-map/SKILL.md": b"own skill", CODEX_RULES: b"\xff own"}
    for name, content in own.items():
        (offline / name).parent.mkdir(parents=True, exist_ok=True)
        (offline / name).write_bytes(content)
    dangling = offline / ".agents/skills/kit-help"
    dangling.symlink_to("elsewhere")
    kept = ["AGENTS.md", ".agents/skills/kit-help", ".agents/skills/kit-map", CODEX_RULES]
    # /new-project hides the installer's stdout, so the kept files are named on stderr.
    adopted = project(offline, "--adopt")
    assert adopted.returncode == 0, adopted.stdout + adopted.stderr
    named = [line.split(": ")[0] for line in adopted.stderr.splitlines()]
    assert named == [f"keep {offline / path}" for path in kept]
    assert {name: (offline / name).read_bytes() for name in own} == own
    assert dangling.readlink() == Path("elsewhere")
    assert (offline / ".agents/skills/coordinator/SKILL.md").is_file()
    assert run(offline, "--check") == 0
    warning, = codex_warnings(capsys.readouterr().out)
    assert [path for path in codex_paths() if path in warning] == kept
    assert "different: " + ", ".join(kept) in warning and "missing: " not in warning


@pytest.mark.parametrize("status", [0, 1])
def test_check_warns_once_about_codex_items_without_changing_the_exit_status(offline, capsys, status):
    assert run(offline, "--repo", "team/product") == 0
    repo_state(offline, form=not status)
    capsys.readouterr()
    assert run(offline, "--check") == status
    clean = capsys.readouterr().out.splitlines()
    assert codex_warnings("\n".join(clean)) == []

    def warning():
        assert run(offline, "--check") == status
        lines = capsys.readouterr().out.splitlines()
        line, = codex_warnings("\n".join(lines))
        assert [other for other in lines if other != line] == clean
        return line

    for path in codex_paths():
        item = offline / path
        moved = item.rename(offline / "moved")
        assert f"missing: {path}." in warning()
        item.write_text("custom")
        assert f"different: {path}." in warning()
        item.unlink()
        moved.rename(item)
    (offline / "AGENTS.md").unlink()
    shutil.rmtree(offline / ".agents")
    (offline / CODEX_RULES).write_text("custom")
    assert f"missing: {', '.join(codex_paths()[:-1])}; different: {CODEX_RULES}." in warning()
    (KIT / "templates/hub/agent-kit.rules").unlink()
    assert "could not check" in warning()


@pytest.mark.parametrize("folder", [".agents", ".codex"])
def test_install_writes_no_codex_item_outside_the_hub(offline, capsys, folder):
    """A hub's .codex can be a link to the owner's ~/.codex, which the kit never changes."""
    personal = Path.home() / folder
    personal.mkdir(parents=True)
    offline.mkdir()
    (offline / folder).symlink_to(personal)
    assert run(offline, "--adopt", "--repo", "team/product") == 1
    assert "points outside the hub" in capsys.readouterr().err
    assert list(personal.iterdir()) == []


@pytest.mark.parametrize("name", [".agents", ".codex", "AGENTS.md", "agents.md", ".Codex"])
def test_hub_refuses_a_repo_named_like_a_codex_item(offline, capsys, name):
    assert run(offline, "--repo", f"team/{name}") == 1
    assert "conflicts with the hub layout" in capsys.readouterr().err
    assert not offline.exists()


def write_inventory(hub, kit, repo):
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "hub.toml").write_text(f'kit = {json.dumps(str(kit))}\n'
                                  f'kit_owner = {str(hub == kit.parent).lower()}\n'
                                  f'[repos]\n"{repo}" = "ci"\n')


@pytest.fixture
def runner_hubs(tmp_path, monkeypatch):
    """Two real hub inventories, with a nested working directory in the project.

    world and claude_world take it before their ready home, so it gives git the test homes' settings before git init.
    """
    import new_hub
    isolate_machine_settings(tmp_path, monkeypatch)
    owner, project = tmp_path / "production", tmp_path / "product hub"
    kit = owner / "agent-kit"
    monkeypatch.setattr(new_hub, "KIT", kit)
    write_inventory(owner, kit, "team/agent-kit")
    write_inventory(project, kit, "octo/project")
    for checkout, slug in [(kit, "team/agent-kit"), (project / "project", "octo/project")]:
        subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                        f"https://github.com/{slug}.git"], check=True)
    (owner / "hubs.toml").write_text("hubs = " + json.dumps([str(owner), str(project)]))
    nested = project / "notes/today"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    return owner, project


def test_registry_and_managed_permissions(offline, capsys):
    owner, project, other = KIT.parent, offline, offline.parent / "other hub"
    assert run(owner, "--kit-owner", "--adopt", "--repo", "team/agent-kit") == 0
    settings = project / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    custom = {"permissions": {"allow": ["Read"], "deny": ["Bash(foo)", "Edit(/custom/**)"]}, "theme": "dark"}
    settings.write_text(json.dumps(custom))
    assert run(project, "--adopt", "--repo", "team/product") == 0
    assert run(other, "--repo", "team/other") == 0
    assert run(project, "--adopt", "--repo", "team/product") == 0
    registry = owner / "hubs.toml"
    assert sorted(tomllib.loads(registry.read_text())["hubs"]) == sorted(map(str, [owner, project, other]))
    generated = {f"{tool}(/{root}/**)" for tool in ("Write", "Edit", "NotebookEdit")
                 for root in (owner, KIT, other)}
    data = json.loads(settings.read_text())
    assert data == custom | {"permissions": {"allow": ["Read"], "deny": data["permissions"]["deny"]},
                             "hooks": {"UserPromptSubmit": [open_items_entry(project)]},
                             "statusLine": small_map_line(project)}
    assert set(data["permissions"]["deny"]) == generated | set(custom["permissions"]["deny"])
    owner_rules = json.loads((owner / ".claude/settings.json").read_text())["permissions"]["deny"]
    assert set(owner_rules) == {f"{tool}(/{root}/**)" for root in (project, other)
                                for tool in ("Write", "Edit", "NotebookEdit")}
    data["permissions"]["deny"].remove(f"Write(/{KIT}/**)")
    settings.write_text(json.dumps(data))
    registry.write_text("hubs = " + json.dumps(list(map(str, [owner, project]))))
    assert run(project, "--check") == 1
    report = capsys.readouterr().out
    assert "missing" in report and "stale" in report and str(other) in report
    assert run(project, "--adopt", "--repo", "team/product") == 0
    assert run(project, "--check") == 0
    assert "Edit(/custom/**)" in settings.read_text() and str(other) not in settings.read_text()
    project.rename(project.with_name("moved"))
    assert run(owner, "--check") == 1
    assert any(str(project) in line and "FAIL" in line for line in capsys.readouterr().out.splitlines())


def open_items_entry(hub):
    command = f"python3 {KIT}/workers/open_items.py --hub '{hub}' || true"  # only the hub's path has a space
    return {"hooks": [{"type": "command", "command": command}]}


def small_map_line(hub):
    return {"type": "command", "refreshInterval": 60,
            "command": f"python3 {KIT}/workers/kit_map.py --tail --status-line --hub '{hub}' || true"}


def map_warnings(out):
    return [line for line in out.splitlines() if line.startswith("WARN small kit map")]


def hook_warnings(out):
    return [line for line in out.splitlines() if line.startswith("WARN") and "open items" in line]


OWNER_HOOKS = {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}],
               "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "command", "command": "date", "timeout": 3},
                                                              {"type": "http", "url": "http://localhost:1"}]}]}


@pytest.mark.parametrize("hooks", [None, {}, OWNER_HOOKS], ids=["none", "empty", "owner"])
def test_install_adds_one_open_items_hook_and_keeps_the_owners_settings(offline, hooks):
    settings = offline / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    custom = {"theme": "dark", **({} if hooks is None else {"hooks": hooks})}
    settings.write_text(json.dumps(custom))
    assert run(offline, "--adopt", "--repo", "team/product") == 0
    data = json.loads(settings.read_text())
    own = (hooks or {}).get("UserPromptSubmit", [])
    assert data == {"theme": "dark", "permissions": data["permissions"],
                    "hooks": {**(hooks or {}), "UserPromptSubmit": [*own, open_items_entry(offline)]},
                    "statusLine": small_map_line(offline)}
    before = settings.read_bytes(), settings.stat().st_mtime_ns
    for options in ([], ["--adopt"]):
        assert run(offline, *options, "--repo", "team/product") == 0
        assert (settings.read_bytes(), settings.stat().st_mtime_ns) == before


def test_a_hook_that_the_owner_moved_or_gave_options_is_not_added_again(offline):
    assert run(offline, "--repo", "team/product") == 0
    settings = offline / ".claude/settings.json"
    data = json.loads(settings.read_text())
    entry, = data["hooks"]["UserPromptSubmit"]
    entry["hooks"] = [{"type": "command", "command": "date"}, entry["hooks"][0] | {"timeout": 9}]
    settings.write_text(json.dumps(data, indent=2) + "\n")
    before = settings.read_bytes()
    assert run(offline, "--repo", "team/product") == 0
    assert settings.read_bytes() == before


def test_install_adds_the_open_items_hook_only_to_its_own_hub(offline):
    owner_hub()
    settings = KIT.parent / ".claude/settings.json"
    data = json.loads(settings.read_text())
    del data["hooks"]
    settings.write_text(json.dumps(data))
    assert run(offline, "--repo", "team/product") == 0
    assert "hooks" not in json.loads(settings.read_text())


def test_dry_run_adds_no_open_items_hook(offline):
    settings = offline / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    assert run(offline, "--adopt", "--repo", "team/product", "--dry-run") == 0
    assert settings.read_text() == "{}"


@pytest.mark.parametrize("hooks", [[], None, {"UserPromptSubmit": "date"}, {"UserPromptSubmit": ["date"]},
                                   {"UserPromptSubmit": [{"command": "date"}]}])
def test_install_and_check_name_invalid_hooks_and_keep_them(offline, capsys, hooks):
    assert run(offline, "--repo", "team/product") == 0
    settings = offline / ".claude/settings.json"
    settings.write_text(json.dumps(json.loads(settings.read_text()) | {"hooks": hooks}, indent=2) + "\n")
    before = settings.read_bytes()
    capsys.readouterr()
    assert run(offline, "--repo", "team/product") == 1
    assert f"invalid hooks in {settings}" in capsys.readouterr().err
    assert run(offline, "--check") == 0
    warning, = hook_warnings(capsys.readouterr().out)
    assert f"invalid hooks in {settings}" in warning
    assert settings.read_bytes() == before


def test_check_warns_about_a_missing_open_items_hook_without_failing(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    capsys.readouterr()
    assert run(offline, "--check") == 0
    assert hook_warnings(capsys.readouterr().out) == []
    settings = offline / ".claude/settings.json"
    data = json.loads(settings.read_text())
    data["hooks"] = OWNER_HOOKS
    settings.write_text(json.dumps(data))
    before = settings.read_bytes()
    assert run(offline, "--check") == 0
    out = capsys.readouterr().out
    warning, = hook_warnings(out)
    assert "missing" in warning and "new_hub.py" in warning and "FAIL" not in out
    assert settings.read_bytes() == before


@pytest.mark.parametrize("own", [{"type": "command", "command": "date"}, {"type": "command"}, "date", None])
def test_the_owners_own_status_line_stays_with_a_warning(offline, capsys, own):
    settings = offline / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"statusLine": own}))
    for options in (["--adopt"], []):
        assert run(offline, *options, "--repo", "team/product") == 0
        assert json.loads(settings.read_text())["statusLine"] == own
    before = settings.read_bytes()
    capsys.readouterr()
    assert run(offline, "--check") == 0
    warning, = map_warnings(capsys.readouterr().out)
    assert "the owner's own statusLine" in warning and str(settings) in warning
    assert settings.read_bytes() == before


def map_shown(hub, capsys, command):
    """Whether --check finds the small kit map in a status line with this command."""
    settings = hub / ".claude/settings.json"
    settings.write_text(json.dumps(json.loads(settings.read_text()) | {
        "statusLine": {"type": "command", "command": command, "padding": 0}}))
    capsys.readouterr()
    assert run(hub, "--check") == 0
    return not map_warnings(capsys.readouterr().out)


def test_check_finds_the_map_in_the_owners_own_status_line(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    script = f"{KIT}/workers/kit_map.py"
    shown = f"python3 {script} --tail --hub '{offline}'"
    for command in (shown, f"date; {shown}", f"{shown} || true", small_map_line(offline)["command"],
                    f'sh -c "date; python3 \\"{script}\\" --tail --hub \\"{offline}\\""', f"echo $({shown})"):
        assert map_shown(offline, capsys, command), command
    for command in ("date", "", f"python3 {script} --hub '{offline}'", f"python3 {script} --tail --hub '{offline}-2'",
                    f"python3 {script} --tail --hub '{offline}/product'", f"# {shown}\ndate",
                    f"python3 /old/kit/workers/kit_map.py --tail --hub '{offline}'", f"date; echo 'it is {script}"):
        assert not map_shown(offline, capsys, command), command


def test_check_finds_the_map_in_the_script_of_the_owners_status_line(offline, capsys):
    """Claude Code's own /statusline writes such a script, so the owner adds the command there."""
    assert run(offline, "--repo", "team/product") == 0
    shown = f"python3 {KIT}/workers/kit_map.py --tail --hub '{offline}'"
    for path, command in ((Path.home() / ".claude/line.sh", "bash ~/.claude/line.sh"),
                          (Path.home() / ".claude/line.sh", 'sh "$HOME/.claude/line.sh" /dev/zero'),
                          (offline / "my line.sh", f"'{offline}/my line.sh'"), (offline / "my line.sh", "sh 'my line.sh'")):
        path.parent.mkdir(parents=True, exist_ok=True)
        for content, found in (("#!/bin/sh\ndate\n", False), (f"#!/bin/sh\n# {shown}\ndate\n", False),
                               (f"#!/bin/sh\ndate\n  {shown}\n", True)):
            path.write_text(content)
            assert map_shown(offline, capsys, command) == found, (command, content)
        path.unlink()
        assert not map_shown(offline, capsys, command)


def test_check_warns_about_a_missing_status_line_without_failing(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    capsys.readouterr()
    assert run(offline, "--check") == 0
    assert map_warnings(capsys.readouterr().out) == []
    settings = offline / ".claude/settings.json"
    data = json.loads(settings.read_text())
    del data["statusLine"]
    settings.write_text(json.dumps(data))
    before = settings.read_bytes()
    assert run(offline, "--check") == 0
    out = capsys.readouterr().out
    warning, = map_warnings(out)
    assert "missing statusLine" in warning and "new_hub.py" in warning and "FAIL" not in out
    assert hook_warnings(out) == [] and settings.read_bytes() == before
    assert run(offline, "--repo", "team/product") == 0
    assert json.loads(settings.read_text())["statusLine"] == small_map_line(offline)


@pytest.mark.parametrize("content", ["[]", "3", "{", None])
def test_check_names_settings_that_it_cannot_read(offline, capsys, content):
    assert run(offline, "--repo", "team/product") == 0
    settings = offline / ".claude/settings.json"
    settings.unlink() if content is None else settings.write_text(content)
    capsys.readouterr()
    assert run(offline, "--check") == 1  # the item for the permissions fails
    out = capsys.readouterr().out
    assert len(map_warnings(out)) == len(hook_warnings(out)) == 1


def test_the_status_line_runs_in_a_shell_below_the_owners_rows(offline):
    """Claude Code runs the command in a shell and shows its rows only for status 0."""
    assert run(offline, "--repo", "team/product") == 0
    fake_ps(offline)
    own = Path.home() / ".claude/settings.json"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}}))
    command = json.loads((offline / ".claude/settings.json").read_text())["statusLine"]["command"]

    def shown():
        result = subprocess.run(["sh", "-c", command], cwd=offline, input="mine", capture_output=True, text=True)
        assert result.returncode == 0
        return result.stdout.splitlines()

    logs = offline / "product-wt/logs"
    logs.mkdir(parents=True)
    (logs / "kit-map.lock").write_text("A refresh began.")  # so none starts here
    mine, first, steps, _ = shown()
    assert mine == "mine" and first == "Kit map · Waiting 0? · For you 0? · Problems ?" and steps.startswith("Plan ")
    (offline / "hub.toml").unlink()
    mine, problem = shown()
    assert mine == "mine" and problem.startswith("kit_map: ") and "hub.toml is missing" in problem


def fake_ps(hub):
    """List no process. A sandbox can refuse the real ps."""
    ps = hub.parent / "ps"  # on PATH
    ps.write_text("#!/bin/sh\n")
    ps.chmod(0o755)


def test_the_open_items_hook_runs_in_a_shell_and_never_stops_the_message(offline):
    """Claude Code runs the command with sh -c. Status 2 would stop the owner's message."""
    assert run(offline, "--repo", "team/product") == 0
    logs = offline / "product-wt/logs"
    logs.mkdir(parents=True)
    opened(logs, 20, REPORT, days_ago=(NOW - datetime.now(timezone.utc)) / timedelta(days=1))
    fake_ps(offline)
    entry, = json.loads((offline / ".claude/settings.json").read_text())["hooks"]["UserPromptSubmit"]
    hook, = entry["hooks"]

    def submit():
        return subprocess.run(["sh", "-c", hook["command"]], cwd=offline, capture_output=True, text=True)

    shown = submit()
    assert (shown.returncode, shown.stderr) == (0, "")
    assert "\nteam/product\npr20#c1\t**Tabs.**" in shown.stdout
    assert "\nKit map · Waiting 0? · For you 2? · Problems ?\nPlan " in shown.stdout
    assert not (logs / "kit-map.lock").exists()
    assert not any("pull" in cmd or "issue" in cmd for cmd in calls(offline))
    (KIT / "workers/open_items.py").unlink()  # python3 ends with status 2 for a missing script
    gone = submit()
    assert (gone.returncode, gone.stdout) == (0, "")


def test_source_label_created_only_in_kit(offline):
    owner_hub()
    assert run(offline, "--repo", "team/product") == 0
    state_file = offline.parent / "state"
    state_file.write_text(json.dumps(json.loads(state_file.read_text()) | {"kit_labels": LABELS}))
    assert run(offline, "--check") == 1
    assert run(offline, "--check", "--create-labels") == 0
    assert [c for c in calls(offline) if c[:2] == ["label", "create"]] == [
        ["label", "create", f"from:{offline.name}", "--repo", "team/agent-kit"]]


def test_user_hub_works_without_a_kit_owner_hub(offline, ready_worker_home, monkeypatch, capsys):
    """A kit user's machine has no kit-owner hub and, with Claude only, no Codex worker home."""
    import daily
    import new_hub
    shutil.rmtree(ready_worker_home)
    repo_state(offline, exists=False, form=False, protection=None, merge={}, labels=[], kit_labels=[])
    result = project(offline, "--create-repo", "--public")
    assert result.returncode == 0, result.stderr + result.stdout
    assert ["repo", "create", "team/product", "--public"] in calls(offline)
    assert not any("team/agent-kit" in cmd for cmd in calls(offline))
    assert tomllib.loads((KIT.parent / "hubs.toml").read_text())["hubs"] == [str(offline)]
    assert not (KIT.parent / "hub.toml").exists()
    # The coordinator reads the hub's CLAUDE.md in every session, so kit requests skip the kit-change label steps.
    guide = (offline / "CLAUDE.md").read_text()
    assert "plain issue" in guide and "without a `from:<hub>` label" in guide and "Never edit, label or merge" in guide

    capsys.readouterr()
    assert run(offline, "--check") == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert any(line.startswith("SKIP kit issue label") for line in out.splitlines())
    assert any(line.startswith("SKIP worker Codex home") and "--reviewer claude" in line for line in out.splitlines())

    monkeypatch.chdir(offline)
    assert new_hub.owned_repo("team/product") == ("team/product", offline / "product")
    for owner_step in (lambda: run(offline, "--install-daily", "06:30"), lambda: daily.main(["--hub", str(offline)])):
        assert owner_step() == 1
        err = capsys.readouterr().err
        assert "only the kit owner can do this" in err and "Traceback" not in err
    with (offline / "hub.toml").open("a") as config:
        config.write('"team/agent-kit" = "check"\n')
    with pytest.raises(ValueError, match="Only the kit owner changes it"):
        new_hub.owned_repo("team/agent-kit")


@pytest.mark.parametrize(("machine", "engines", "codex_checked"), [
    ("user", "claude", False), ("user", "claude,codex", True), ("owner", "claude", True)])
def test_check_follows_the_engines_saved_by_setup(offline, ready_worker_home, capsys, machine, engines, codex_checked):
    """A user's stale Codex home does not fail a Claude-only check. The owner's machine always needs both homes."""
    if machine == "owner":
        owner_hub()
    (ready_worker_home / "auth.json").unlink()
    (KIT.parent / "setup.json").write_text(json.dumps({"engines": engines}))
    assert run(offline, "--repo", "team/product") == 0
    capsys.readouterr()
    assert run(offline, "--check") == int(codex_checked)
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith("FAIL worker Codex home") for line in out) == codex_checked
    assert any(line.startswith("SKIP worker Codex home") for line in out) != codex_checked


def test_public_needs_create_repo(offline):
    with pytest.raises(SystemExit):
        run(offline, "--repo", "team/product", "--public")
    assert not offline.exists()


def test_registration_refuses_duplicate_repo_before_clone(offline):
    other = offline.with_name("other hub")
    assert run(offline, "--repo", "team/product") == 0
    assert run(other, "--repo", "team/product") == 1
    assert not other.exists()
    assert tomllib.loads((KIT.parent / "hubs.toml").read_text())["hubs"] == [str(offline)]


def test_adopt_removes_each_link_to_a_kit_skill_that_no_longer_exists(offline):
    """A plain rerun keeps such a link. A folder that Git left behind without its SKILL.md is no skill."""
    args = ("--repo", "team/product")
    assert run(offline, *args) == 0
    skills = offline / ".claude/skills"
    (KIT / "skills/left-behind").mkdir()
    retired = [skills / name for name in ("old-skill", "left-behind", "coord-start")]
    for link in retired:
        link.symlink_to(KIT / "skills" / link.name)
    renamed = skills / "kit-map"  # the kit's own name, with the target of an old skill
    renamed.unlink()
    renamed.symlink_to(KIT / "skills/old-map")
    own = [skills / "mine", skills / "guide"]
    own[0].symlink_to(offline / "gone")
    own[1].symlink_to(KIT / "skills/coordinator/references")
    for options in ((), ("--adopt", "--dry-run")):
        assert run(offline, *args, *options) == 0
        assert all(link.is_symlink() for link in (*retired, *own))
    assert run(offline, *args, "--adopt") == 0
    assert not any(link.is_symlink() for link in retired) and all(link.is_symlink() for link in own)
    assert renamed.samefile(KIT / "skills/kit-map")
    assert run(offline, "--check") == 0


@pytest.mark.parametrize(("stderr", "shown"), [
    ("error: one\nfatal: é\n", "error: one fatal: é"), ("error: one\nfatal: é\n".encode(), "error: one fatal: é"),
    (b"fatal: \xff\n", "fatal: \N{REPLACEMENT CHARACTER}")], ids=["text", "bytes", "not-utf-8"])
def test_detail_shows_the_error_of_a_command_that_ran_for_text_or_for_bytes(stderr, shown):
    """#243: a Git command that runs for bytes gives its error as bytes, and a path in it need not be UTF-8."""
    from new_hub import detail
    assert detail(subprocess.CalledProcessError(128, ["git", "diff"], stderr=stderr)) == shown
