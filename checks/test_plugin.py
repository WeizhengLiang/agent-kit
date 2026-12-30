"""Check the plugin marketplace files, and run /agent-kit:setup in a scratch home with offline CLIs."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from functools import partial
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
with (Path(os.environ["FAKE_GH"]) / "calls").open("a") as log:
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
with (Path(os.environ["FAKE_GH"]) / "calls").open("a") as log:
    print(json.dumps(["codex", *args]), file=log)
if args == ["--version"]:
    sys.exit(print("codex-cli " + os.environ["FAKE_CODEX_VERSION"]))
home = Path(os.environ["CODEX_HOME"])
if args == ["debug", "models"]:  # the cache refresh, which fetches the model list with the worker login
    assert (home / "auth.json").is_file(), "refresh before the login"
    model = {"slug": "fake-model", "visibility": "list", "priority": 1}
    (home / "models_cache.json").write_text(json.dumps({"client_version": os.environ["FAKE_CODEX_VERSION"],
                                                        "models": [model]}))
    sys.exit()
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
            ["plugin", "marketplace", "add"], ["plugin", "marketplace", "remove"], ["debug", "models"])
ROWS = {row["tool"]: row for row in tomllib.loads((KIT / "stack.toml").read_text())["row"]}
PINS = {tool: row["version"] for tool, row in ROWS.items()}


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
    # uv run can put its own Python first on PATH, so setup checks python3 on the shell's PATH.
    assert 'AGENT_KIT_SHELL_PATH="$PATH" uv run ' in text
    script = (PLUGIN / "setup.py").read_text()
    for line in ("Next: answer", "Next: you run:", "Next: fix", "Setup is complete"):
        assert line in script and line.removesuffix(":") in text
    for flag in ("--hubs", "--engines", "--repo", "--visibility"):
        assert flag in script and f"`{flag}`" in text


def make_scratch(tmp_path, missing=(), **overrides):
    """A scratch home, offline gh, claude and codex, and a kit remote built from this checkout.

    Each tool in `missing` is absent. Then PATH holds only the fakes and Git, so no real tool stands in for it.
    """
    home, bin_, remote = tmp_path / "home", tmp_path / "bin", tmp_path / "kit remote"
    home.mkdir()
    bin_.mkdir()
    for name in ("workers", "checks", "skills", "templates", "hooks", "plugin"):
        shutil.copytree(KIT / name, remote / name, ignore=shutil.ignore_patterns("__pycache__", "test_*.py"))
    shutil.copyfile(KIT / "stack.toml", remote / "stack.toml")
    git = ["git", "-C", str(remote), "-c", "user.name=kit", "-c", "user.email=kit@localhost"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "kit"], check=True)

    fakes = {"gh": FAKE_GH, "ssh": FAKE_SSH, "claude": FAKE_CLAUDE, "codex": FAKE_CODEX,
             "ps": "#!/bin/sh\n",  # no kit work runs
             "uv": f"#!/bin/sh\necho 'uv {PINS['uv']}'\n", "python3": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'}
    for name, script in fakes.items():
        if name not in missing:
            (bin_ / name).write_text(script)
            (bin_ / name).chmod(0o755)
    path = f"{bin_}{os.pathsep}{os.environ['PATH']}"
    if missing:
        system = tmp_path / "system"
        system.mkdir()
        (system / "git").symlink_to(shutil.which("git"))
        path = f"{bin_}{os.pathsep}{system}"
    state = {"exists": False, "login": False, "protection": None, "merge": {}, "form": False,
             "labels": [], "kit_labels": [], "user": "team", "version": PINS["gh"]}
    (tmp_path / "state").write_text(json.dumps(state))
    env = {"HOME": str(home), "PATH": path, "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
           "FAKE_GH": str(tmp_path), "FAKE_PSTACK": PINS["pstack"], "FAKE_CLAUDE_VERSION": PINS["claude-code"],
           "FAKE_CODEX_VERSION": PINS["codex"], "GIT_SSH": str(bin_ / "ssh"), "GIT_SSH_VARIANT": "ssh",
           "GIT_ALLOW_PROTOCOL": "file:ssh", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"} | overrides

    def setup(*args):
        done = subprocess.run([sys.executable, str(PLUGIN / "setup.py"), "--kit-url", str(remote), *args],
                              env=env, capture_output=True, text=True)
        assert "Traceback" not in done.stderr, done.stderr
        return done

    setup.env = env
    return home, setup


def panel(done):
    """Each checklist line's label, in order, with done or missing."""
    return {label: state for state, label in re.findall(r"^  (done|missing) +([^:\n]+)", done.stdout, re.M)}


