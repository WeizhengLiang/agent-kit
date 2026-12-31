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
FIRST_SENTENCE = "Help me plan the first piece of work for this project."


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
    assert "Next: answer yes or no:" in script and "`Next: answer yes or no: ...`" in text


@pytest.fixture
def tmp_path(tmp_path_factory):
    """The same empty folder for each test here. The files of a setup hold absolute paths, so once() can copy them only
    to the path where setup made them."""
    path = tmp_path_factory.getbasetemp() / "scratch"
    if path.exists():
        shutil.rmtree(path)
    path.mkdir()
    return path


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
        print("$ setup", *args, f"\n{done.stdout}")  # pytest shows it for a failed test, and with -rP for each one
        return done

    setup.env = env
    return home, setup


def panel(done):
    """Each checklist line's label, in order, with done or missing."""
    return {label: state for state, label in re.findall(r"^  (done|missing) +([^:\n]+)", done.stdout, re.M)}


def state_of(done, start):
    """The state of the one checklist line whose label starts so."""
    found, = [state for label, state in panel(done).items() if label.startswith(start)]
    return found


def tool(name, installed=None, least=None):
    """The label of a tool's checklist line."""
    purpose = {"claude-code": "plans and writes the code", "codex": "reviews the code", "gh": "works with GitHub",
               "uv": "runs setup and the kit's tests", "python3": "runs the kit's scripts"}[name]
    label = f"{name} {least or PINS[name]} or later, which {purpose}" + f" ({installed} installed)" * bool(installed)
    return label + (". This line accepts a later version, but the Codex worker home below needs exactly "
                    f"{PINS['codex']}") * (name == "codex")


def project_label(hub, repo="team/product", visibility="private"):
    return f"first project {repo} ({visibility}) in its hub {hub}, the folder with its code, notes and settings"


def say_yes(setup, visibility="private", repo="team/product"):
    """Answer the question that setup asks before it creates a repository, or starts with one that exists."""
    return setup("--repo", repo, "--visibility", visibility)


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
    hubs_question, engines_question = next_step(first).removeprefix("answer these questions:\n").splitlines()
    assert re.fullmatch(r"  --hubs DIR: the folder for your projects\. .+ Default: ~/dev", hubs_question)
    assert re.fullmatch(r"  --engines claude\|claude,codex: which AI writes the code\. .+ Default: claude",
                        engines_question)
    assert panel(first)[f"kit checkout {kit}, the one copy of the kit on this Mac"] == "done"
    assert not claude_home.exists()

    waiting = setup("--hubs", str(hubs), "--engines", engines)
    command, why = next_step(waiting).split("\n  ")
    assert command == "you run: gh auth login --scopes workflow" and "on GitHub in your name" in why
    assert not claude_home.exists()
    gh_login(tmp_path)

    claude_login = setup()
    command, why = next_step(claude_login).split("\n  ")
    assert command == f"you run: CLAUDE_CONFIG_DIR={claude_home} claude auth login"
    assert "so workers need a second login." in why and "An API key does not work." in why
    assert state_of(claude_login, f"Claude worker home {claude_home}, ") == "done"
    (claude_home / "fake-login").touch()

    if engines == "claude,codex":
        # A new Codex home takes the login first, then the model cache refresh, then the home's setup.
        codex_login = setup()
        command, why = next_step(codex_login).split("\n  ")
        assert command == f"you run: CODEX_HOME={codex_home} codex login" and "one login for each folder" in why
        assert codex_home.is_dir() and not (codex_home / "config.toml").exists()  # Codex logs in only to a home
        assert not any(cmd[1:] == ["debug", "models"] for cmd in calls(tmp_path))
        (codex_home / "auth.json").touch()

    project = setup()
    repo_question, visibility_question = next_step(project).removeprefix("answer these questions:\n").splitlines()
    assert re.fullmatch(r"  --repo OWNER/NAME: the GitHub repository .+ Default: team/my-project", repo_question)
    assert re.fullmatch(r"  --visibility public\|private: who can read .+ Default: public", visibility_question)
    assert (home / ".claude/skills/new-project").resolve() == kit / "skills/new-project"
    if engines == "claude,codex":
        assert state_of(project, f"Codex worker home {codex_home}, ") == "done"
        assert ["codex", "debug", "models"] in calls(tmp_path)

    assert next_step(setup("--repo", "team/product", "--visibility", "public")).startswith("answer yes or no: ")
    done = say_yes(setup, "public")
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(panel(done).values()) == {"done"}
    assert ["repo", "create", "team/product", "--public"] in calls(tmp_path)
    assert done.stdout.splitlines()[-5:] == [
        f"Setup is complete. Your project is in {hubs / 'product'}.", "To start, run this command in your terminal:",
        f"  cd {hubs / 'product'} && claude", "Then type this sentence:", f"  {FIRST_SENTENCE}"]
    codex = "codex" in engines
    expected = ["kit checkout", "claude-code ", *(["codex "] if codex else []), "gh ", "uv ", "python3 3.11 or later",
                "git 2.38 or later", "GitHub login", "GitHub permission", "Claude worker home", "Claude worker login",
                *(["Codex worker login", "Codex worker home"] if codex else []),
                "/new-project, the command", project_label(hubs / "product", visibility="public")]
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


def once(tmp_path, name, steps):
    """A scratch home after the steps. Only the first test that needs them runs them, and the others get a copy of the
    result: each run of setup takes about a second, and CI has 10 minutes for all tests."""
    home, setup = make_scratch(tmp_path)
    saved = tmp_path.with_name(name)
    if saved.exists():
        shutil.rmtree(tmp_path)
        shutil.copytree(saved, tmp_path, symlinks=True)
    else:
        steps(home, setup)
        shutil.copytree(tmp_path, saved, symlinks=True)
    return home, setup


