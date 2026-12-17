"""Check the plugin marketplace files, and run /agent-kit:setup in a scratch home with offline CLIs."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

KIT = Path(__file__).resolve().parents[1]
PLUGIN = KIT / "plugin"
sys.path.insert(0, str(KIT / "workers"))
from test_new_hub import FAKE_GH, FAKE_SSH  # noqa: E402

# The worker homes' view through `claude` and `codex`. A login is a file the person's login command would leave.
FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with (Path(os.environ["FAKE_GH"]) / "cli-calls").open("a") as log:
    print(json.dumps(["claude", *args]), file=log)
if args == ["--version"]:
    sys.exit(print(os.environ["FAKE_CLAUDE_VERSION"] + " (Claude Code)"))
if not os.environ.get("CLAUDE_CONFIG_DIR"):  # the person's own Claude Code
    assert args == ["plugin", "list", "--json"], args
    sys.exit(print("[]"))
home = Path(os.environ["CLAUDE_CONFIG_DIR"])
path = home / "fake-plugins.json"
state = json.loads(path.read_text()) if path.exists() else {"markets": {}, "plugins": {}}
version = os.environ["FAKE_PSTACK"]
if args == ["auth", "status", "--json"]:
    login = (home / "fake-login").exists()
    print(json.dumps({"loggedIn": login, "authMethod": "claude.ai" if login else "none", "apiProvider": "firstParty"}))
elif args == ["plugin", "list", "--json"]:
    print(json.dumps([{"id": name, "version": v, "enabled": True} for name, v in state["plugins"].items()]))
elif args == ["plugin", "marketplace", "list", "--json"]:
    print(json.dumps(list(state["markets"].values())))
elif args[:3] == ["plugin", "marketplace", "add"]:
    url, ref = args[3].split("#")
    location = home / "plugins/marketplaces/cursor-plugins"
    manifest = location / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"version": version}))
    state["markets"]["cursor-plugins"] = {"name": "cursor-plugins", "url": url, "ref": ref,
                                          "installLocation": str(location)}
elif args[:3] == ["plugin", "marketplace", "remove"]:
    del state["markets"][args[3]]
elif args[:2] == ["plugin", "install"]:
    state["plugins"][args[2]] = version
else:
    sys.exit("unexpected claude call: " + repr(args))
if args[:2] == ["plugin", "install"] or args[1:3] in (["marketplace", "add"], ["marketplace", "remove"]):
    path.write_text(json.dumps(state))
'''

FAKE_CODEX = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with (Path(os.environ["FAKE_GH"]) / "cli-calls").open("a") as log:
    print(json.dumps(["codex", *args]), file=log)
if args == ["--version"]:
    sys.exit(print("codex-cli " + os.environ["FAKE_CODEX_VERSION"]))
home = Path(os.environ["CODEX_HOME"])
path = home / "fake-plugins.json"
state = json.loads(path.read_text()) if path.exists() else {}
version = os.environ["FAKE_PSTACK"]
assert args[0] == "plugin" and args[-1] == "--json", args
if args[1:3] == ["marketplace", "add"]:
    root = home / ".tmp/marketplaces/cursor-plugins"
    manifest = root / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"version": version}))
    print(json.dumps({"installedRoot": str(root)}))
elif args[1] == "add":
    state[args[2]] = version
    path.write_text(json.dumps(state))
    print(json.dumps({"version": version}))
elif args[1] == "list":
    print(json.dumps({"installed": [{"pluginId": name, "enabled": True, "version": v} for name, v in state.items()]}))
else:
    sys.exit("unexpected codex call: " + repr(args))
'''

MUTATING = (["repo", "create"], ["repo", "edit"], ["label", "create"], ["plugin", "install"], ["plugin", "add"],
            ["plugin", "marketplace", "add"], ["plugin", "marketplace", "remove"])


def test_marketplace_lists_a_plugin_that_holds_only_setup():
    market = json.loads((KIT / ".claude-plugin/marketplace.json").read_text())
    assert market["name"] == "agent-kit" and market["owner"]["name"]
    plugin, = market["plugins"]
    # The plugin is a subfolder, so the hub skills in skills/ stay out of every session.
    assert (plugin["name"], plugin["source"]) == ("agent-kit", "./plugin")
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
    assert manifest["name"] == "agent-kit"
    # Without a version in either file, Claude Code updates the plugin with each commit.
    assert "version" not in plugin and "version" not in manifest
    files = {p.relative_to(PLUGIN).as_posix() for p in PLUGIN.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    assert files == {".claude-plugin/plugin.json", "commands/setup.md", "setup.py"}


def test_setup_command_handles_every_next_step():
    text = (PLUGIN / "commands/setup.md").read_text()
    front = yaml.safe_load(re.match(r"\A---\n(.*?)\n---\n", text, re.S)[1])
    assert front["description"].strip() and front["disable-model-invocation"] is True
    assert '"${CLAUDE_PLUGIN_ROOT}/setup.py"' in text and "AskUserQuestion" in text
    script = (PLUGIN / "setup.py").read_text()
    for line in ("Next: answer", "Next: you run:", "Next: fix", "Setup is complete"):
        assert line in script and line.removesuffix(":") in text
    for flag in ("--hubs", "--engines", "--repo", "--visibility"):
        assert flag in script and f"`{flag}`" in text


def make_scratch(tmp_path):
    """A scratch home, offline gh, claude and codex, and a kit remote built from this checkout."""
    home, bin_, remote = tmp_path / "home", tmp_path / "bin", tmp_path / "kit remote"
    home.mkdir()
    bin_.mkdir()
    for name in ("workers", "skills", "templates", "hooks", "plugin"):
        shutil.copytree(KIT / name, remote / name, ignore=shutil.ignore_patterns("__pycache__", "test_*.py"))
    shutil.copyfile(KIT / "stack.toml", remote / "stack.toml")
    git = ["git", "-C", str(remote), "-c", "user.name=kit", "-c", "user.email=kit@localhost"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "kit"], check=True)

    rows = tomllib.loads((KIT / "stack.toml").read_text())["row"]
    pins = {row["tool"]: row["version"] for row in rows}
    fakes = {"gh": FAKE_GH, "ssh": FAKE_SSH, "claude": FAKE_CLAUDE, "codex": FAKE_CODEX,
             "uv": f"#!/bin/sh\necho 'uv {pins['uv']}'\n", "python3": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'}
    for name, script in fakes.items():
        (bin_ / name).write_text(script)
        (bin_ / name).chmod(0o755)
    state = {"exists": False, "login": False, "protection": None, "merge": {}, "form": False,
             "labels": [], "kit_labels": [], "user": "team", "version": pins["gh"]}
    (tmp_path / "state").write_text(json.dumps(state))
    env = {"HOME": str(home), "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
           "FAKE_GH": str(tmp_path), "FAKE_PSTACK": pins["pstack"], "FAKE_CLAUDE_VERSION": pins["claude-code"],
           "FAKE_CODEX_VERSION": pins["codex"], "GIT_SSH": str(bin_ / "ssh"), "GIT_SSH_VARIANT": "ssh",
           "GIT_ALLOW_PROTOCOL": "file:ssh", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    def setup(*args):
        done = subprocess.run([sys.executable, str(PLUGIN / "setup.py"), "--kit-url", str(remote), *args],
                              env=env, capture_output=True, text=True)
        assert "Traceback" not in done.stderr, done.stderr
        return done

    return home, setup


def panel(done):
    """Each checklist line's label, in order, with done or missing."""
    return {label: state for state, label in re.findall(r"^  (done|missing) +([^:\n]+)", done.stdout, re.M)}