def next_step(done):
    return done.stdout.split("Next: ", 1)[1].strip() if "Next: " in done.stdout else None


def gh_state(tmp_path, **updates):
    state = tmp_path / "state"
    state.write_text(json.dumps(json.loads(state.read_text()) | updates))


def gh_login(tmp_path):
    """What the person's `gh auth login` leaves behind for the offline gh."""
    gh_state(tmp_path, login=True)


def snapshot(*roots):
    """Every file's change time and size, outside Git folders, where a pull rewrites FETCH_HEAD."""
    return {path: (path.lstat().st_mtime_ns, path.lstat().st_size) for root in roots
            for path in root.rglob("*") if ".git" not in path.relative_to(root).parts}


def calls(tmp_path):
    """Every call of the fake gh, claude and codex, in order."""
    log = tmp_path / "calls"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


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
    assert next_step(waiting) == "you run: gh auth login --scopes workflow" and not claude_home.exists()
    gh_login(tmp_path)

    claude_login = setup()
    assert next_step(claude_login) == f"you run: CLAUDE_CONFIG_DIR={claude_home} claude auth login"
    assert panel(claude_login)[f"Claude worker home {claude_home}"] == "done"
    (claude_home / "fake-login").touch()

    if engines == "claude,codex":
        # A new Codex home takes the login first, then the model cache refresh, then the home's setup.
        codex_login = setup()
        assert next_step(codex_login) == f"you run: CODEX_HOME={codex_home} codex login"
        assert codex_home.is_dir() and not (codex_home / "config.toml").exists()  # Codex logs in only to a home
        assert not any(cmd[1:] == ["debug", "models"] for cmd in calls(tmp_path))
        (codex_home / "auth.json").touch()

    project = setup()
    assert next_step(project) == ("answer --repo OWNER/NAME (default team/my-project) "
                                  "and --visibility public|private (default public)")
    assert (home / ".claude/skills/new-project").resolve() == kit / "skills/new-project"
    if engines == "claude,codex":
        assert panel(project)[f"Codex worker home {codex_home}"] == "done"
        assert ["codex", "debug", "models"] in calls(tmp_path)

    done = setup("--repo", "team/product", "--visibility", "public")
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(panel(done).values()) == {"done"}
    assert ["repo", "create", "team/product", "--public"] in calls(tmp_path)
    assert done.stdout.splitlines()[-1] == f"Setup is complete. Start `claude` in {hubs / 'product'}."
    codex = "codex" in engines
    expected = ["kit checkout", "claude-code ", *(["codex "] if codex else []), "gh ", "uv ", "python3 3.11 or later",
                "git 2.38 or later", "gh login", "gh workflow scope", "Claude worker home", "Claude worker login",
                *(["Codex worker login", "Codex worker home"] if codex else []),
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


def finished(tmp_path, engines="claude", visibility="private"):
    """A finished setup for team/product, with each login done as the person would."""
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", engines, "--repo", "team/product", "--visibility", visibility)
    (home / ".claude-workers/fake-login").touch()
    if "codex" in engines:
        setup()
        (home / ".codex-workers/auth.json").touch()
    done = setup()
    assert done.returncode == 0, done.stdout + done.stderr
    return home, setup


def test_rerun_repairs_a_worker_home_that_is_no_longer_ready(tmp_path):
    home, setup = finished(tmp_path)
    claude_home = home / ".claude-workers"
    assert ["repo", "create", "team/product", "--private"] in calls(tmp_path)

    settings = claude_home / "settings.json"
    expected = settings.read_bytes()
    settings.write_text("{}")
    count = len(calls(tmp_path))
    repaired = setup()
    assert repaired.returncode == 0, repaired.stdout
    assert set(panel(repaired).values()) == {"done"} and settings.read_bytes() == expected
    assert ["claude", "plugin", "install", "pstack@cursor-plugins", "--json"] in calls(tmp_path)[count:]


@pytest.mark.parametrize("fault", ["deleted", "changed"])
def test_rerun_repairs_the_codex_guard_rules(tmp_path, fault):
    home, setup = finished(tmp_path, engines="claude,codex")
    guard = home / ".codex-workers/rules/codex-guard.rules"
    expected = (KIT / "hooks/codex-guard.rules").read_bytes()
    assert guard.read_bytes() == expected
    if fault == "deleted":
        guard.unlink()
    else:
        guard.write_text("# an older guard\n")
    repaired = setup()
    assert repaired.returncode == 0, repaired.stdout
    assert set(panel(repaired).values()) == {"done"} and guard.read_bytes() == expected


def test_kit_checkout_copy_runs_the_steps(tmp_path):
    home, setup = make_scratch(tmp_path)
    setup()
    (home / ".agent-kit/agent-kit/plugin/setup.py").write_text("print('kit copy')\nraise SystemExit(7)\n")
    handed = setup()
    assert (handed.returncode, handed.stdout) == (7, "kit copy\n")


@pytest.mark.parametrize("fault", ["origin", "branch"])
def test_a_rejected_kit_checkout_runs_none_of_its_code(tmp_path, fault):
    home, setup = make_scratch(tmp_path)
    setup()
    kit = home / ".agent-kit/agent-kit"
    if fault == "origin":
        subprocess.run(["git", "-C", str(kit), "remote", "set-url", "origin", "https://example.org/other.git"], check=True)
    else:
        subprocess.run(["git", "-C", str(kit), "switch", "-q", "-c", "other"], check=True)
    (kit / "plugin/setup.py").write_text("print('kit copy')\nraise SystemExit(7)\n")
    rejected = setup()
    assert rejected.returncode == 1 and "kit copy" not in rejected.stdout
    assert panel(rejected) == {f"kit checkout {kit}": "missing"}
    assert next_step(rejected).startswith(f"fix kit checkout {kit}:")


def version_after(pin, step):
    *head, last = pin.split(".")
    return ".".join([*head, str(int(last) + step)])


@pytest.mark.parametrize(("step", "state"), [(0, "done"), (10, "done"), (-1, "missing")])
def test_claude_code_at_or_above_its_pin_is_done(tmp_path, step, state):
    """Claude Code updates itself, so a newer version is done. The other tools keep exact pins."""
    pin, installed = PINS["claude-code"], version_after(PINS["claude-code"], step)
    home, setup = make_scratch(tmp_path, FAKE_CLAUDE_VERSION=installed)
    gh_state(tmp_path, version=version_after(PINS["gh"], 1))
    lines = panel(setup("--hubs", str(tmp_path / "dev"), "--engines", "claude"))
    assert lines[f"claude-code {pin} or later ({installed} installed)"] == state
    assert lines[f"gh {PINS['gh']}"] == "missing"


@pytest.mark.parametrize(("tool", "fault", "problem"), [
    ("gh", "missing", "not installed. Install: "), ("codex", "missing", "not installed. Install: "),
    ("codex", "broken", "cannot run codex: env: node: No such file or directory. Install: ")])
def test_a_missing_or_broken_tool_stops_the_steps_that_need_it(tmp_path, tool, fault, problem):
    home, setup = make_scratch(tmp_path, missing=(tool,))
    if fault == "broken":  # on PATH but unable to run, as an npm codex without node
        script = tmp_path / "bin" / tool
        script.write_text("#!/bin/sh\necho 'env: node: No such file or directory' >&2\nexit 127\n")
        script.chmod(0o755)
    gh_login(tmp_path)
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude,codex")
    assert blocked.returncode == 1
    assert next_step(blocked).startswith(f"fix {tool} {PINS[tool]}:\n  {problem}")
    assert "you run:" not in blocked.stdout
    assert not (home / ".claude-workers").exists() and not (home / ".codex-workers").exists()


def test_an_existing_hub_for_another_repo_is_a_folder_collision(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    before, count = snapshot(hub), len(calls(tmp_path))
    collision = setup("--repo", "other/product")
    assert collision.returncode == 1 and "Setup is complete" not in collision.stdout
    assert panel(collision)[f"first project hub {hub} (other/product, private)"] == "missing"
    assert next_step(collision).startswith(f"fix first project hub {hub} (other/product, private):\n"
                                           f"  {hub} is the hub for team/product, not other/product.")
    assert snapshot(hub) == before and changes(calls(tmp_path)[count:]) == []


def test_a_folder_with_other_files_at_the_hub_path_is_a_folder_collision(tmp_path):
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    hub = tmp_path / "dev/product"
    hub.mkdir(parents=True)
    (hub / "notes.txt").write_text("mine")
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility", "private")
    (home / ".claude-workers/fake-login").touch()
    count = len(calls(tmp_path))
    collision = setup()
    assert collision.returncode == 1
    assert next_step(collision).startswith(f"fix first project hub {hub} (team/product, private):\n"
                                           f"  {hub} holds other files.")
    assert [p.name for p in hub.iterdir()] == ["notes.txt"] and changes(calls(tmp_path)[count:]) == []


@pytest.mark.parametrize(("actual", "advice"), [
    ("public", "Answer --visibility public, or change the repo on GitHub."),
    ("internal", "Answer another --repo, or change the repo on GitHub.")])  # --visibility has no internal
def test_a_repo_at_another_visibility_is_reported_and_left_unchanged(tmp_path, actual, advice):
    home, setup = finished(tmp_path, visibility="private")
    gh_state(tmp_path, visibility=actual)
    count = len(calls(tmp_path))
    mismatch = setup()
    hub = tmp_path / "dev/product"
    assert mismatch.returncode == 1
    assert panel(mismatch)[f"first project hub {hub} (team/product, private)"] == "missing"
    assert f"team/product is {actual}, not private." in next_step(mismatch) and advice in next_step(mismatch)
    assert changes(calls(tmp_path)[count:]) == []


def test_python_is_checked_on_the_shell_path_from_before_uv_run(tmp_path):
    """`uv run --python '>=3.11'` can put its own Python first on PATH. The hub commands run the shell's python3."""
    shell = tmp_path / "shell"
    shell.mkdir()
    (shell / "git").symlink_to(shutil.which("git"))
    (shell / "python3").write_text("#!/bin/sh\necho 'Python 3.9.6'\n")
    (shell / "python3").chmod(0o755)
    home, setup = make_scratch(tmp_path, AGENT_KIT_SHELL_PATH=str(shell))
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility", "public")
    (home / ".claude-workers/fake-login").touch()
    blocked = setup()
    line = "python3 3.11 or later (3.9.6 installed)"
    assert blocked.returncode == 1 and "Setup is complete" not in blocked.stdout
    assert [label for label, state in panel(blocked).items() if state == "missing"] == [line]
    assert next_step(blocked) == f"fix {line}:\n  found Python 3.9.6. Install: uv python install --default"


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_steps_for_an_existing_public_repo_keep_its_ci_on_github_hosted_runners(tmp_path, visibility):
    """A self-hosted runner must never run a public repo's PR code, so the copied workflow names ubuntu-latest."""
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    gh_state(tmp_path, exists=True, visibility=visibility)  # without the task form, the workflow or protection
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility", visibility)
    (home / ".claude-workers/fake-login").touch()
    steps = setup()
    assert steps.returncode == 1
    assert next_step(steps).startswith(f"fix first project hub {tmp_path / 'dev/product'} (team/product, {visibility}):")
    copy, = [line.strip() for line in next_step(steps).splitlines() if line.strip().startswith("2. ")]
    assert "templates/github" in copy and ("ubuntu-latest" in copy) == (visibility == "public")


def test_an_https_login_without_the_workflow_scope_is_refreshed_before_setup_creates_the_repo(tmp_path):
    """The new repo's first push adds .github/workflows/ci.yml, which GitHub refuses over HTTPS from a token
    without the workflow scope."""
    home, setup = make_scratch(tmp_path)
    gh_state(tmp_path, login=True, protocol="https", scopes="gist, read:org, repo")
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product",
                    "--visibility", "public")
    assert panel(blocked)["gh login"] == "done" and panel(blocked)["gh workflow scope"] == "missing"
    assert next_step(blocked) == "you run: gh auth refresh --hostname github.com --scopes workflow"
    assert not any(cmd[:2] == ["repo", "create"] for cmd in calls(tmp_path))

    gh_state(tmp_path, scopes="gist, read:org, repo, workflow")  # what the person's refresh leaves behind
    setup()
    (home / ".claude-workers/fake-login").touch()
    done = setup()
    assert done.returncode == 0, done.stdout + done.stderr
    assert ["repo", "create", "team/product", "--public"] in calls(tmp_path)


def gh_scope_probe_answers(tmp_path, code, out="", err=""):
    """Make `gh auth status --json`, the scope probe, answer with this exit code and output. Every other gh call
    goes to the offline gh, and `restore()` puts the offline gh back on PATH."""
    gh, offline = tmp_path / "bin/gh", tmp_path / "offline-gh"
    gh.rename(offline)
    gh.write_text(f'''#!/usr/bin/env python3
import os, sys
if sys.argv[1:3] == ["auth", "status"] and "--json" in sys.argv:
    sys.stdout.write({out!r})
    sys.stderr.write({err!r})
    sys.exit({code})
os.execv({str(offline)!r}, sys.argv)
''')
    gh.chmod(0o755)
    return partial(offline.replace, gh)


# What gh 2.104.0 prints for a flag it does not know, shortened: the error, then the command's help.
UNKNOWN_FLAG = "unknown flag: {flag}\n\nDisplay active account and authentication state on each known GitHub host.\n" \
               "\nUSAGE\n  gh auth status [flags]\n"


@pytest.mark.parametrize("flag", ["--json", "--active"])
def test_a_gh_too_old_for_the_scope_probe_is_updated_before_any_refresh(tmp_path, flag):
    """No `gh auth refresh` adds a flag to an older gh, so setup asks for the pinned gh first. Then the pinned gh
    shows the workflow scope missing, and setup asks for the refresh."""
    home, setup = make_scratch(tmp_path)
    gh_state(tmp_path, login=True, version="2.40.0", protocol="https", scopes="gist, read:org, repo")
    restore = gh_scope_probe_answers(tmp_path, 1, err=UNKNOWN_FLAG.format(flag=flag))
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product",
                    "--visibility", "public")
    lines = panel(blocked)
    assert blocked.returncode == 1 and lines["gh login"] == "done"
    assert lines[f"gh {PINS['gh']}"] == lines["gh workflow scope"] == "missing"
    assert next_step(blocked) == (f"fix gh workflow scope:\n  this gh cannot check the token's scopes (unknown flag: "
                                  f"{flag}). Install: install gh {PINS['gh']} from {ROWS['gh']['source']}")
    assert "gh auth refresh" not in blocked.stdout
    assert not (home / ".claude-workers").exists() and not any(cmd[:2] == ["repo", "create"] for cmd in calls(tmp_path))

    restore()
    gh_state(tmp_path, version=PINS["gh"])  # what the person's install of the pinned gh leaves behind
    refresh = setup()
    assert panel(refresh)[f"gh {PINS['gh']}"] == "done" and panel(refresh)["gh workflow scope"] == "missing"
    assert next_step(refresh) == "you run: gh auth refresh --hostname github.com --scopes workflow"