def finished(tmp_path, engines="claude", visibility="private"):
    """A finished setup for team/product, with each login done as the person would."""
    def steps(home, setup):
        gh_login(tmp_path)
        setup("--hubs", str(tmp_path / "dev"), "--engines", engines, "--repo", "team/product",
              "--visibility", visibility)
        (home / ".claude-workers/fake-login").touch()
        if "codex" in engines:
            setup()
            (home / ".codex-workers/auth.json").touch()
        assert next_step(setup()).startswith("answer yes or no: ")
        done = say_yes(setup, visibility)
        assert done.returncode == 0, done.stdout + done.stderr

    return once(tmp_path, f"finished {engines} {visibility}", steps)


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
    label = f"kit checkout {kit}, the one copy of the kit on this Mac"
    assert panel(rejected) == {label: "missing"} and next_step(rejected).startswith(f"fix {label}:")


def version_after(pin, step):
    """The pin with its last number moved by step. Below 0, the version is an older one with a high last number."""
    *head, minor, last = map(int, pin.split("."))
    return ".".join(map(str, [*head, minor, last + step] if last + step >= 0 else [*head, minor - 1, 99]))


@pytest.mark.parametrize(("step", "suffix", "state"), [
    (0, "", "done"), (10, "", "done"), (-1, "", "missing"), (0, "-alpha.1", "missing"), (1, "-alpha.1", "done")])
def test_a_tool_at_or_above_its_pin_is_done(tmp_path, step, suffix, state):
    """The line shows the installed version. A pre-release of the pin comes before the pin."""
    names = ("claude-code", "codex", "gh", "uv")
    found = {name: version_after(PINS[name], step) + suffix for name in names}
    home, setup = make_scratch(tmp_path, FAKE_CLAUDE_VERSION=found["claude-code"],
                               FAKE_CODEX_VERSION=found["codex"])
    gh_state(tmp_path, version=found["gh"])
    (tmp_path / "bin/uv").write_text(f"#!/bin/sh\necho 'uv {found['uv']} (Homebrew 2026-12-01)'\n")
    done = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude,codex")
    lines = panel(done)
    assert {name: lines[tool(name, found[name])] for name in names} == dict.fromkeys(names, state)
    assert next_step(done).startswith("you run: gh auth login")  # an older tool does not stop the next steps
    if state == "missing":
        assert f"{tool('gh', found['gh'])}: found gh version {found['gh']} (2026-11-12). To update it, get version " \
               f"{PINS['gh']} or later from {ROWS['gh']['source']}\n" in done.stdout


def test_a_codex_that_the_worker_home_cannot_use_names_the_version_to_install(tmp_path):
    """The worker home reads the model list of exactly the pinned Codex, so a newer one stops there with its reason.
    Its own line is done, and both lines say that they need different versions."""
    home, setup = make_scratch(tmp_path, FAKE_CODEX_VERSION=version_after(PINS["codex"], 1))
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude,codex")
    (home / ".claude-workers/fake-login").touch()
    setup()
    (home / ".codex-workers/auth.json").touch()
    blocked = setup()
    assert panel(blocked)[tool("codex", version_after(PINS["codex"], 1))] == "done"
    label, problem = next_step(blocked).split(":\n  ")
    assert label.startswith("fix Codex worker home ") and label.endswith(f"It needs exactly Codex {PINS['codex']}")
    assert problem.split("\n  ") == [
        f"workers need exactly Codex {PINS['codex']}, and you have another version. "
        f"To install it, run: npm install -g @openai/codex@{PINS['codex']}",
        "The codex line of the checklist checks only the program, so it accepts a later version.",
        f"Workers also need the list of AI models that Codex writes. The kit accepts only the list of {PINS['codex']}.",
        f"After the installation, your own Codex sessions use {PINS['codex']} too."]


@pytest.mark.parametrize("step", [1, -1], ids=["newer", "older"])
def test_a_saved_list_of_models_does_not_hide_another_codex_version(tmp_path, step):
    """Issue #224, item 3. Setup leaves the worker home as it is, so the list stays right for the exact version."""
    home, setup = finished(tmp_path, engines="claude,codex")
    codex_home = home / ".codex-workers"
    setup.env["FAKE_CODEX_VERSION"] = version_after(PINS["codex"], step)
    before, count = snapshot(codex_home), len(calls(tmp_path))
    blocked = setup()
    assert blocked.returncode == 1 and state_of(blocked, f"Codex worker home {codex_home}, ") == "missing"
    assert next_step(blocked).startswith(f"fix Codex worker home {codex_home}, ")
    assert (f"It needs exactly Codex {PINS['codex']}: workers need exactly Codex {PINS['codex']}, and you have another "
            f"version. To install it, run: npm install -g @openai/codex@{PINS['codex']}\n") in blocked.stdout
    assert snapshot(codex_home) == before and changes(calls(tmp_path)[count:]) == []
    setup.env["FAKE_CODEX_VERSION"] = PINS["codex"]  # what the person's installation leaves behind
    assert setup().returncode == 0


def test_the_codex_worker_home_names_the_version_to_install_before_its_login(tmp_path):
    home, setup = make_scratch(tmp_path, FAKE_CODEX_VERSION=version_after(PINS["codex"], 1))
    gh_login(tmp_path)
    setup("--hubs", str(tmp_path / "dev"), "--engines", "claude,codex")
    (home / ".claude-workers/fake-login").touch()
    login = setup()
    assert next_step(login).startswith("you run: CODEX_HOME=")
    assert (f"and you have another version. To install it, run: npm install -g @openai/codex@{PINS['codex']}\n"
            in login.stdout)


@pytest.mark.parametrize(("name", "fault", "problem"), [
    ("gh", "missing", "not installed. To install it, "),
    ("codex", "missing", "not installed. To install it, run: npm "),
    ("codex", "broken", "cannot run codex: env: node: No such file or directory. To install it again, run: npm ")])
