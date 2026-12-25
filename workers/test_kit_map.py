"""The map runs as the owner runs it, from a copy of the kit's scripts beside fixture settings, homes and hubs."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
PHASES = ["Plan", "Build", "Check", "Review", "Fix", "Merge", "Report"]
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


def run_map(kit):
    return subprocess.run([sys.executable, str(kit / "workers/kit_map.py")], cwd=kit.parent, capture_output=True,
                          text=True)


def tables(text):
    """Each table under its heading, as rows of cells with the header first."""
    found = {}
    for section in text.split("### ")[1:]:
        title, _, body = section.partition("\n")
        rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
                for line in body.splitlines() if line.startswith("|")]
        assert set(rows[1]) == {"---"} and {len(row) for row in rows} == {len(rows[0])}
        found[title] = [rows[0], *rows[2:]]
    return found


def read_map(kit):
    result = run_map(kit)
    assert (result.returncode, result.stderr) == (0, "")
    return tables(result.stdout)


def models(kit):
    return {row[0]: row[3] for row in read_map(kit)["Phases"][1:]}


def edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_map_shows_the_phases_projects_and_worker_limit(kit):
    result = run_map(kit)
    assert (result.returncode, result.stderr) == (0, "")
    found = tables(result.stdout)
    assert list(found) == ["Phases", "Projects"]
    head, *phases = found["Phases"]
    assert head == ["Phase", "What happens", "Who does it", "Model", "Kit file"]
    assert [row[0] for row in phases] == PHASES and all(cell for row in phases for cell in row)
    assert {row[0]: row[3] for row in phases} == {
        "Plan": "claude-code session model",
        "Build": "opus-test, medium effort; option: latest (gpt-test), high effort",
        "Check": "no model",
        "Review": "gpt-test, low effort",
        "Fix": "opus-test, medium effort",
        "Merge": "no model",
        "Report": "no model",
    }
    who = {row[0]: row[2] for row in phases}
    assert who["Build"] == "claude-code worker; option: codex" and who["Review"] == "codex reviewer"
    owner, product = kit.parent, kit.parent.parent / "product hub"
    assert found["Projects"] == [
        ["Hub", "Repo", "Required check", "Kit owner"],
        [str(owner), "team/agent-kit", "check", "yes"],
        [str(product), "octo/site", "ci", "no"],
        [str(product), "octo/api", r"unit \| lint", "no"],
    ]
    [limit] = [line for line in result.stdout.splitlines() if "claude_max_workers" in line]
    assert "7" in limit


def test_every_kit_file_in_the_map_exists(kit):
    files = [name for row in read_map(kit)["Phases"][1:] for name in re.findall(r"`([^`]+)`", row[4])]
    assert len(files) >= len(PHASES)
    assert [name for name in files if not (KIT / name).exists()] == []


def test_models_follow_the_stack(kit):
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


def test_claude_reviewer_shows_its_home_model(kit):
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
def test_codex_home_without_a_usable_model(kit, config, option, review):
    path = kit.parent.parent / "codex home/config.toml"
    path.unlink()
    if config is not None:
        path.write_text(config)
    result = run_map(kit)
    assert (result.returncode, result.stderr) == (0, "") and TOKEN not in result.stdout
    found = {row[0]: row[3] for row in tables(result.stdout)["Phases"][1:]}
    assert found["Build"] == f"opus-test, medium effort; option: {option}, high effort"
    assert found["Review"] == review


@pytest.mark.parametrize(("fault", "reason"), [
    ("no folder", "hub folder is missing"), ("no hub.toml", "hub.toml is missing"),
    ("repos = [", "Invalid value"), ("kit_owner = true", "hub.toml needs a [repos] table"),
])
def test_an_unreadable_hub_keeps_the_other_rows(kit, fault, reason):
    owner, product = kit.parent, kit.parent.parent / "product hub"
    broken = kit.parent.parent / "broken hub"
    (owner / "hubs.toml").write_text(f"hubs = {json.dumps([str(owner), str(broken), str(product)])}")
    if fault != "no folder":
        broken.mkdir()
        if fault != "no hub.toml":
            (broken / "hub.toml").write_text(fault)
    found = read_map(kit)
    assert [row[0] for row in found["Phases"][1:]] == PHASES
    rows = found["Projects"][1:]
    assert [row[:2] for row in rows if row[0] != str(broken)] == [
        [str(owner), "team/agent-kit"], [str(product), "octo/site"], [str(product), "octo/api"]]
    [row] = [row for row in rows if row[0] == str(broken)]
    assert row[1].startswith("unreadable: ") and reason in row[1] and "Errno" not in row[1]


@pytest.mark.parametrize("registry", [None, "hubs = 3"])
def test_an_unreadable_registry_keeps_the_phases(kit, registry):
    path = kit.parent / "hubs.toml"
    path.unlink()
    if registry:
        path.write_text(registry)
    found = read_map(kit)
    assert [row[0] for row in found["Phases"][1:]] == PHASES
    [row] = found["Projects"][1:]
    assert row[0] == str(path) and row[1].startswith("unreadable: ")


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
def test_an_invalid_stack_exits_1_with_one_line(kit, old, new, reason):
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
AUDIT = """import runpy, sys
root, scripts, checks = sys.argv[1:]
def hook(event, args):
    if event == "open" and str(args[0]).startswith(root) and not str(args[0]).startswith((scripts, checks)):
        print("open", args[0], file=sys.stderr)
    elif event.startswith(("subprocess.", "socket.", "os.exec", "os.fork", "os.posix_spawn", "os.system")):
        print(event, args, file=sys.stderr)
sys.path.insert(0, scripts)
sys.argv = [scripts + "/kit_map.py"]
sys.addaudithook(hook)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_map_reads_only_the_settings_files_and_prints_no_other_key(kit, reviewer):
    root = kit.parent.parent
    edit(kit / "workers/autopilot.py", 'DEFAULT_REVIEWER = "codex"', f'DEFAULT_REVIEWER = "{reviewer}"')
    result = subprocess.run([sys.executable, "-c", AUDIT, str(root), str(kit / "workers"), str(kit / "checks")],
                            cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    expected = {kit / "stack.toml", kit.parent / "hubs.toml", kit.parent / "hub.toml", root / "product hub/hub.toml",
                root / "codex home/config.toml"}
    if reviewer == "claude":
        expected.add(root / "claude home/settings.json")
    assert set(result.stderr.splitlines()) == {f"open {path}" for path in expected}
    assert "gpt-test" in result.stdout and TOKEN not in result.stdout


def test_readme_diagram_has_the_phases_and_the_fix_loop():
    section = (KIT / "README.md").read_text(encoding="utf-8").split("\n## How the kit works\n", 1)[1].split("\n## ")[0]
    diagram = section.split("```mermaid\n", 1)[1].split("```", 1)[0]
    assert diagram.startswith("flowchart") and re.findall(r"\w+\[(\w+)", diagram) == PHASES
    assert re.search(r"Review -->.* Fix\b", diagram) and "python3 workers/kit_map.py" in section