@pytest.mark.parametrize(("code", "out", "err", "problem"), [
    (1, "", "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n",
     "error connecting to api.github.com\n  check your internet connection or https://githubstatus.com"),
    (0, '{"hosts": {}}', "", "waiting for a gh login to github.com")])  # logged in to another host only
def test_a_scope_probe_that_shows_no_scopes_asks_for_no_refresh(tmp_path, code, out, err, problem):
    """A refresh adds the workflow scope, so setup asks for one only when the probe showed the scope missing."""
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    gh_scope_probe_answers(tmp_path, code, out, err)
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude")
    assert blocked.returncode == 1 and panel(blocked)["gh login"] == "done"
    assert next_step(blocked) == f"fix gh workflow scope:\n  {problem}"
    assert "gh auth refresh" not in blocked.stdout and not (home / ".claude-workers").exists()


@pytest.mark.parametrize(("protocol", "scopes"), [("ssh", "gist, read:org, repo"), ("https", "")])
def test_a_login_that_pushes_over_ssh_or_lists_no_scopes_needs_no_refresh(tmp_path, protocol, scopes):
    """An SSH push does not use the gh token, and a fine-grained token has permissions instead of scopes."""
    home, setup = make_scratch(tmp_path)
    gh_state(tmp_path, login=True, protocol=protocol, scopes=scopes)
    lines = panel(setup("--hubs", str(tmp_path / "dev"), "--engines", "claude"))
    assert lines["gh login"] == lines["gh workflow scope"] == "done"