def test_a_missing_or_broken_tool_stops_the_steps_that_need_it(tmp_path, name, fault, problem):
    home, setup = make_scratch(tmp_path, missing=(name,))
    if fault == "broken":  # on PATH but unable to run, as an npm codex without node
        script = tmp_path / "bin" / name
        script.write_text("#!/bin/sh\necho 'env: node: No such file or directory' >&2\nexit 127\n")
        script.chmod(0o755)
    gh_login(tmp_path)
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude,codex")
    assert blocked.returncode == 1
    assert next_step(blocked).startswith(f"fix {tool(name)}:\n  {problem}")
    assert "you run:" not in blocked.stdout
    assert not (home / ".claude-workers").exists() and not (home / ".codex-workers").exists()


def test_an_existing_hub_for_another_repo_is_a_folder_collision(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    before, count = snapshot(hub), len(calls(tmp_path))
    collision = setup("--repo", "other/product")
    assert collision.returncode == 1 and "Setup is complete" not in collision.stdout
    assert panel(collision)[project_label(hub, "other/product")] == "missing"
    assert next_step(collision).startswith(f"fix {project_label(hub, 'other/product')}:\n"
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
    assert next_step(collision).startswith(f"fix {project_label(hub)}:\n"
                                           f"  {hub} holds other files.")
    assert [p.name for p in hub.iterdir()] == ["notes.txt"] and changes(calls(tmp_path)[count:]) == []


@pytest.mark.parametrize(("actual", "advice"), [
    ("public", "Answer --visibility public, or change the repository on GitHub."),
    ("internal", "Answer another --repo, or change the repository on GitHub.")])  # --visibility has no internal
def test_a_repo_at_another_visibility_is_reported_and_left_unchanged(tmp_path, actual, advice):
    home, setup = finished(tmp_path, visibility="private")
    gh_state(tmp_path, visibility=actual)
    count = len(calls(tmp_path))
    mismatch = setup()
    hub = tmp_path / "dev/product"
    assert mismatch.returncode == 1
    assert panel(mismatch)[project_label(hub)] == "missing"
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
    assert next_step(setup()).startswith("answer yes or no: ")  # an older tool does not stop the project
    blocked = say_yes(setup, "public")
    line = tool("python3", "3.9.6", least="3.11")
    assert blocked.returncode == 1 and "Setup is complete" not in blocked.stdout
    assert [label for label, state in panel(blocked).items() if state == "missing"] == [line]
    assert next_step(blocked) == f"fix {line}:\n  found Python 3.9.6. To update it, run: uv python install --default"


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_steps_for_an_existing_public_repo_keep_its_ci_on_github_hosted_runners(tmp_path, visibility):
    """A self-hosted runner must never run a public repo's PR code, so the copied workflow names ubuntu-latest."""
    home, setup = existing_repo(tmp_path, visibility=visibility)
    setup()
    steps = say_yes(setup, visibility)
    assert steps.returncode == 1
    assert next_step(steps).startswith(f"fix {project_label(tmp_path / 'dev/product', visibility=visibility)}:")
    copy, = [line.strip() for line in next_step(steps).splitlines() if line.strip().startswith("2. ")]
    assert "templates/github" in copy and ("ubuntu-latest" in copy) == (visibility == "public")


# Issue #203, items 4 and 8: setup asks before it creates a repository, or starts with one that exists


def ready_for_the_project(tmp_path, visibility="private", repo="team/product", **github):
    """A setup with every login done and every question answered, so the next run comes to the first project."""
    def steps(home, setup):
        gh_login(tmp_path)
        setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", repo, "--visibility", visibility)
        (home / ".claude-workers/fake-login").touch()

    home, setup = once(tmp_path, f"ready {repo.replace('/', ' ')} {visibility}", steps)
    gh_state(tmp_path, visibility=visibility, **github)
    return home, setup


def existing_repo(tmp_path, visibility="private", **github):
    """The first project's repository is on GitHub, without the task form, the workflow, the protection and labels."""
    return ready_for_the_project(tmp_path, visibility, exists=True, **github)


def created(tmp_path):
    return [cmd[2:] for cmd in calls(tmp_path) if cmd[:2] == ["repo", "create"]]


@pytest.mark.parametrize(("visibility", "readers"), [("public", "everyone"), ("private", "only people with access")])
def test_setup_creates_a_repository_only_after_a_yes_to_its_name_and_visibility(tmp_path, visibility, readers):
    home, setup = ready_for_the_project(tmp_path, visibility)
    question = (f"answer yes or no: Shall setup create the {visibility} repository team/product on GitHub, "
                f"which {readers} can read?\n  yes: --repo team/product --visibility {visibility}\n"
                "  no: another --repo or another --visibility")
    for _ in range(2):  # a run without an answer asks again
        asked = setup()
        assert asked.returncode == 1 and next_step(asked) == question
        assert panel(asked)[project_label(tmp_path / "dev/product", visibility=visibility)] == "missing"
    assert created(tmp_path) == [] and not (tmp_path / "dev").exists()
    assert say_yes(setup, visibility).returncode == 0
    assert created(tmp_path) == [["team/product", f"--{visibility}"]]
    assert "asked" not in json.loads((home / ".agent-kit/setup.json").read_text())


@pytest.mark.parametrize(("answer", "asks_for"), [
    (("--repo", "team/other", "--visibility", "private"), "private repository team/other"),
    (("--repo", "team/product", "--visibility", "public"), "public repository team/product"),
    (("--repo", "team/other"), "private repository team/other"),
    (("--visibility", "public"), "public repository team/product")])
def test_another_answer_than_yes_asks_about_the_new_name_and_visibility(tmp_path, answer, asks_for):
    home, setup = ready_for_the_project(tmp_path)
    setup()
    other = setup(*answer)
    assert f"Shall setup create the {asks_for} on GitHub" in next_step(other) and created(tmp_path) == []
    assert next_step(say_yes(setup)).startswith("answer yes or no: ")  # the first question is no longer open
    assert created(tmp_path) == []


def test_the_answers_from_before_the_question_are_no_yes(tmp_path):
    """The user can give all answers in the first run, before setup showed the question."""
    home, setup = ready_for_the_project(tmp_path)
    assert next_step(say_yes(setup)).startswith("answer yes or no: ") and created(tmp_path) == []
    (home / ".claude-workers/fake-login").unlink()
    assert next_step(say_yes(setup)).startswith("you run: ")  # this yes is used up, although setup stopped earlier
    (home / ".claude-workers/fake-login").touch()
    assert next_step(say_yes(setup)).startswith("answer yes or no: ") and created(tmp_path) == []


PROTECTION = "/branches/main/protection"  # the part of the endpoint that only this read has
STEPS = {"merge": "Allow only squash merges", "form": "Merge one pull request with the kit's files",
         "workflow": "Merge the test run, the workflow that tests each change.",
         "protection": "Protect the main branch", "labels": "Create the kit's labels"}
DONE = {"merge": {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False}, "form": True,
        "workflow": "on: pull_request\njobs:\n  ci:\n", "protection": {"strict": True, "contexts": ["ci"]},
        "labels": ["autopilot", "needs-owner", "autopilot-fix-1", "autopilot-fix-2", "autopilot-invalid-review-1",
                   "autopilot-invalid-review-2"]}


@pytest.mark.parametrize("finished_parts", [
    (), ("merge", "labels"), ("form",), ("workflow",), ("merge", "form", "protection", "labels")])
def test_setup_names_the_steps_on_github_before_it_starts_with_an_existing_repo(tmp_path, finished_parts):
    home, setup = existing_repo(tmp_path, **{part: DONE[part] for part in finished_parts})
    hub = tmp_path / "dev/product"
    asked = setup()
    question, changes, *steps, after, yes, no = next_step(asked).splitlines()
    assert question == ("answer yes or no: Shall setup start with your private repository team/product, "
                        "which is on GitHub already?")
    assert "You must do these steps there" in changes and after == "After your yes, setup shows how to do each step."
    assert yes == "  yes: --repo team/product --visibility private" and no.startswith("  no: ")
    expected = [text for part, text in STEPS.items() if part not in finished_parts]
    assert [line[:len(f"  {i}. {text}")] for i, (line, text) in enumerate(zip(steps, expected), 1)] == [
        f"  {i}. {text}" for i, text in enumerate(expected, 1)] and len(steps) == len(expected)
    assert not hub.exists() and changes_nothing_on_github(tmp_path)
    started = say_yes(setup)
    assert (hub / "hub.toml").is_file() and changes_nothing_on_github(tmp_path)
    assert next_step(started).startswith(f"fix {project_label(hub)}:\n  team/product misses parts on GitHub that "
                                         "the kit needs. The last lines say how to add them\n")
    assert "First setup for team/product" in next_step(started)


@pytest.mark.parametrize("workflow", [DONE["workflow"] + "    name: Tests\n", {"ci.yml.disabled": DONE["workflow"]}],
                         ids=["another-check", "no-workflow-file"])
def test_setup_lists_the_test_run_when_no_workflow_reports_its_check(tmp_path, workflow):
    """A job with the ID `ci` and the name `Tests` reports the check `Tests`, so autopilot would wait for `ci`. GitHub
    runs only a file whose name ends with .yml or .yaml."""
    home, setup = existing_repo(tmp_path, **DONE | {"workflow": workflow})
    asked = next_step(setup())
    assert asked.startswith("answer yes or no: ") and [
        part for part, text in STEPS.items() if text in asked] == ["workflow"]
    assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)


PUSH_TO_MAIN = "name: Tests\n\non:\n  push:\n    branches: [main]\n\njobs:\n  ci:\n    runs-on: ubuntu-latest\n"


def test_setup_lists_the_test_run_when_its_workflow_runs_only_on_pushes_to_main(tmp_path):
    """Issue #232, item 1. GitHub reports no check for a pull request then. A push without a filter runs for each."""
    home, setup = existing_repo(tmp_path, **DONE | {"workflow": PUSH_TO_MAIN})
    asked = next_step(setup())
    assert asked.startswith("answer yes or no: ") and [
        part for part, text in STEPS.items() if text in asked] == ["workflow"]
    assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)
    started = next_step(say_yes(setup))
    assert "no job in .github/workflows reports the check 'ci' for a pull request\n" in started
    gh_state(tmp_path, workflow=PUSH_TO_MAIN.replace("    branches: [main]\n", ""))
    assert setup().returncode == 0