def next_step(done):
    return done.stdout.split("Next: ", 1)[1].strip() if "Next: " in done.stdout else None


def gh_login(tmp_path):
    """What the person's `gh auth login` leaves behind for the offline gh."""
    state = tmp_path / "state"
    state.write_text(json.dumps(json.loads(state.read_text()) | {"login": True}))


def snapshot(*roots):
    """Every file's change time and size, outside Git folders, where a pull rewrites FETCH_HEAD."""
    return {path: (path.lstat().st_mtime_ns, path.lstat().st_size) for root in roots
            for path in root.rglob("*") if ".git" not in path.relative_to(root).parts}


def calls(tmp_path):
    lines = []
    for name in ("calls", "cli-calls"):
        if (tmp_path / name).exists():
            lines += [json.loads(line) for line in (tmp_path / name).read_text().splitlines()]
    return lines


def changes(commands):
    return [cmd for cmd in commands if any(cmd[i:i + len(m)] == m for m in MUTATING for i in (0, 1)) or "PUT" in cmd]


@pytest.mark.parametrize("engines", ["claude", "claude,codex"])
def test_fresh_setup_then_a_second_run_changes_nothing(tmp_path, engines):
    home, setup = make_scratch(tmp_path)
    claude_home, codex_home, hubs = home / ".claude-workers", home / ".codex-workers", tmp_path / "dev"
    kit = home / ".agent-kit/agent-kit"

    first = setup()
    assert first.returncode == 1 and (kit / ".git").is_dir()
    assert next_step(first) == "answer --hubs DIR (default ~/dev) and --engines claude|claude,codex (default claude)"
    assert panel(first)[f"kit checkout {kit}"] == "done" and not claude_home.exists()

    waiting = setup("--hubs", str(hubs), "--engines", engines)
    assert next_step(waiting) == "you run: gh auth login" and not claude_home.exists()
    gh_login(tmp_path)

    claude_login = setup()
    assert next_step(claude_login) == f"you run: CLAUDE_CONFIG_DIR={claude_home} claude auth login"
    assert panel(claude_login)[f"Claude worker home {claude_home}"] == "done"
    (claude_home / "fake-login").touch()

    if engines == "claude,codex":
        codex_login = setup()
        assert next_step(codex_login) == f"you run: CODEX_HOME={codex_home} codex login"
        (codex_home / "auth.json").touch()

    project = setup()
    assert next_step(project) == ("answer --repo OWNER/NAME (default team/my-project) "
                                  "and --visibility public|private (default public)")
    assert (home / ".claude/skills/new-project").resolve() == kit / "skills/new-project"

    done = setup("--repo", "team/product", "--visibility", "public")
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(panel(done).values()) == {"done"}
    assert ["repo", "create", "team/product", "--public"] in calls(tmp_path)
    assert done.stdout.splitlines()[-1] == f"Setup is complete. Start `claude` in {hubs / 'product'}."
    codex = "codex" in engines
    expected = ["kit checkout", "claude-code ", *(["codex "] if codex else []), "gh ", "uv ", "python3 3.11 or later",
                "git 2.38 or later", "gh login", "Claude worker home", "Claude worker login",
                *(["Codex worker home", "Codex worker login"] if codex else []),
                "/new-project user skill", f"first project hub {hubs / 'product'} (team/product, public)"]
    labels = list(panel(done))
    assert len(labels) == len(expected) and all(map(str.startswith, labels, expected)), labels

    before, head = snapshot(home, hubs), subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"])
    count = len(calls(tmp_path))
    again = setup()
    assert again.returncode == 0 and set(panel(again).values()) == {"done"}
    assert panel(again) == panel(done)
    assert snapshot(home, hubs) == before
    assert subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"]) == head
    assert changes(calls(tmp_path)[count:]) == []


def test_rerun_repairs_a_worker_home_that_is_no_longer_ready(tmp_path):
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility", "private")
    claude_home = home / ".claude-workers"
    (claude_home / "fake-login").touch()
    assert setup().returncode == 0
    assert ["repo", "create", "team/product", "--private"] in calls(tmp_path)

    settings = claude_home / "settings.json"
    expected = settings.read_bytes()
    settings.write_text("{}")
    count = len(calls(tmp_path))
    repaired = setup()
    assert repaired.returncode == 0, repaired.stdout
    assert set(panel(repaired).values()) == {"done"} and settings.read_bytes() == expected
    assert ["claude", "plugin", "install", "pstack@cursor-plugins", "--json"] in calls(tmp_path)[count:]


def test_kit_checkout_copy_runs_the_steps(tmp_path):
    home, setup = make_scratch(tmp_path)
    setup()
    (home / ".agent-kit/agent-kit/plugin/setup.py").write_text("print('kit copy')\nraise SystemExit(7)\n")
    handed = setup()
    assert (handed.returncode, handed.stdout) == (7, "kit copy\n")