# Issue #202, items 5 and 8: a later setup updates the kit and every project


def second_project(tmp_path, home, setup):
    """Add another project to the finished setup, as /new-project does. Return its hub."""
    hub = tmp_path / "dev/second"
    subprocess.run([sys.executable, str(home / ".agent-kit/agent-kit/workers/new_hub.py"), "--hub", str(hub), "--repo",
                    "team/second"], env=setup.env, check=True, capture_output=True)
    return hub


def merge(tmp_path, title, **files):
    """Merge a PR into the kit remote."""
    remote = tmp_path / "kit remote"
    for name, content in files.items():
        (remote / name).parent.mkdir(parents=True, exist_ok=True)
        (remote / name).write_text(content)
    git = ["git", "-C", str(remote), "-c", "user.name=kit", "-c", "user.email=kit@localhost"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", title], check=True)


def drop_hook(hub):
    settings = hub / ".claude/settings.json"
    data = json.loads(settings.read_text())
    del data["hooks"], data["statusLine"]
    settings.write_text(json.dumps(data))
    return settings


def test_a_later_setup_first_updates_the_kit_and_every_project_once(tmp_path):
    home, setup = finished(tmp_path)
    hub = second_project(tmp_path, home, setup)
    settings = drop_hook(hub)
    script = (KIT / "plugin/setup.py").read_text()
    # The kit's copy of setup.py differs from the plugin's now, so setup hands over to it after the update.
    merge(tmp_path, "Newer kit (#2)", **{"skills/fresh/SKILL.md": "---\nname: fresh\n---\n",
                                         "plugin/setup.py": script.replace('print("agent-kit setup")', 'print("new setup")')})
    done = setup()
    assert done.returncode == 0, done.stdout + done.stderr
    update, checklist = done.stdout.split("new setup\n")
    lines = update.splitlines()
    assert re.fullmatch(r"Kit: \w+ \(\d{4}-\d\d-\d\d\) → \w+ \(\d{4}-\d\d-\d\d\)", lines[0])
    assert lines[1:5] == ["  Newer kit (#2)", "Projects:", f"  {tmp_path / 'dev/product'}: updated", f"  {hub}: updated"]
    assert done.stdout.count("Kit: ") == 1 and checklist.splitlines()[-1].startswith("Setup is complete.")
    assert {"hooks", "statusLine"} <= json.loads(settings.read_text()).keys()
    assert all((tmp_path / "dev" / name / ".claude/skills/fresh").is_symlink() for name in ("product", "second"))


def test_the_first_setup_runs_no_update(tmp_path):
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    outputs = [setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility",
                     "private").stdout]
    (home / ".claude-workers/fake-login").touch()
    merge(tmp_path, "Newer kit (#2)", **{"skills/fresh/SKILL.md": "---\nname: fresh\n---\n"})
    outputs.append(setup().stdout)
    assert outputs[1].splitlines()[-1].startswith("Setup is complete.")
    assert not any("Projects:" in out for out in outputs)
    assert (tmp_path / "dev/product/.claude/skills/fresh").is_symlink()  # until then, setup itself pulls the kit