def changes_nothing_on_github(tmp_path):
    return not any(cmd[0] in ("repo", "label") and cmd[1] in ("create", "edit") or "PUT" in cmd
                   for cmd in calls(tmp_path))


def test_a_part_that_github_does_not_show_is_a_step_too(tmp_path):
    """GitHub answers so for the protection of a private repository on a plan without it."""
    refusal = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
    home, setup = existing_repo(tmp_path, **DONE | {"errors": {PROTECTION: refusal}})
    asked = next_step(setup())
    assert STEPS["protection"] in asked and "this needs a paid GitHub plan" in asked
    assert not any(text in asked for part, text in STEPS.items() if part != "protection")
    started = next_step(say_yes(setup))
    assert "First setup for team/product\n    4. Protect main" in started and refusal in started


# Issue #224, item 2: GitHub does not answer a read


READS = [
    (PROTECTION, "main protection (ci, strict)", "gh: Service Unavailable (HTTP 503)"),
    (PROTECTION, "main protection (ci, strict)", "gh: API rate limit exceeded for user ID 1. (HTTP 403)"),
    ("task.yml", "issue form on main", "error connecting to api.github.com"),
    ("graphql", "test run on main", "gh: Bad Gateway (HTTP 502)"),
    ("label list", "autopilot label list", "HTTP 504: Gateway Timeout (https://api.github.com/graphql)")]


@pytest.mark.parametrize("parts", [DONE, {}], ids=["ready-repo", "new-repo"])
@pytest.mark.parametrize(("read", "name", "error"), READS)
def test_a_read_that_github_does_not_answer_is_an_error_and_no_missing_part(tmp_path, parts, read, name, error):
    home, setup = existing_repo(tmp_path, **parts | {"errors": {read: error}})
    failed = setup()
    assert failed.returncode == 1 and "yes or no" not in failed.stdout
    assert next_step(failed).startswith(
        f"fix {project_label(tmp_path / 'dev/product')}:\n  could not check team/product {name}: {error}")
    assert not any(text in failed.stdout for text in STEPS.values())
    assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)
    gh_state(tmp_path, errors={})
    again = setup()
    assert again.returncode == 0 if parts else next_step(again).startswith("answer yes or no: ")


@pytest.mark.parametrize("github", [DONE, {}, {"exists": False}], ids=["ready-repo", "repo-without-parts", "no-repo"])
def test_setup_starts_nothing_after_one_failed_lookup_of_the_repository(tmp_path, github):
    """GitHub answers the second lookup, but setup does not look a second time in the same run."""
    home, setup = existing_repo(tmp_path)
    error = "gh: Service Unavailable (HTTP 503)"
    gh_state(tmp_path, errors={"api repos/team/product": error}, errors_once=True, **github)
    failed = setup()
    assert failed.returncode == 1 and next_step(failed) == f"fix {project_label(tmp_path / 'dev/product')}:\n  {error}"
    assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)
    again = setup()
    assert again.returncode == 0 if github == DONE else next_step(again).startswith("answer yes or no: ")


def test_a_yes_starts_nothing_when_github_does_not_answer_a_read(tmp_path):
    home, setup = existing_repo(tmp_path)
    assert next_step(setup()).startswith("answer yes or no: ")
    gh_state(tmp_path, errors={"graphql": "gh: Bad Gateway (HTTP 502)"})
    failed = say_yes(setup)
    assert "test run on main: gh: Bad Gateway (HTTP 502)" in next_step(failed) and "yes or no" not in failed.stdout
    assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)


@pytest.mark.parametrize("parts", [DONE, {}], ids=["ready-repo", "repo-without-parts"])
@pytest.mark.parametrize("guide", ["AGENTS.md", "CLAUDE.md"])
def test_setup_asks_and_starts_nothing_when_github_does_not_answer_a_read_of_a_guide(tmp_path, parts, guide):
    """Issue #232, item 2. The hub check reads the guides too, but only after the installation."""
    error = "gh: Service Unavailable (HTTP 503)"
    home, setup = existing_repo(tmp_path, **parts | {"errors": {f"contents/{guide}": error}})
    for run in (setup, partial(say_yes, setup)):
        failed = run()
        assert failed.returncode == 1 and "yes or no" not in failed.stdout
        assert next_step(failed) == (f"fix {project_label(tmp_path / 'dev/product')}:\n  could not check team/product "
                                     f"agent guide on main, {guide}: {error}")
        assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)
    gh_state(tmp_path, errors={})
    again = setup()
    assert again.returncode == 0 if parts else next_step(again).startswith("answer yes or no: ")


@pytest.mark.parametrize(("parts", "guides", "problems"), [
    (DONE, {}, "AGENTS.md is missing, CLAUDE.md is missing"), ({}, {}, "AGENTS.md is missing, CLAUDE.md is missing"),
    (DONE, {"CLAUDE.md": "@AGENTS.md\n"}, "AGENTS.md is missing"),
    (DONE, {"AGENTS.md": "# Agent guide\n"}, "CLAUDE.md is missing")],
    ids=["ready-repo", "repo-without-parts", "no-AGENTS.md", "no-CLAUDE.md"])
def test_setup_warns_about_a_missing_guide_and_does_not_stop_for_it(tmp_path, parts, guides, problems):
    """Issue #232, item 2. The warning is in setup's own output, above the line of the project. It adds no step."""
    home, setup = existing_repo(tmp_path, **parts)
    hub = tmp_path / "dev/product"
    if not parts:
        complete = setup()
        assert "warning" not in complete.stdout
    gh_state(tmp_path, guides=guides)

    def warns(done):
        lines = done.stdout.splitlines()
        warning, = [i for i, line in enumerate(lines) if line.startswith("  warning ")]
        assert lines[warning].startswith(f"  warning  team/product agent guide on main: {problems}. ")
        assert project_label(hub) in lines[warning + 1]
        return done

    first = warns(setup())
    if parts:
        assert first.returncode == 0 and set(panel(first).values()) == {"done"} and (hub / "hub.toml").is_file()
    else:
        assert next_step(first) == next_step(complete) and next_step(first).startswith("answer yes or no: ")
        assert not (tmp_path / "dev").exists() and changes_nothing_on_github(tmp_path)
        assert "First setup for team/product" in next_step(warns(say_yes(setup))) and (hub / "hub.toml").is_file()


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize(("read", "name", "error"), [
    *READS, ("contents/AGENTS.md", "agent guide on main, AGENTS.md", "gh: Service Unavailable (HTTP 503)")])
def test_setup_clones_nothing_when_github_does_not_answer_a_read_of_the_hub_check(
        tmp_path, registered, read, name, error):
    """The hub exists and its checkout is gone. Without a list of the projects, no update runs before the check. GitHub
    then answers the second check, which would hide the error."""
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    shutil.rmtree(hub / "product")
    if not registered:
        (home / ".agent-kit/hubs.toml").unlink()
    gh_state(tmp_path, errors={read: error}, errors_once=not registered)
    before, count = snapshot(hub), len(calls(tmp_path))
    failed = setup()
    assert failed.returncode == 1 and next_step(failed).startswith(
        f"fix {project_label(hub)}:\n  could not check team/product {name}: {error}")
    assert "misses parts" not in failed.stdout and "missing clone" not in next_step(failed)
    assert snapshot(hub) == before and not any(cmd[:2] == ["repo", "clone"] for cmd in calls(tmp_path)[count:])
    gh_state(tmp_path, errors={})
    assert setup().returncode == 0 and (hub / "product/.git").is_dir()