def own_skill(hub, folder=".claude/skills"):
    (hub / folder / "kit-map").unlink()
    (hub / folder / "kit-map").mkdir()


def own_status_line(hub, command="date"):
    settings = hub / ".claude/settings.json"
    settings.write_text(json.dumps(json.loads(settings.read_text()) | {
        "statusLine": {"type": "command", "command": command}}))


@pytest.mark.parametrize("registered", [True, False])
def test_setup_waits_until_the_users_own_status_line_shows_the_map(tmp_path, registered):
    """Without a list of the projects, as after the user deleted the kit, setup runs no update before its checklist."""
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    own_status_line(hub)
    if not registered:
        (home / ".agent-kit/hubs.toml").unlink()
    done = setup()
    assert done.returncode == 1 and "Setup is complete" not in done.stdout
    assert ("Projects:" in done.stdout) == registered
    step, command = next_step(done).split("add this command to it: ")
    assert step.startswith(f"fix first project hub {hub} (team/product, private):\n  WARN small kit map ")
    assert json.loads((hub / ".claude/settings.json").read_text())["statusLine"]["command"] == "date"
    own_status_line(hub, f"date; {command}")
    done = setup()
    assert done.returncode == 0 and done.stdout.splitlines()[-1].startswith("Setup is complete.")
    assert json.loads((hub / ".claude/settings.json").read_text())["statusLine"]["command"] == f"date; {command}"


def own_text(hub):
    """The user's own changes to what the installer wrote: the list of repositories, and no handoff note."""
    guide = hub / "CLAUDE.md"
    text = guide.read_text().replace("Repositories: `team/product`", "Repositories: `team/mine`")
    assert "`team/mine`" in text
    guide.write_text(text)
    (hub / "notes/coordinator-resume.md").unlink()


@pytest.mark.parametrize("problem", ["status line", "protection", "guide"])
def test_setup_only_reports_a_problem_of_a_registered_project(tmp_path, problem):
    """The installer would write the user's guide and notes again, and the update has added what needs no decision."""
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    own_text(hub)
    if problem == "status line":
        own_status_line(hub)
    elif problem == "guide":
        (hub / "CLAUDE.md").unlink()
    else:
        gh_state(tmp_path, protection=None)
    before, count = snapshot(hub), len(calls(tmp_path))
    done = setup()
    assert done.returncode == 1 and next_step(done).startswith(f"fix first project hub {hub} (team/product, private):\n  ")
    assert {"status line": "add this command to it: ", "protection": "main protection",
            "guide": "CLAUDE.md. Run new_hub.py with --repo to add it"}[problem] in next_step(done)
    assert snapshot(hub) == before and changes(calls(tmp_path)[count:]) == []