def test_a_missing_part_on_github_does_not_stop_the_clone_of_a_registered_project(tmp_path):
    """An answer that the plan has no branch protection is a missing part, and no failed read."""
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    shutil.rmtree(hub / "product")
    refusal = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
    gh_state(tmp_path, errors={PROTECTION: refusal})
    done = setup()
    assert (hub / "product/.git").is_dir() and "team/product misses parts on GitHub" in next_step(done)
    assert refusal in next_step(done) and "could not check" not in done.stdout


def test_an_existing_repo_that_misses_nothing_starts_without_a_question(tmp_path):
    home, setup = existing_repo(tmp_path, **DONE)
    done = setup()
    assert done.returncode == 0, done.stdout
    assert (tmp_path / "dev/product/hub.toml").is_file() and created(tmp_path) == []


YES_OR_NO = ("Shall setup create ", "Shall setup start with ")


def test_the_readme_has_each_question_with_its_default_and_the_first_sentence():
    text = (KIT / "README.md").read_text()
    script = (PLUGIN / "setup.py").read_text()
    for words in ("folder for your projects", "which AI writes the code", FIRST_SENTENCE):
        assert words.casefold() in text.casefold() and words in script
    assert all(default in text for default in ("`~/dev`", "`my-project`"))
    # A yes or no question has no default. Setup asks it for a new repository, or for one that misses parts on GitHub.
    rows = [line.strip("| ").split(" | ") for line in text.splitlines() if line.startswith("| Shall setup ")]
    assert [(question[:len(start)], default) for (question, default), start in zip(rows, YES_OR_NO, strict=True)] == [
        (start, "none: setup waits for your yes") for start in YES_OR_NO]
    assert all(start in script for start in YES_OR_NO)
    assert "misses nothing on GitHub, setup starts with it and asks neither" in text


def test_an_https_login_without_the_workflow_scope_is_refreshed_before_setup_creates_the_repo(tmp_path):
    """The new repo's first push adds .github/workflows/ci.yml, which GitHub refuses over HTTPS from a token
    without the workflow scope."""
    home, setup = make_scratch(tmp_path)
    gh_state(tmp_path, login=True, protocol="https", scopes="gist, read:org, repo")
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product",
                    "--visibility", "public")
    assert state_of(blocked, "GitHub login") == "done" and state_of(blocked, "GitHub permission") == "missing"
    assert next_step(blocked).startswith("you run: gh auth refresh --hostname github.com --scopes workflow\n"
                                         "  Without this permission, ")
    assert not any(cmd[:2] == ["repo", "create"] for cmd in calls(tmp_path))

    gh_state(tmp_path, scopes="gist, read:org, repo, workflow")  # what the person's refresh leaves behind
    setup()
    (home / ".claude-workers/fake-login").touch()
    setup()
    done = say_yes(setup, "public")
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


PERMISSION = "GitHub permission to add a test run to a project"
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
    assert blocked.returncode == 1 and state_of(blocked, "GitHub login") == "done"
    assert panel(blocked)[tool("gh", "2.40.0")] == state_of(blocked, "GitHub permission") == "missing"
    assert next_step(blocked) == (f"fix {PERMISSION}:\n  this gh cannot check the token's scopes (unknown flag: "
                                  f"{flag}). To update it, get version {PINS['gh']} or later from "
                                  f"{ROWS['gh']['source']}")
    assert "gh auth refresh" not in blocked.stdout
    assert not (home / ".claude-workers").exists() and not any(cmd[:2] == ["repo", "create"] for cmd in calls(tmp_path))

    restore()
    gh_state(tmp_path, version=PINS["gh"])  # what the person's install of the pinned gh leaves behind
    refresh = setup()
    assert panel(refresh)[tool("gh", PINS["gh"])] == "done" and state_of(refresh, "GitHub permission") == "missing"
    assert next_step(refresh).startswith("you run: gh auth refresh --hostname github.com --scopes workflow\n")


@pytest.mark.parametrize(("code", "out", "err", "problem"), [
    (1, "", "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n",
     "error connecting to api.github.com\n  check your internet connection or https://githubstatus.com"),
    (0, '{"hosts": {}}', "", "waiting for a login to github.com")])  # logged in to another host only
def test_a_scope_probe_that_shows_no_scopes_asks_for_no_refresh(tmp_path, code, out, err, problem):
    """A refresh adds the workflow scope, so setup asks for one only when the probe showed the scope missing."""
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    gh_scope_probe_answers(tmp_path, code, out, err)
    blocked = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude")
    assert blocked.returncode == 1 and state_of(blocked, "GitHub login") == "done"
    assert next_step(blocked) == f"fix {PERMISSION}:\n  {problem}"
    assert "gh auth refresh" not in blocked.stdout and not (home / ".claude-workers").exists()


@pytest.mark.parametrize(("protocol", "scopes"), [("ssh", "gist, read:org, repo"), ("https", "")])
def test_a_login_that_pushes_over_ssh_or_lists_no_scopes_needs_no_refresh(tmp_path, protocol, scopes):
    """An SSH push does not use the gh token, and a fine-grained token has permissions instead of scopes."""
    home, setup = make_scratch(tmp_path)
    gh_state(tmp_path, login=True, protocol=protocol, scopes=scopes)
    done = setup("--hubs", str(tmp_path / "dev"), "--engines", "claude")
    assert state_of(done, "GitHub login") == state_of(done, "GitHub permission") == "done"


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
    assert done.stdout.count("Kit: ") == 1 and "\nSetup is complete. " in checklist
    assert {"hooks", "statusLine"} <= json.loads(settings.read_text()).keys()
    assert all((tmp_path / "dev" / name / ".claude/skills/fresh").is_symlink() for name in ("product", "second"))