def test_setup_clones_a_missing_checkout_of_a_registered_project_and_keeps_the_users_text(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    own_text(hub)
    shutil.rmtree(hub / "product")
    before = snapshot(hub)
    done = setup()  # the update before the checklist said that the checkout is missing
    assert f"  {hub}: needs you: team/product clone: missing clone " in done.stdout and (hub / "product/.git").is_dir()
    assert setup().returncode == 0
    assert {path: found for path, found in snapshot(hub).items() if hub / "product" not in (path, *path.parents)} == before


def test_setup_is_not_complete_without_a_codex_skill_of_a_project_that_was_not_registered(tmp_path):
    """No update ran before the checklist. A project that Codex does not use can stay without the Codex items."""
    home, setup = finished(tmp_path)
    hub, registry = tmp_path / "dev/product", home / ".agent-kit/hubs.toml"
    own_skill(hub, ".agents/skills")
    registry.unlink()
    for _ in range(2):  # the first run registers the project, so the second one starts with an update
        done = setup()
        assert done.returncode == 1 and "Setup is complete" not in done.stdout
        assert ".agents/skills/kit-map" in next_step(done)
    shutil.rmtree(hub / ".agents")
    shutil.rmtree(hub / ".codex")
    registry.unlink()
    assert setup().returncode == 0


@pytest.mark.parametrize(("spoil", "line"), [
    (own_skill, "skill kit-map: expected a symlink to "),
    (lambda hub: own_skill(hub, ".agents/skills"), "skill kit-map for Codex: expected a symlink to "),
    (lambda hub: (hub / ".claude/settings.json").write_text('{"hooks": 3}'), "invalid hooks in "),
    (lambda hub: own_status_line(hub), "small kit map in Claude sessions: the owner's own statusLine is in "),
    (shutil.rmtree, "its folder is gone. If you deleted the project, remove its path from ")])
def test_setup_is_not_complete_while_any_project_misses_a_part(tmp_path, spoil, line):
    home, setup = finished(tmp_path)
    hub = second_project(tmp_path, home, setup)
    spoil(hub)
    done = setup()
    assert done.returncode == 1 and "Setup is complete" not in done.stdout
    assert f"  {hub}: needs you: {line}" in done.stdout
    assert panel(done)["every project"] == "missing" and next_step(done).startswith("fix ")


def test_setup_does_not_create_a_deleted_first_project_again(tmp_path):
    """A new hub gets the Codex command rules, so the user decides first."""
    home, setup = finished(tmp_path)
    hub, registry = tmp_path / "dev/product", home / ".agent-kit/hubs.toml"
    second_project(tmp_path, home, setup)
    shutil.rmtree(hub)
    for _ in range(2):
        done = setup()
        assert done.returncode == 1 and not hub.exists() and f"  {hub}: needs you: its folder is gone. " in done.stdout
        assert next_step(done).startswith(f"fix first project hub {hub} (team/product, private):\n  {hub} is gone. "
                                          "Restore it, or remove it from hubs.toml to create it again. ")
    registry.write_text(f'hubs = ["{tmp_path / "dev/second"}"]\n')  # the user's decision, as the line says
    assert setup().returncode == 0 and (hub / "hub.toml").is_file()


def test_setup_changes_nothing_while_kit_work_runs(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    drop_hook(hub)
    merge(tmp_path, "Newer kit (#2)", **{"skills/fresh/SKILL.md": "---\nname: fresh\n---\n"})
    (tmp_path / "bin/ps").write_text(f"#!/bin/sh\necho '7 1 claude -p --name {hub}/product-wt/12-add-users'\n")
    before, count = snapshot(home, hub), len(calls(tmp_path))
    kit = home / ".agent-kit/agent-kit"
    head = subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"])
    waiting = setup()
    assert waiting.returncode == 1 and panel(waiting) == {f"kit checkout {kit}": "missing"}
    assert next_step(waiting) == (f"fix kit checkout {kit}:\n  The update changed nothing: kit work runs now in {hub}. "
                                  "Try again later, when it has ended")
    assert snapshot(home, hub) == before and calls(tmp_path)[count:] == []
    assert subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"]) == head


def test_a_kit_from_before_the_update_script_gets_it_and_runs_it(tmp_path):
    home, setup = make_scratch(tmp_path)
    script = tmp_path / "kit remote/workers/update_kit.py"
    content = script.read_text()
    script.unlink()
    merge(tmp_path, "Old kit (#1)")
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility", "private")
    (home / ".claude-workers/fake-login").touch()
    assert setup().returncode == 0
    hub, kit = tmp_path / "dev/product", home / ".agent-kit/agent-kit"
    settings = drop_hook(hub)
    merge(tmp_path, "Update script (#2)", **{"workers/update_kit.py": content})

    # Work that the old kit started also stops the pull that brings the script.
    (tmp_path / "bin/ps").write_text(f"#!/bin/sh\necho '7 1 python3 autopilot.py --repo {hub}/product'\n")
    before, old = snapshot(home, hub), subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"], text=True)
    waiting = setup()
    assert waiting.returncode == 1 and f"The update changed nothing: kit work runs now in {hub}. " in next_step(waiting)
    assert snapshot(home, hub) == before
    assert subprocess.check_output(["git", "-C", str(kit), "rev-parse", "HEAD"], text=True) == old

    (tmp_path / "bin/ps").write_text("#!/bin/sh\n")
    done = setup()
    assert done.returncode == 0 and f"  {hub}: updated\n" in done.stdout
    first, title = done.stdout.splitlines()[:2]
    assert first.startswith(f"Kit: {old[:7]} (") and " → " in first and title == "  Update script (#2)"
    assert {"hooks", "statusLine"} <= json.loads(settings.read_text()).keys()


def test_the_update_prepares_a_codex_home_again_for_another_codex_version(tmp_path):
    """A kit that pins another Codex needs a new model list, which only that Codex fetches."""
    home, setup = finished(tmp_path, engines="claude,codex")
    cache = home / ".codex-workers/models_cache.json"
    cache.write_text(cache.read_text().replace(PINS["codex"], "0.1.0"))
    hub = tmp_path / "dev/product"
    drop_hook(hub)
    count = len(calls(tmp_path))
    done = setup()
    assert done.returncode == 0, done.stdout
    assert f"  {hub}: updated\n" in done.stdout and ["codex", "debug", "models"] in calls(tmp_path)[count:]


def test_the_update_brings_a_pulled_command_guard_to_the_codex_home(tmp_path):
    """The user runs /kit-update, so no step of setup repairs the home after it."""
    home, setup = finished(tmp_path, engines="claude,codex")
    guard, hub = home / ".codex-workers/rules/codex-guard.rules", tmp_path / "dev/product"
    newer = guard.read_text() + "# a newer guard\n"
    merge(tmp_path, "Newer guard (#2)", **{"hooks/codex-guard.rules": newer})
    done = subprocess.run([sys.executable, str(home / ".agent-kit/agent-kit/workers/update_kit.py")], env=setup.env,
                          capture_output=True, text=True)
    assert (done.returncode, done.stdout.splitlines()[1:]) == (0, [
        "  Newer guard (#2)", "Projects:", f"  {hub}: already up to date", "Nothing to do"]), done.stderr
    assert guard.read_text() == newer


def test_a_worker_login_that_is_gone_is_the_next_step_after_the_update(tmp_path):
    home, setup = finished(tmp_path)
    (home / ".claude-workers/fake-login").unlink()
    done = setup()
    assert done.returncode == 1 and "The update stopped at the worker homes: Worker Claude home is not ready" in done.stdout
    assert next_step(done) == f"you run: CLAUDE_CONFIG_DIR={home / '.claude-workers'} claude auth login"