def test_the_first_setup_runs_no_update(tmp_path):
    home, setup = make_scratch(tmp_path)
    gh_login(tmp_path)
    outputs = [setup("--hubs", str(tmp_path / "dev"), "--engines", "claude", "--repo", "team/product", "--visibility",
                     "private").stdout]
    (home / ".claude-workers/fake-login").touch()
    merge(tmp_path, "Newer kit (#2)", **{"skills/fresh/SKILL.md": "---\nname: fresh\n---\n"})
    outputs += [setup().stdout, say_yes(setup).stdout]
    assert "\nSetup is complete. " in outputs[2]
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
    assert step.startswith(f"fix {project_label(hub)}:\n  WARN small kit map ")
    assert json.loads((hub / ".claude/settings.json").read_text())["statusLine"]["command"] == "date"
    own_status_line(hub, f"date; {command}")
    done = setup()
    assert done.returncode == 0 and "\nSetup is complete. " in done.stdout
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
    assert done.returncode == 1 and next_step(done).startswith(f"fix {project_label(hub)}:\n  ")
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
    assert {path: found for path, found in snapshot(hub).items() if hub / "product" not in (path, *path.parents)} == before


# Issue #221, items 2, 3 and 5: what setup repairs, and what it leaves


@pytest.mark.parametrize("other", ["ready", "needs the user"])
def test_setup_updates_again_after_its_own_repair_of_the_first_project(tmp_path, other):
    """The same run is complete, unless another project needs the user. The user sees what both updates say."""
    home, setup = finished(tmp_path)
    hub, second = tmp_path / "dev/product", second_project(tmp_path, home, setup)
    shutil.rmtree(hub / "product")
    if other != "ready":
        own_status_line(second)
    done = setup()
    first, again = done.stdout.split("agent-kit setup\n")
    assert f"  {hub}: needs you: team/product clone: missing clone " in first
    assert again.count("Projects:") == 1 and f"  {hub}: already up to date\n" in again
    if other == "ready":
        assert done.returncode == 0 and set(panel(done).values()) == {"done"} and "\nSetup is complete. " in again
    else:
        assert done.returncode == 1 and "Setup is complete" not in done.stdout
        assert f"  {second}: needs you: small kit map " in again
        assert [label for label, state in panel(done).items() if state == "missing"] == ["update of every project"]
        assert next_step(done) == "fix update of every project:\n  do what the update above says"


def offline_once(tmp_path, home):
    """The Codex worker home needs a new model list, and its first read fails. So the update stops at the home, and
    then setup repairs it."""
    codex, count = tmp_path / "bin/codex", tmp_path / "failed-once"
    codex.rename(tmp_path / "ready-codex")
    (home / ".codex-workers/models_cache.json").unlink()
    codex.write_text(f"""#!/bin/sh
if [ "$1" = debug ] && [ ! -e "{count}" ]; then touch "{count}"; echo 'synthetic: offline' >&2; exit 1; fi
exec "{tmp_path}/ready-codex" "$@"
""")
    codex.chmod(0o755)


def test_setup_finishes_the_update_that_a_worker_home_stopped(tmp_path):
    """The update changed no project then. Setup repairs the home, so the second update changes each one."""
    home, setup = finished(tmp_path, engines="claude,codex")
    hub, second = tmp_path / "dev/product", second_project(tmp_path, home, setup)
    settings = drop_hook(second)
    offline_once(tmp_path, home)
    done = setup()
    assert "The update stopped at the worker homes: codex debug models failed: synthetic: offline\n" in done.stdout
    assert done.returncode == 0 and f"  {second}: updated\n" in done.stdout and "\nSetup is complete. " in done.stdout
    assert {"hooks", "statusLine"} <= json.loads(settings.read_text()).keys()


def test_the_update_shows_a_failed_model_list_command_of_a_home_that_it_repaired(tmp_path):
    """Issue #224, item 5. An old command guard starts the command, and the saved list of models is still right."""
    home, setup = finished(tmp_path, engines="claude,codex")
    guard, codex = home / ".codex-workers/rules/codex-guard.rules", tmp_path / "bin/codex"
    guard.write_text("# an older guard\n")
    codex.rename(tmp_path / "ready-codex")
    codex.write_text(f"""#!/bin/sh
[ "$1" = debug ] || exec "{tmp_path}/ready-codex" "$@"
echo 'synthetic: HTTP 401 for the model list'; echo 'synthetic: login expired' >&2; exit 7
""")
    codex.chmod(0o755)
    done = setup()
    assert ("\nThe Codex worker home is ready, but codex debug models failed: synthetic: login expired\n"
            "synthetic: HTTP 401 for the model list\nProjects:\n") in done.stdout
    assert done.returncode == 0 and guard.read_bytes() == (KIT / "hooks/codex-guard.rules").read_bytes()


@pytest.mark.parametrize("missing", ["hook", "hook and checkout"])
def test_setup_updates_the_first_project_before_its_check_when_a_worker_home_stopped_the_update(tmp_path, missing):
    """Issue #224, item 4. Only the update adds a hook to a registered project. Setup itself clones the checkout, and
    then it updates once more."""
    home, setup = finished(tmp_path, engines="claude,codex")
    hub = tmp_path / "dev/product"
    settings = drop_hook(hub)
    if missing != "hook":
        shutil.rmtree(hub / "product")
    offline_once(tmp_path, home)
    done = setup()
    stopped, checklist = done.stdout.split("agent-kit setup\n")
    assert "The update stopped at the worker homes: " in stopped
    assert checklist.index("Projects:") < checklist.index(project_label(hub)) and f"  {hub}: " in checklist
    assert checklist.count("Projects:") == (1 if missing == "hook" else 2)
    assert done.returncode == 0 and set(panel(done).values()) == {"done"} and "\nSetup is complete. " in checklist
    assert {"hooks", "statusLine"} <= json.loads(settings.read_text()).keys() and (hub / "product/.git").is_dir()


def test_setup_says_why_the_update_after_a_repaired_worker_home_cannot_run(tmp_path):
    home, setup = finished(tmp_path, engines="claude,codex")
    hub = tmp_path / "dev/product"
    before = drop_hook(hub).read_bytes()
    offline_once(tmp_path, home)
    (tmp_path / "bin/ps").write_text(  # the work begins when the first update has ended
        f"#!/bin/sh\n[ ! -e {tmp_path}/failed-once ] || echo '7 1 claude -p --name {hub}/product-wt/12-add-users'\n")
    done = setup()
    assert done.returncode == 1 and next_step(done) == (
        f"fix {project_label(hub)}:\n  The update changed nothing: kit work runs now in {hub}. "
        "Try again later, when it has ended")
    assert (hub / ".claude/settings.json").read_bytes() == before


def test_setup_clones_no_checkout_when_its_second_update_waits_for_kit_work(tmp_path):
    """Issue #232, item 3. The first update stopped at a worker home, which setup repaired. The checkout is gone, and
    only the update could have changed the project."""
    home, setup = finished(tmp_path, engines="claude,codex")
    hub = tmp_path / "dev/product"
    drop_hook(hub)
    shutil.rmtree(hub / "product")
    offline_once(tmp_path, home)
    (tmp_path / "bin/ps").write_text(  # the work begins when the first update has ended
        f"#!/bin/sh\n[ ! -e {tmp_path}/failed-once ] || echo '7 1 claude -p --name {hub}/product-wt/12-add-users'\n")
    before, count = snapshot(hub), len(calls(tmp_path))
    waiting = setup()
    assert waiting.returncode == 1 and state_of(waiting, "Codex worker home") == "done"
    assert next_step(waiting) == (f"fix {project_label(hub)}:\n  The update changed nothing: kit work runs now in "
                                  f"{hub}. Try again later, when it has ended")
    assert snapshot(hub) == before and not any(cmd[:2] == ["repo", "clone"] for cmd in calls(tmp_path)[count:])
    (tmp_path / "bin/ps").write_text("#!/bin/sh\n")
    assert setup().returncode == 0 and (hub / "product/.git").is_dir()


def test_setup_does_not_update_again_while_an_earlier_step_waits_for_the_user(tmp_path):
    home, setup = finished(tmp_path, engines="claude,codex")
    drop_hook(tmp_path / "dev/product")
    offline_once(tmp_path, home)
    link = home / ".claude/skills/new-project"
    link.unlink()
    link.mkdir()
    done = setup()
    assert done.returncode == 1 and next_step(done).startswith("fix /new-project, ")
    assert state_of(done, "Codex worker home") == "done" and done.stdout.count("Projects:") == 1


def test_setup_is_not_complete_when_its_second_update_cannot_run(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    shutil.rmtree(hub / "product")
    (tmp_path / "bin/ps").write_text(  # the work begins when setup has cloned the checkout
        f"#!/bin/sh\n[ ! -d {hub}/product ] || echo '7 1 claude -p --name {hub}/product-wt/12-add-users'\n")
    done = setup()
    assert done.returncode == 1 and "Setup is complete" not in done.stdout and (hub / "product/.git").is_dir()
    assert next_step(done) == ("fix update of every project:\n  The update changed nothing: kit work runs now in "
                               f"{hub}. Try again later, when it has ended")


def test_setup_clones_no_checkout_of_a_project_of_another_kit(tmp_path):
    home, setup = finished(tmp_path)
    hub = tmp_path / "dev/product"
    config = hub / "hub.toml"
    config.write_text(config.read_text().replace(str(home / ".agent-kit/agent-kit"), "/another/kit"))
    shutil.rmtree(hub / "product")
    before, count = snapshot(hub), len(calls(tmp_path))
    done = setup()
    assert done.returncode == 1 and next_step(done) == (
        f"fix {project_label(hub)}:\n  {config} names another kit, /another/kit. Setup changes nothing in that project")
    assert snapshot(hub) == before
    assert not any(cmd[:2] == ["repo", "clone"] for cmd in calls(tmp_path)[count:])


@pytest.mark.parametrize("other", ["old", "needs the user"])
def test_setup_that_clones_a_deleted_kit_again_updates_and_checks_the_projects(tmp_path, other):
    home, setup = finished(tmp_path)
    kit, hub = home / ".agent-kit/agent-kit", tmp_path / "dev/product"
    second = second_project(tmp_path, home, setup)
    settings = drop_hook(second)
    if other != "old":
        own_status_line(second)
    shutil.rmtree(kit)
    done = setup()
    assert (kit / ".git").is_dir() and done.stdout.count("Projects:") == 1
    assert f"  {hub}: already up to date\n" in done.stdout and "hooks" in json.loads(settings.read_text())
    if other == "old":
        assert done.returncode == 0 and f"  {second}: updated\n" in done.stdout
        assert "\nSetup is complete. " in done.stdout
    else:
        assert done.returncode == 1 and f"  {second}: needs you: small kit map " in done.stdout
        assert panel(done)["update of every project"] == "missing" and "Setup is complete" not in done.stdout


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
    assert panel(done)["update of every project"] == "missing" and next_step(done).startswith("fix ")
    assert done.stdout.count("Projects:") == 1  # setup repaired nothing, so a second update would say the same


def test_setup_does_not_create_a_deleted_first_project_again(tmp_path):
    """A new hub gets the Codex command rules, so the user decides first."""
    home, setup = finished(tmp_path)
    hub, registry = tmp_path / "dev/product", home / ".agent-kit/hubs.toml"
    second_project(tmp_path, home, setup)
    shutil.rmtree(hub)
    for _ in range(2):
        done = setup()
        assert done.returncode == 1 and not hub.exists() and f"  {hub}: needs you: its folder is gone. " in done.stdout
        assert next_step(done).startswith(f"fix {project_label(hub)}:\n  {hub} is gone. "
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
    waiting, label = setup(), f"kit checkout {kit}, the one copy of the kit on this Mac"
    assert waiting.returncode == 1 and panel(waiting) == {label: "missing"}
    assert next_step(waiting) == (f"fix {label}:\n  The update changed nothing: kit work runs now in {hub}. "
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
    setup()
    assert say_yes(setup).returncode == 0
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
    assert next_step(done).startswith(f"you run: CLAUDE_CONFIG_DIR={home / '.claude-workers'} claude auth login\n")
