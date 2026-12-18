import datetime as dt
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest

import run_workers
import setup_claude_home
import setup_codex_home as setup

CODEX_VERSION = "0.9.1"
# File order is not priority order, and the hidden model has the best priority of all.
TEST_MODELS = [
    {"slug": "test-older", "visibility": "list", "priority": 3},
    {"slug": "test-hidden", "visibility": "hide", "priority": 0},
    {"slug": "test-model", "visibility": "list", "priority": 2},
]
NEXT_MODEL = {"slug": "test-next", "visibility": "list", "priority": 1}  # a model that ships after setup


def write_models_cache(home, models=TEST_MODELS, version=CODEX_VERSION):
    """Write the model cache that Codex keeps in its home."""
    (home / "models_cache.json").write_text(json.dumps(
        {"fetched_at": "2026-12-17T02:22:00Z", "etag": None, "client_version": version, "models": models}))


def refresh_command(home):
    return f"CODEX_HOME={shlex.quote(str(home))} codex debug models >/dev/null"


def write_toml(path, config):
    path.write_text("".join(setup.toml_lines(config)))


def no_git_settings(folder="/", env=None, deadline=math.inf):
    """git's settings as test homes read them: none. A developer's own settings, such as a credential helper that
    readiness refuses, then never break a test. A test that needs git's settings arranges them itself."""
    return []


REAL_GIT_CONFIG = setup_claude_home.git_config
REAL_GIT = shutil.which("git")
# The variables with which a machine gives git more settings, or git and gh other folders of logins. The Claude home's
# settings deny the stores that git's settings name and the folders of XDG_CONFIG_HOME and GH_CONFIG_DIR, and refuse a
# folder that a Read rule cannot name as it is.
MACHINE_SETTINGS = ("XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
                    "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
# And those with which a machine makes git use another repository than the folder's own, such as GIT_DIR, GIT_WORK_TREE
# and GIT_COMMON_DIR in a git hook's environment: git then reads that repository's settings, and the tests' git init
# and git remote change it. git lists them, with some of those above.
MACHINE_SETTINGS += tuple(key for key in subprocess.run([REAL_GIT, "rev-parse", "--local-env-vars"],
                                                        capture_output=True, text=True, check=True).stdout.split()
                          if key not in MACHINE_SETTINGS)


def isolate_machine_settings(directory, monkeypatch):
    """Give the Claude home's settings, and the repositories that a test makes, the environment of the test homes in
    directory, without the machine's settings.

    HOME is a folder in directory that holds no git settings, the MACHINE_SETTINGS variables are unset, so git uses the
    repository of the folder that it runs in, and git reads no system file. The kit reads no git settings in this
    process either. A test that needs one of them sets it itself. Fixtures that make repositories before a ready home
    exists, such as runner_hubs, call it first, so that all of a test's repositories get the same settings.
    """
    monkeypatch.setenv("HOME", str(directory / "test home"))
    for key in MACHINE_SETTINGS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(setup_claude_home, "git_config", no_git_settings)


def write_test_stack(directory, default="codex"):
    """Write a stack with ready Codex and Claude worker homes. Return the Codex home.

    The Claude home's settings come from the environment that use_test_stack() gives readiness
    (isolate_machine_settings()). The Codex home's profiles deny the stores of the test's own environment: Codex
    readiness also accepts them in that environment, which names fewer, and a test that starts the kit without
    use_test_stack() checks the Codex home in its own.
    """
    home = directory / "worker home"
    home.mkdir()
    (home / "auth.json").touch()
    write_models_cache(home)
    claude = directory / "claude worker home"
    (claude / "rules").mkdir(parents=True)
    (claude / setup_claude_home.RULE).write_bytes(setup_claude_home.TEMPLATE.read_bytes())
    jobs = {"codex": "build", "claude": "build-option"} if default == "codex" else {
        "codex": "build-option", "claude": "build"}
    stack = directory / "stack.toml"
    stack.write_text(f'''worker_codex_home = "{home}"
worker_claude_home = "{claude}"
claude_max_workers = 2
[[row]]
job = "{jobs['codex']}"
tool = "codex"
kind = "cli"
version = "{CODEX_VERSION}"
model = "latest"
model_reasoning_effort = "high"
[[row]]
job = "{jobs['claude']}"
tool = "claude-code"
kind = "cli"
model = "opus"
effort = "xhigh"
[[row]]
tool = "pstack"
kind = "plugin"
version = "1.2.3"
source = "https://example.org/cursor-plugins.git"
marketplace_ref = "{'a' * 40}"
''')
    with pytest.MonkeyPatch.context() as patch:
        isolate_machine_settings(directory, patch)
        policy = setup_claude_home.policy(tomllib.loads(stack.read_text()))
    (claude / "settings.json").write_text(json.dumps(policy))
    write_toml(home / "config.toml", {"model": "test-model", "model_reasoning_effort": "high"}
               | setup.worker_permissions(tomllib.loads(stack.read_text()), home))
    return home


# Flags and config keys that make Codex ignore every permission profile and use its older sandbox.
SANDBOX_FLAGS = ("-s", "--sandbox", "--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--yolo")
SANDBOX_KEYS = ("sandbox_mode", "sandbox_workspace_write", "permission_profile")


def selected_profile(cmd):
    """The permission profile that a Codex command selects with -c default_permissions.

    Fail when the command also passes a flag or a key that makes Codex ignore the profile.
    """
    assert not [arg for arg in cmd if arg.split("=")[0] in SANDBOX_FLAGS or arg.startswith("-s")], cmd
    config = {}
    for flag, value in zip(cmd, cmd[1:]):
        if flag == "-c":
            config |= tomllib.loads(value)
    assert config.keys().isdisjoint(SANDBOX_KEYS), config
    return config["default_permissions"]


def use_test_stack(directory, monkeypatch):
    """Point both setup modules at the test stack. Fake each CLI's view of a ready home.

    The kit, and the kit's commands that the test starts, such as new_hub.py --check, get the environment in which
    write_test_stack() wrote the homes: no settings of the machine's (isolate_machine_settings()).
    """
    codex_home, claude_home = directory / "worker home", directory / "claude worker home"
    monkeypatch.setattr(setup, "STACK_PATH", directory / "stack.toml")
    isolate_machine_settings(directory, monkeypatch)
    # The kit also reads git's settings as a worker run's git does, which keeps PATH but not GIT_CONFIG_NOSYSTEM. A git
    # first on PATH that skips the system file keeps it out of those reads too, in the commands that a test starts.
    tools = directory / "test bin"
    tools.mkdir(exist_ok=True)
    (tools / "git").write_text(f'#!/bin/sh\nGIT_CONFIG_NOSYSTEM=1 exec {shlex.quote(REAL_GIT)} "$@"\n')
    (tools / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")

    def plugins(home, *args, deadline=math.inf):
        assert home == codex_home and args == ("list", "--marketplace", "cursor-plugins")
        return {"installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": "1.2.3"}]}
    monkeypatch.setattr(setup, "codex_plugin", plugins)

    def claude(home, *args, check=True, deadline=math.inf):
        assert home == claude_home
        if args == ("auth", "status", "--json"):
            return json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
        assert args == ("plugin", "list", "--json")
        return json.dumps([{"id": setup.PSTACK, "version": "1.2.3", "enabled": True},
                           {"id": "cc-plugin-verbs@builtin", "version": "unknown", "enabled": True}])
    monkeypatch.setattr(setup_claude_home, "claude_cli", claude)
    monkeypatch.setattr(setup_claude_home, "SLOT_POLL_S", 0.01)


@pytest.fixture
def ready_worker_home(tmp_path_factory, monkeypatch):
    directory = tmp_path_factory.mktemp("kit")
    home = write_test_stack(directory)
    use_test_stack(directory, monkeypatch)
    return home


DEVELOPER_SETTINGS = ["GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_DIR",
                      "HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR"]
SYNTHETIC_HEADER = "AUTHORIZATION: basic c3ludGhldGljOnRva2Vu"


def developer_settings(kind, folder, monkeypatch):
    """Give the environment one kind of setting that a developer's machine can have, with synthetic values in folder.

    Return the git setting that it adds, as (key, value): a store that the test homes do not deny, or an extra header
    in a file, which readiness refuses. GIT_DIR adds the store in the settings of a repository that it selects in
    every folder, as a git hook's environment can. HOME, XDG_CONFIG_HOME and GH_CONFIG_DIR also name a folder that a
    Read rule cannot name as it is.
    """
    folder.mkdir(parents=True, exist_ok=True)
    setting = ("credential.helper", f"store --file {folder / 'credentials'}")
    if kind == "GIT_CONFIG_COUNT":
        for key, value in {kind: "1", "GIT_CONFIG_KEY_0": setting[0], "GIT_CONFIG_VALUE_0": setting[1]}.items():
            monkeypatch.setenv(key, value)
    elif kind == "GIT_CONFIG_PARAMETERS":
        monkeypatch.setenv(kind, "'{}'='{}'".format(*setting))
    elif kind in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        subprocess.run(["git", "config", "--file", str(folder / "gitconfig"), *setting], check=True)
        monkeypatch.setenv(kind, str(folder / "gitconfig"))
        if kind == "GIT_CONFIG_SYSTEM":
            monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    elif kind == "GIT_DIR":
        subprocess.run(["git", "init", "-q", "--bare", str(folder / "repository.git")], check=True)
        subprocess.run(["git", "config", "--file", str(folder / "repository.git/config"), *setting], check=True)
        monkeypatch.setenv(kind, str(folder / "repository.git"))
    elif kind == "HOME":
        setting = ("http.extraheader", SYNTHETIC_HEADER)
        (folder / "home[1]").mkdir()
        subprocess.run(["git", "config", "--file", str(folder / "home[1]/.gitconfig"), *setting], check=True)
        monkeypatch.setenv(kind, str(folder / "home[1]"))
    elif kind == "XDG_CONFIG_HOME":
        (folder / "config[1]/git").mkdir(parents=True)
        subprocess.run(["git", "config", "--file", str(folder / "config[1]/git/config"), *setting], check=True)
        monkeypatch.setenv(kind, str(folder / "config[1]"))
    else:
        assert kind == "GH_CONFIG_DIR"
        setting = None
        monkeypatch.setenv(kind, str(folder / "gh[1]"))
    return setting


# A new interpreter's check of the Claude home's files, which reads git's settings itself, as new_hub.py --check does.
CHECK_IN_A_NEW_INTERPRETER = """import sys, tomllib
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import setup_claude_home
stack = tomllib.loads(Path(sys.argv[2]).read_text())
try:
    print(setup_claude_home.check_files(setup_claude_home.worker_home(stack), stack))
except ValueError as exc:
    print(exc)
"""


@pytest.mark.parametrize("default", ["codex", "claude"])
@pytest.mark.parametrize("kind", DEVELOPER_SETTINGS)
def test_test_homes_never_read_the_machines_git_settings(tmp_path, monkeypatch, default, kind):
    """A developer's machine can give git a setting that readiness refuses, or a store that the test homes do not deny,
    in its own files or a repository that it selects, and give git and gh a folder that a Read rule cannot name as it
    is. The homes that write_test_stack() writes for ready_worker_home, ready_claude_home and the launcher, hub and
    autopilot tests must still be ready, both in the test and in a new interpreter that it starts, as hub tests start
    new_hub.py --check."""
    isolate_machine_settings(tmp_path / "machine", monkeypatch)  # so the setting below is the only one
    setting = developer_settings(kind, tmp_path / "developer", monkeypatch)
    if setting:
        assert setting in [(key, value) for _, key, value in REAL_GIT_CONFIG()]
    if kind in ("HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR"):
        with pytest.raises(ValueError, match=re.escape("a Read rule cannot name")):
            setup_claude_home.read_denies({})
    home = write_test_stack(tmp_path, default)
    use_test_stack(tmp_path, monkeypatch)
    assert setup.require_ready_home() == home
    assert setup_claude_home.require_ready_home() == tmp_path / "claude worker home"
    # A worker run's git keeps PATH but not GIT_CONFIG_NOSYSTEM. Neither it nor the launcher's reads the system file.
    assert REAL_GIT_CONFIG() == REAL_GIT_CONFIG(env=setup_claude_home.passed_environ()) == []
    checked = subprocess.run([sys.executable, "-c", CHECK_IN_A_NEW_INTERPRETER, str(Path(setup.__file__).parent),
                              str(tmp_path / "stack.toml")], capture_output=True, text=True, check=True)
    assert checked.stdout == "[]\n", checked.stdout + checked.stderr


def break_worker_home(home, fault, monkeypatch):
    if fault in ("auth.json", "models_cache.json"):
        (home / fault).unlink()
    elif fault == "pstack":
        monkeypatch.setattr(setup, "codex_plugin", lambda *args, **kw: {
            "installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": "1.2.30"}]})
    else:
        path = home / "config.toml"
        write_toml(path, tomllib.loads(path.read_text()) | {fault: "wrong"})


def test_shipped_worker_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    assert stack["worker_codex_home"] == "~/.codex-workers"
    assert setup.worker_home() == tmp_path / ".codex-workers"
    codex = setup.engine_row(stack, "codex")
    assert (codex["job"], codex["model"], codex["model_reasoning_effort"]) == ("build-option", "latest", "xhigh")


def test_latest_is_the_listed_model_with_the_best_priority(tmp_path):
    write_models_cache(tmp_path)
    assert setup.newest_model(tmp_path, CODEX_VERSION) == "test-model"
    write_models_cache(tmp_path, [*TEST_MODELS, NEXT_MODEL])
    assert setup.newest_model(tmp_path, CODEX_VERSION) == "test-next"
    write_models_cache(tmp_path, [*TEST_MODELS, NEXT_MODEL | {"visibility": "hide"}])
    assert setup.newest_model(tmp_path, CODEX_VERSION) == "test-model"


def cache_without(**faults):
    return json.dumps({"client_version": CODEX_VERSION, "models": TEST_MODELS} | faults)


@pytest.mark.parametrize(("cache", "problem"), [
    (None, "models_cache.json is missing"),
    ("{", "cannot read"),
    (cache_without(client_version="0.9.0"), f"client_version '0.9.0', but stack.toml pins Codex {CODEX_VERSION}"),
    (json.dumps({"models": TEST_MODELS}), "client_version None"),
    (cache_without(models=[m for m in TEST_MODELS if m["visibility"] != "list"]), "lists no model"),
    (cache_without(models=[*TEST_MODELS, {"slug": "test-next", "visibility": "list"}]), "cannot read"),
    (cache_without(models=[*TEST_MODELS, NEXT_MODEL | {"slug": "next model"}]), "invalid model slug"),
])
def test_unusable_cache_names_no_model(tmp_path, cache, problem):
    """No silent fallback: a cache that cannot name the newest model refuses with its refresh command."""
    if cache is not None:
        (tmp_path / "models_cache.json").write_text(cache)
    (tmp_path / "auth.json").touch()
    with pytest.raises(ValueError) as error:
        setup.newest_model(tmp_path, CODEX_VERSION)
    message = str(error.value)
    assert problem in message and message.splitlines()[-1] == refresh_command(tmp_path)
    assert "codex login" not in message
    assert not any(model["slug"] in message for model in TEST_MODELS)


def configure_model(home, model):
    """Set or, for None, remove the model in the home's config.toml."""
    path = home / "config.toml"
    config = {k: v for k, v in tomllib.loads(path.read_text()).items() if k != "model"}
    write_toml(path, config | ({} if model is None else {"model": model}))


def test_readiness_accepts_an_older_listed_model(ready_worker_home):
    """Codex refreshes its model cache during runs, so a model release must not stop running work."""
    assert setup.require_ready_home() == ready_worker_home
    write_models_cache(ready_worker_home, [*TEST_MODELS, NEXT_MODEL])  # a model ships after setup
    assert setup.require_ready_home() == ready_worker_home
    assert setup.run_model() == "test-next"  # each launch still passes the newest
    configure_model(ready_worker_home, "test-older")
    assert setup.require_ready_home() == ready_worker_home


@pytest.mark.parametrize("model", [None, "test-hidden", "test-gone"])
def test_readiness_refuses_a_missing_or_unlisted_model(ready_worker_home, model):
    configure_model(ready_worker_home, model)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    configured = f"{model}, which is not listed" if model else "missing"
    assert f"model: newest listed test-model, configured in {ready_worker_home / 'config.toml'}: {configured}" in message
    assert "uv run python workers/setup_codex_home.py" in message


@pytest.mark.parametrize("fault", ["missing", "stale"])
def test_readiness_refuses_a_missing_or_stale_cache(ready_worker_home, fault):
    if fault == "missing":
        (ready_worker_home / "models_cache.json").unlink()
    else:
        write_models_cache(ready_worker_home, version="0.9.0")
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    assert "models_cache.json" in message and refresh_command(ready_worker_home) in message.splitlines()
    assert "uv run python workers/setup_codex_home.py" in message


def fake_install(monkeypatch, root, version="1.2.3"):
    """Fake the Codex plugin commands that setup runs. Return the calls."""
    manifest = root / "market/harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": version}))
    calls = []

    def codex_plugin(home, *args, deadline=math.inf):
        calls.append(args)
        if args[0] == "list":
            return {"installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": version}]}
        return {"installedRoot": str(root / "market"), "version": version}
    monkeypatch.setattr(setup, "codex_plugin", codex_plugin)
    return calls


@pytest.mark.parametrize("fault", ["login", "pstack", "config"])
def test_setup_ends_with_the_launch_readiness_check(ready_worker_home, monkeypatch, capsys, fault):
    """Setup reports a home that a launch would refuse, with the commands that fix it."""
    calls = fake_install(monkeypatch, ready_worker_home.parent)
    install = setup.codex_plugin
    config = ready_worker_home / "config.toml"
    if fault == "login":
        (ready_worker_home / "auth.json").unlink()
        problem = f"missing {ready_worker_home / 'auth.json'}"
    elif fault == "pstack":  # the plugin installs, and then the list shows it disabled
        def disabled(home, *args, deadline=math.inf):
            found = install(home, *args, deadline=deadline)
            return {"installed": [{**found["installed"][0], "enabled": False}]} if args[0] == "list" else found
        monkeypatch.setattr(setup, "codex_plugin", disabled)
        problem = "pstack: pinned 1.2.3, active in"
    else:  # a Codex command that setup runs after it writes the config turns the profiles off
        def rewrite(home, *args, deadline=math.inf):
            if args[0] == "add":
                config.write_text('sandbox_mode = "danger-full-access"\n' + config.read_text())
            return install(home, *args, deadline=deadline)
        monkeypatch.setattr(setup, "codex_plugin", rewrite)
        problem = "sandbox_mode: it makes Codex ignore"
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 1
    output = capsys.readouterr()
    lines = output.err.splitlines()
    assert lines[0].startswith("setup_codex_home: Worker Codex home is not ready: ") and problem in output.err
    assert lines[-2:] == [setup.setup_command(), setup.login_command(ready_worker_home)] and not output.out
    assert ("add", setup.PSTACK) in calls  # the check runs after the install
    with pytest.raises(setup.HomeNotReady, match=problem.split(":")[0]):
        setup.require_ready_home()


def test_setup_checks_the_home_of_the_stack_that_it_prepares(tmp_path, monkeypatch, capsys):
    """--stack can name another stack than the kit's, as in plugin setup's tests."""
    home = write_test_stack(tmp_path)
    fake_install(monkeypatch, tmp_path)
    monkeypatch.setattr(setup, "STACK_PATH", tmp_path / "missing.toml")
    assert setup.main(["--stack", str(tmp_path / "stack.toml")]) == 0
    assert capsys.readouterr().out == setup.login_command(home) + "\n"


def test_setup_writes_the_newest_listed_model(ready_worker_home, monkeypatch, capsys):
    calls = fake_install(monkeypatch, ready_worker_home.parent)
    write_models_cache(ready_worker_home, [*TEST_MODELS, NEXT_MODEL])
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0
    assert "codex login" in capsys.readouterr().out
    config = tomllib.loads((ready_worker_home / "config.toml").read_text())
    assert (config["model"], config["model_reasoning_effort"]) == ("test-next", "high")
    assert ("add", setup.PSTACK) in calls
    assert setup.require_ready_home() == ready_worker_home


@pytest.mark.parametrize("fault", ["missing", "stale"])
def test_setup_refuses_without_a_current_model_cache(ready_worker_home, monkeypatch, capsys, fault):
    calls = fake_install(monkeypatch, ready_worker_home.parent)
    config = ready_worker_home / "config.toml"
    before = config.read_text()
    if fault == "missing":
        (ready_worker_home / "models_cache.json").unlink()
    else:
        write_models_cache(ready_worker_home, [*TEST_MODELS, NEXT_MODEL], version="0.9.0")
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 1
    output = capsys.readouterr()
    assert output.err.splitlines()[-1] == refresh_command(ready_worker_home) and not output.out
    assert config.read_text() == before and not calls


def test_first_setup_asks_for_the_login_before_the_cache_refresh(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / "worker home"
    stack = tmp_path / "stack.toml"
    stack.write_text(f'''worker_codex_home = "{home}"
[[row]]
job = "build"
tool = "codex"
kind = "cli"
version = "{CODEX_VERSION}"
model = "latest"
model_reasoning_effort = "high"
[[row]]
tool = "pstack"
kind = "plugin"
source = "https://example.org/cursor-plugins.git"
marketplace_ref = "{'a' * 40}"
version = "1.2.3"
''')
    calls = fake_install(monkeypatch, tmp_path)
    assert setup.main(["--stack", str(stack)]) == 1
    lines = capsys.readouterr().err.splitlines()
    assert "models_cache.json is missing" in lines[0]
    assert lines[-2:] == [setup.login_command(home), refresh_command(home)]
    # Codex refuses a CODEX_HOME that does not exist, so setup creates the home before it refuses.
    assert home.is_dir() and not (home / "config.toml").exists() and not calls


@pytest.mark.parametrize("configured", ["~", "~/.codex", "~/.codex/workers"])
def test_rejects_expanded_path_overlapping_owner(tmp_path, monkeypatch, configured):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="must be separate from"):
        setup.worker_home({"worker_codex_home": configured})


@pytest.mark.parametrize(("key", "configured"), [
    ("worker_codex_home", "~/.claude"), ("worker_codex_home", "~/.claude/codex-workers"),
    ("worker_claude_home", "~/.codex"), ("worker_claude_home", "~/.codex/claude-workers"),
])
def test_worker_home_stays_out_of_the_other_personal_home(tmp_path, monkeypatch, key, configured):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = setup.worker_home if key == "worker_codex_home" else setup_claude_home.worker_home
    with pytest.raises(ValueError, match=f"{key} must be separate from"):
        home({key: configured})


@pytest.mark.parametrize(("codex", "claude"), [
    ("~/workers", "~/workers"), ("~/workers", "~/workers/claude"), ("~/workers/codex", "~/workers"),
])
def test_worker_homes_stay_apart(tmp_path, monkeypatch, codex, claude):
    monkeypatch.setenv("HOME", str(tmp_path))
    stack = {"worker_codex_home": codex, "worker_claude_home": claude}
    for key, home in (("worker_codex_home", setup.worker_home), ("worker_claude_home", setup_claude_home.worker_home)):
        with pytest.raises(ValueError, match=f"{key} must be separate from"):
            home(stack)


def test_fast_tier_in_the_worker_config_is_refused(ready_worker_home):
    config = ready_worker_home / "config.toml"
    config.write_text('service_tier = "fast"\n' + config.read_text())
    with pytest.raises(setup.HomeNotReady, match="service_tier"):
        setup.require_ready_home()


CREDENTIAL_STORES = ["~/.ssh", "~/.config/gh", "~/Library/Keychains", "~/.claude", "~/.codex",
                     "~/.git-credentials", "~/.config/git/credentials", "~/.netrc", "~/.claude.json"]


def test_worker_and_review_profiles_deny_the_credential_stores(tmp_path, monkeypatch):
    """Codex's older sandbox reads every file. The worker profile keeps the writes and network of -s workspace-write,
    and the review profile the reads of -s read-only, both without the stores."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh config"))
    # Of the stores that the variables name, the profile denies those that exist.
    (tmp_path / "xdg/git").mkdir(parents=True)
    (tmp_path / "xdg/git/credentials").touch()
    (tmp_path / "gh config").mkdir()
    codex, claude = tmp_path / ".codex-workers", tmp_path / ".claude-workers"
    stack = {"worker_codex_home": str(codex), "worker_claude_home": str(claude)}
    settings = setup.worker_permissions(stack, setup.worker_home(stack))
    assert settings["default_permissions"] == setup.PROFILE == "agent-kit-worker"
    assert set(settings) == {"default_permissions", "permissions"}
    assert set(settings["permissions"]) == {setup.PROFILE, setup.REVIEW_PROFILE} == {
        "agent-kit-worker", "agent-kit-reviewer"}
    worker, review = (settings["permissions"][name] for name in (setup.PROFILE, setup.REVIEW_PROFILE))
    assert worker["extends"] == ":workspace" and worker["network"] == {"enabled": True}
    assert review["extends"] == ":read-only" and review["network"] == {"enabled": False}
    stores = {*CREDENTIAL_STORES, f"{tmp_path}/xdg/git/credentials", f"{tmp_path}/gh config",
              str(claude), f"{codex}/auth.json"}
    for profile in (worker, review):
        assert {path for path, access in profile["filesystem"].items() if access == "deny"} == stores
    # The older workspace-write sandbox keeps these read-only in each writable root. A review writes nothing.
    assert worker["filesystem"][":workspace_roots"] == {
        ".git": "read", ".agents": "read", ".codex": "read", ".aws": "read"}
    assert set(review["filesystem"]) == stores


def test_codex_workers_cannot_read_what_claude_workers_cannot(tmp_path, monkeypatch):
    """Both engines deny the same stores. Codex runs keep reading their own home, which holds pstack."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # Claude denies a GH_CONFIG_DIR that does not exist yet. Codex denies only one that exists.
    monkeypatch.delenv("GH_CONFIG_DIR", raising=False)
    (tmp_path / "xdg/gh").mkdir(parents=True)
    (tmp_path / "xdg/git").mkdir()
    (tmp_path / "xdg/git/credentials").touch()
    codex, claude = tmp_path / ".codex-workers", tmp_path / ".claude-workers"
    stack = {"worker_codex_home": str(codex), "worker_claude_home": str(claude)}
    # The stores that git's settings name are the Claude home's alone, so the machine's settings stay out.
    monkeypatch.setattr(setup_claude_home, "git_config", no_git_settings)
    # A Claude rule is Read(<path>) or Read(<folder>/**). A leading // marks an absolute path.
    claude_denied = {rule[len("Read("):-1].removesuffix("/**").replace("//", "/", 1)
                     for rule in setup_claude_home.read_denies(stack)}
    for profile in setup.worker_permissions(stack, codex)["permissions"].values():
        assert claude_denied - {str(codex)} <= profile["filesystem"].keys()


@pytest.mark.parametrize("fault", [
    "missing profile", "other profile", "readable store", "sandbox_mode", "environment",
    "missing review profile", "writable review", "review readable store", "review network"])
def test_readiness_refuses_a_home_without_the_worker_and_review_profiles(ready_worker_home, monkeypatch, fault):
    path = ready_worker_home / "config.toml"
    config = tomllib.loads(path.read_text())
    profile = config["permissions"][setup.PROFILE]
    review = config["permissions"][setup.REVIEW_PROFILE]
    if fault == "missing profile":
        del config["default_permissions"], config["permissions"]
    elif fault == "other profile":
        config["default_permissions"] = ":workspace"
    elif fault == "readable store":
        profile["filesystem"]["~/.ssh"] = "read"
    elif fault == "sandbox_mode":
        config["sandbox_mode"] = "workspace-write"
    elif fault == "environment":  # gh now keeps its store under another config folder
        (ready_worker_home.parent / "other config/gh").mkdir(parents=True)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(ready_worker_home.parent / "other config"))
    elif fault == "missing review profile":
        del config["permissions"][setup.REVIEW_PROFILE]
    elif fault == "writable review":
        review["extends"] = ":workspace"
    elif fault == "review readable store":
        del review["filesystem"]["~/Library/Keychains"]
    else:
        review["network"]["enabled"] = True
    write_toml(path, config)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    key = {"missing profile": "default_permissions", "other profile": "default_permissions"}.get(
        fault, fault if fault.startswith("sandbox") else "permissions")
    profile = setup.REVIEW_PROFILE if "review" in fault else setup.PROFILE
    assert f"{key}: " in message and profile in message
    assert "uv run python workers/setup_codex_home.py" in message


def test_readiness_accepts_a_deny_that_setup_no_longer_writes(ready_worker_home, monkeypatch):
    """A store that the environment no longer names stays denied until setup runs again."""
    store = ready_worker_home.parent / "gh config"
    store.mkdir()
    monkeypatch.setenv("GH_CONFIG_DIR", str(store))
    with pytest.raises(setup.HomeNotReady, match="permissions: "):
        setup.require_ready_home()
    path = ready_worker_home / "config.toml"
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    write_toml(path, tomllib.loads(path.read_text()) | setup.worker_permissions(stack, ready_worker_home))
    assert setup.require_ready_home() == ready_worker_home
    monkeypatch.delenv("GH_CONFIG_DIR")
    assert setup.require_ready_home() == ready_worker_home


def test_setup_writes_the_profiles_and_keeps_other_tables(ready_worker_home, monkeypatch, capsys):
    fake_install(monkeypatch, ready_worker_home.parent)
    config = ready_worker_home / "config.toml"
    config.write_text('sandbox_mode = "workspace-write"\nnote = """\n[permissions.fake]\n"""\n'
                      'permissions.agent-kit-worker.extends = ":read-only"\n'
                      '[sandbox_workspace_write]\nnetwork_access = true\n'
                      '[permissions.agent-kit-worker.filesystem]\n"~/.ssh" = "read"\n'
                      '[permissions.agent-kit-reviewer]\nextends = ":workspace"\n'
                      '[permissions.other]\nextends = ":workspace"\n'
                      '[projects."/work/app"]\ntrust_level = "untrusted"\n')
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0
    capsys.readouterr()
    values = tomllib.loads(config.read_text())
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    assert {key: values[key] for key in ("default_permissions", "permissions")} == setup.worker_permissions(
        stack, ready_worker_home)
    assert "sandbox_mode" not in values and values["sandbox_workspace_write"] == {"network_access": True}
    assert values["note"] == "[permissions.fake]\n"
    assert values["projects"] == {"/work/app": {"trust_level": "untrusted"}}
    assert setup.require_ready_home() == ready_worker_home
    written = config.read_text()
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0 and config.read_text() == written


def test_readiness_refuses_a_profile_that_setup_does_not_write(ready_worker_home):
    path = ready_worker_home / "config.toml"
    config = tomllib.loads(path.read_text())
    config["permissions"]["other"] = {"extends": ":danger-full-access"}
    write_toml(path, config)
    with pytest.raises(setup.HomeNotReady, match="permissions: .*other"):
        setup.require_ready_home()


@pytest.mark.parametrize("form", ["table", "dotted keys"])
def test_setup_keeps_the_legacy_sandbox_settings(ready_worker_home, monkeypatch, capsys, form):
    """Only the older sandbox reads these settings, and no kit run selects it. They still restrict a run that
    selects it, so they survive setup."""
    fake_install(monkeypatch, ready_worker_home.parent)
    config = ready_worker_home / "config.toml"
    legacy = {"exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}
    if form == "table":
        config.write_text(config.read_text() + "".join(setup.toml_lines({"sandbox_workspace_write": legacy})))
    else:
        config.write_text("".join(f"sandbox_workspace_write.{key} = true\n" for key in legacy) + config.read_text())
    assert setup.require_ready_home() == ready_worker_home
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0
    capsys.readouterr()
    assert tomllib.loads(config.read_text())["sandbox_workspace_write"] == legacy
    assert setup.require_ready_home() == ready_worker_home


@pytest.mark.parametrize("last", ['[plugins."pstack@cursor-plugins"]\nenabled = true', "# owner note"])
def test_setup_starts_its_tables_on_a_new_line(ready_worker_home, monkeypatch, capsys, last):
    """A valid config.toml can end without a newline. The tables that setup appends must not join its last line."""
    fake_install(monkeypatch, ready_worker_home.parent)
    config = ready_worker_home / "config.toml"
    config.write_text(f'model = "test-model"\n{last}')
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0
    capsys.readouterr()
    values = tomllib.loads(config.read_text())
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    assert {key: values[key] for key in ("default_permissions", "permissions")} == setup.worker_permissions(
        stack, ready_worker_home)
    assert values.get("plugins") == ({setup.PSTACK: {"enabled": True}} if last.startswith("[") else None)
    assert last in config.read_text() and setup.require_ready_home() == ready_worker_home


# The warning that setup wrote while the launcher passed -s workspace-write, which made Codex ignore the profile.
EXPOSURE = ("The sandbox of this Codex run lets commands read credential stores and look up macOS keychain items. "
            "Never read, list, copy or print ~/.ssh. Never look up keychain items or stored credentials.")


def test_setup_removes_the_exposure_warning_and_readiness_refuses_it(ready_worker_home, monkeypatch, capsys):
    """Workers run under the profile, which denies the stores, so the warning is wrong. Every worker run would
    get it as a developer message, and workers take their instructions from the brief."""
    path = ready_worker_home / "config.toml"
    write_toml(path, tomllib.loads(path.read_text()) | {"developer_instructions": EXPOSURE})
    with pytest.raises(setup.HomeNotReady, match="developer_instructions: ") as error:
        setup.require_ready_home()
    assert "uv run python workers/setup_codex_home.py" in str(error.value)
    fake_install(monkeypatch, ready_worker_home.parent)
    assert setup.main(["--stack", str(setup.STACK_PATH)]) == 0
    capsys.readouterr()
    assert "developer_instructions" not in tomllib.loads(path.read_text())
    assert setup.require_ready_home() == ready_worker_home


def test_codex_workers_select_the_worker_profile_without_a_sandbox_flag(ready_worker_home):
    """-s/--sandbox or a sandbox_mode makes Codex ignore every permission profile and read every file."""
    for fast in (False, True):
        cmd = run_workers.codex_cmd(Path("/work/tree"), Path("/work/logs/1.result.md"), "/uv/cache", fast=fast)
        assert selected_profile(cmd) == setup.PROFILE
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    assert "developer_instructions" not in setup.worker_permissions(stack, ready_worker_home)


@pytest.mark.parametrize("cmd", [
    ["codex", "exec", "-s", "workspace-write", "-c", 'default_permissions="agent-kit-worker"'],
    ["codex", "exec", "--sandbox=read-only", "-c", 'default_permissions="agent-kit-worker"'],
    ["codex", "exec", "-sread-only", "-c", 'default_permissions="agent-kit-worker"'],
    ["codex", "exec", "-c", "sandbox_workspace_write.network_access=true", "-c", 'default_permissions="x"'],
    ["codex", "exec", "-c", 'sandbox_mode="workspace-write"', "-c", 'default_permissions="agent-kit-worker"'],
    ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox"],
], ids=["-s", "--sandbox=", "-s attached", "legacy table", "sandbox_mode", "bypass"])
def test_profile_check_catches_every_sandbox_override(cmd):
    with pytest.raises(AssertionError):
        selected_profile(cmd)


def configure_home(home, key, value):
    """Set a top-level key of the worker home's config.toml, or remove it for None."""
    path = home / "config.toml"
    config = tomllib.loads(path.read_text())
    config[key] = value
    write_toml(path, {k: v for k, v in config.items() if v is not None})


def trust(home, folder, level="trusted"):
    """Record the worker home's trust in folder, as Codex does when someone trusts a project in that home. A level of
    None removes the entry."""
    projects = tomllib.loads((home / "config.toml").read_text()).get("projects", {})
    projects[str(folder)] = {"trust_level": level}
    configure_home(home, "projects", {k: v for k, v in projects.items() if v["trust_level"] is not None})


def codex_config_in(folder, text):
    """Give folder a .codex/config.toml with text, as a checkout's own Codex settings."""
    (folder / ".codex").mkdir(parents=True, exist_ok=True)
    (folder / ".codex/config.toml").write_text(text)
    return folder / ".codex/config.toml"


def test_codex_runs_check_the_checkout_through_the_folder_hook():
    """Launches, fix rounds and reviews call the engine's folder_ready hook before each Codex run. It checks the home
    of the run slot that the caller holds."""
    assert run_workers.ENGINES["codex"].folder_ready is run_workers.codex_folder_ready


# A value that no refusal may print.
SYNTHETIC = "synthetic-value-4f1c"


@pytest.mark.parametrize(("text", "key"), [
    (f'sandbox_mode = "danger-full-access"\nmodel = "{SYNTHETIC}"\n', "sandbox_mode"),
    (f'profile = "{SYNTHETIC}"\n', "profile"),
    (f'[profiles.quick]\nsandbox_mode = "danger-full-access"\nmodel = "{SYNTHETIC}"\n', "profiles.quick.sandbox_mode"),
    # A key that is not bare is quoted, so it cannot add a line to the message.
    ('[profiles."quick\\nrun"]\nsandbox_mode = "workspace-write"\n', 'profiles."quick\\nrun".sandbox_mode'),
    (f'[permissions.agent-kit-worker.filesystem]\n"~/.ssh" = "read"\n"{SYNTHETIC}" = "write"\n',
     "permissions.agent-kit-worker"),
    (f'permissions.agent-kit-reviewer.extends = ":workspace"\nnote = "{SYNTHETIC}"\n', "permissions.agent-kit-reviewer"),
    # TOML 1.1, which Codex reads: an \xHH escape in a key, and an inline table over lines with trailing commas.
    (f'"sandbox\\x5fmode" = "danger-full-access"\nmodel = "{SYNTHETIC}"\n', "sandbox_mode"),
    (f'profiles = {{\n  quick = {{ sandbox_mode = "workspace-write", }}, # {SYNTHETIC}\n}}\n',
     "profiles.quick.sandbox_mode"),
], ids=["sandbox_mode", "profile", "profile sandbox_mode", "quoted profile", "worker profile", "review profile",
        "TOML 1.1 escaped key", "TOML 1.1 inline profile"])
def test_a_trusted_checkout_whose_codex_config_bypasses_the_profiles_is_refused(ready_worker_home, tmp_path, text,
                                                                                 key):
    """Codex loads a trusted checkout's .codex/config.toml. Its sandbox_mode, or that of the config profile it selects,
    makes Codex ignore every permission profile and read every file, and -c default_permissions does not outrank it.
    A definition of the kit's profiles there would change them. The message names the file and the key, no value."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    config = codex_config_in(checkout, text)
    assert setup.require_profiles_apply(checkout) is None  # the home trusts no checkout yet
    trust(ready_worker_home, checkout)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_profiles_apply(checkout)
    message = str(error.value)
    assert str(config) in message and str(ready_worker_home / "config.toml") in message
    assert f"\n{key}: " in message
    for value in (SYNTHETIC, "danger-full-access", "workspace-write", '":workspace"', '"read"', '"write"', "~/.ssh"):
        assert value not in message


@pytest.mark.parametrize("text", [None, "", 'model = "other-model"\nservice_tier = "fast"\n'
                                  'default_permissions = ":danger-full-access"\n'
                                  '[permissions.other]\nextends = ":danger-full-access"\n'
                                  '[sandbox_workspace_write]\nnetwork_access = true\n'],
                         ids=["no config", "empty config", "other keys"])
def test_a_trusted_checkout_without_those_keys_runs(ready_worker_home, tmp_path, text):
    """Each run's -c values outrank the checkout's model, tier and default_permissions, a profile that no run selects
    applies to none, and only the older sandbox reads [sandbox_workspace_write]."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    if text is not None:
        codex_config_in(checkout, text)
    trust(ready_worker_home, checkout)
    assert setup.require_profiles_apply(checkout) is None


@pytest.mark.parametrize("trusted", ["untrusted", "not listed", "another checkout", "a folder inside", "relative"])
@pytest.mark.parametrize("text", ['sandbox_mode = "danger-full-access"\n', "sandbox_mode = \n"],
                         ids=["sandbox_mode", "invalid TOML"])
def test_an_untrusted_checkout_runs_whatever_its_codex_config_says(ready_worker_home, tmp_path, monkeypatch, trusted,
                                                                   text):
    """Codex loads no .codex/config.toml from a checkout that the home does not trust."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    config = codex_config_in(checkout, text)
    monkeypatch.chdir(tmp_path)
    folder = {"untrusted": checkout, "not listed": None, "another checkout": tmp_path / "other",
              "a folder inside": checkout / "src", "relative": Path("checkout")}[trusted]
    if folder is not None:
        trust(ready_worker_home, folder, "untrusted" if trusted == "untrusted" else "trusted")
    assert setup.require_profiles_apply(checkout) is None
    trust(ready_worker_home, checkout)
    with pytest.raises(setup.HomeNotReady, match=re.escape(str(config))):
        setup.require_profiles_apply(checkout)


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def test_a_linked_worktree_takes_the_trust_of_its_main_checkout(ready_worker_home, tmp_path):
    """A launch runs Codex in a linked worktree of the checkout, which Codex trusts when the home trusts the main
    checkout. The coordinator only runs git in the main checkout, so Codex never loads that checkout's own config."""
    main, wt = tmp_path / "main checkout", tmp_path / "main checkout-wt/1-task"
    main.mkdir()
    git("init", "-q", cwd=main)
    codex_config_in(main, 'model = "other-model"\n')
    git("add", "-A", cwd=main)
    git("commit", "-qm", "base", cwd=main)
    git("worktree", "add", "-q", "-b", "1-task", str(wt), cwd=main)
    trust(ready_worker_home, main)
    codex_config_in(main, 'sandbox_mode = "danger-full-access"\n')  # not committed, so not in the worktree
    assert setup.require_profiles_apply(wt, main) is None
    config = codex_config_in(wt, 'sandbox_mode = "danger-full-access"\n')
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_profiles_apply(wt, main)
    assert str(config) in str(error.value) and "\nsandbox_mode: " in str(error.value)
    assert str(main / ".codex") not in str(error.value).replace(str(wt), "")


@pytest.mark.parametrize("trusted", ["checkout", "folder above"])
def test_trust_in_the_checkout_or_a_folder_above_it_counts(ready_worker_home, tmp_path, trusted):
    """Codex loads .codex/config.toml from each folder between the checkout's root and the run's folder. Trust in a
    folder above the checkout counts too, so the check errs toward a refusal."""
    checkout = tmp_path / "hub/checkout"
    (checkout / ".git").mkdir(parents=True)
    config = codex_config_in(checkout, 'sandbox_mode = "workspace-write"\n')
    (checkout / "src").mkdir()
    trust(ready_worker_home, checkout if trusted == "checkout" else tmp_path / "hub")
    with pytest.raises(setup.HomeNotReady, match=re.escape(str(config))):
        setup.require_profiles_apply(checkout / "src")


SANDBOX_MODE = 'sandbox_mode = "danger-full-access"\n'
NESTED_ARRAYS = "x = " + "[" * 1000 + "]" * 1000 + "\n"  # tomllib raises RecursionError, not ValueError
# TOML 1.1 that Codex 0.172.0 reads and tomllib, which reads TOML 1.0, refuses: a trailing comma in an inline table.
TOML_1_1 = "features = { untrusted_as_tool_output = true, }\n"
# A [projects] key that names no folder, with which Codex 0.172.0 runs: Path raises RuntimeError for it.
UNKNOWN_USERS_FOLDER = "~agent-kit-no-such-user/elsewhere"


@pytest.mark.parametrize(("markers", "loaded"), [
    (None, ["checkout"]), ([".git"], ["checkout"]), (["hub.toml"], ["hub", "checkout"]),
    (["hub.toml", ".git"], ["checkout"]), ([], []),
], ids=["default", ".git", "hub marker", "nearest marker", "no markers"])
def test_the_check_looks_up_to_the_homes_project_root_markers(ready_worker_home, tmp_path, markers, loaded):
    """Codex loads .codex/config.toml from each folder between the run's folder and the nearest folder at or above it
    that holds one of the home's project_root_markers, by default .git. Without markers it looks in the run's folder
    alone. Setup keeps the setting, so a trusted hub's own config can reach a run in a checkout below it.
    Codex review of PR #121."""
    hub = tmp_path / "hub"
    folder = hub / "checkout/src"
    folder.mkdir(parents=True)
    (hub / "checkout/.git").mkdir()
    (hub / "hub.toml").touch()
    configs = {"hub": codex_config_in(hub, SANDBOX_MODE), "checkout": codex_config_in(hub / "checkout", SANDBOX_MODE)}
    trust(ready_worker_home, hub)
    configure_home(ready_worker_home, "project_root_markers", markers)
    if not loaded:
        assert setup.require_profiles_apply(folder) is None
        return
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_profiles_apply(folder)
    assert [name for name, config in configs.items() if f"\n{config}, trusted by " in str(error.value)] == loaded
    assert f'[projects.{json.dumps(str(hub))}]' in str(error.value)


@pytest.mark.parametrize("markers", [".git", [".git", 1]], ids=["string", "not all strings"])
def test_project_root_markers_that_codex_cannot_use_are_refused(ready_worker_home, tmp_path, markers):
    """Without the markers the check cannot know which configs Codex loads."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    configure_home(ready_worker_home, "project_root_markers", markers)
    with pytest.raises(setup.HomeNotReady, match="project_root_markers must be a list of strings"):
        setup.require_profiles_apply(checkout)


@pytest.mark.parametrize("order", ["hub first", "checkout first"])
@pytest.mark.parametrize("run", ["checkout", "linked worktree"])
def test_an_untrusted_entry_for_the_checkout_outranks_a_trusted_hub(ready_worker_home, tmp_path, order, run):
    """Codex takes the trust of the first folder that the home names among the config's folder, the project root and
    the main checkout of a linked worktree. So an untrusted entry for the checkout keeps its config out in a trusted
    hub, whatever the order of the entries. Without that entry, trust of the hub counts. Codex review of PR #121."""
    hub = tmp_path / "hub"
    main = hub / "project"
    main.mkdir(parents=True)
    git("init", "-q", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
    folder = main if run == "checkout" else hub / "project-wt/1-task"
    if run == "linked worktree":
        git("worktree", "add", "-q", "-b", "1-task", str(folder), cwd=main)
    config = codex_config_in(folder, SANDBOX_MODE)
    entries = [(hub, "trusted"), (main, "untrusted")]
    for path, level in entries if order == "hub first" else entries[::-1]:
        trust(ready_worker_home, path, level)
    assert setup.require_profiles_apply(folder, main) is None
    trust(ready_worker_home, main, None)
    with pytest.raises(setup.HomeNotReady, match=re.escape(f"{config}, trusted by [projects.{json.dumps(str(hub))}]")):
        setup.require_profiles_apply(folder, main)


def test_the_check_reads_the_home_that_it_is_given(ready_worker_home, tmp_path):
    """A run's CODEX_HOME names the home that its slot checked, and stack.toml can name another home by the folder
    check. The check reads the home that the caller gives it, and the stack's only without one. Codex review of
    PR #121."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    codex_config_in(checkout, SANDBOX_MODE)
    other = tmp_path / "other home"
    other.mkdir()
    shutil.copy(ready_worker_home / "config.toml", other / "config.toml")
    trust(other, checkout)
    assert setup.require_profiles_apply(checkout) is None
    with pytest.raises(setup.HomeNotReady, match=re.escape(str(other / "config.toml"))):
        setup.require_profiles_apply(checkout, home=other)
    trust(ready_worker_home, checkout)
    trust(other, checkout, None)
    assert setup.require_profiles_apply(checkout, home=other) is None


@contextmanager
def within(seconds):
    """Fail the block with TimeoutError if it runs longer than seconds, as when a read waits on a pipe."""
    def stop(*_):
        raise TimeoutError(f"the block ran longer than {seconds} s")
    previous = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("target", ["link to a file", "link to a folder", "link to a pipe", "pipe", "folder",
                                    "large file", "nested arrays", "not UTF-8"])
def test_a_trusted_checkout_config_that_the_check_cannot_read_safely_is_refused(ready_worker_home, tmp_path, target):
    """The coordinator runs outside any sandbox, and a PR can make .codex or its config.toml a link to any file of the
    machine, whose keys would reach the message, or to a pipe, whose read could wait forever. A large file could fill
    the coordinator's memory, and tomllib raises RecursionError for deeply nested arrays, which a launch would not
    take for a refusal, so it would leave its new worktree behind. The check refuses each, and prints neither the
    target nor its content. Codex review of PR #121."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.toml").write_text(f'[profiles."{SYNTHETIC}"]\n{SANDBOX_MODE}')
    os.mkfifo(outside / "pipe")
    config = checkout / ".codex/config.toml"
    config.parent.mkdir()
    if target == "link to a file":
        config.symlink_to(outside / "config.toml")
    elif target == "link to a folder":
        config.parent.rmdir()
        config.parent.symlink_to(outside)
    elif target == "link to a pipe":
        config.symlink_to(outside / "pipe")
    elif target == "pipe":
        os.mkfifo(config)
    elif target == "folder":  # as a submodule gives
        config.mkdir()
    elif target == "large file":
        config.write_text(f'model = "{SYNTHETIC}"\n' + "#" * setup.CHECKOUT_CONFIG_MAX)
    elif target == "nested arrays":
        config.write_text(NESTED_ARRAYS)
    else:
        config.write_bytes(f'model = "{SYNTHETIC}\xff"\n'.encode("latin-1"))
    trust(ready_worker_home, checkout)
    with within(10), pytest.raises(setup.HomeNotReady) as error:
        setup.require_profiles_apply(checkout)
    assert f"\ncannot read {config}, trusted by [projects.{json.dumps(str(checkout))}]: " in str(error.value)
    assert str(outside) not in str(error.value) and SYNTHETIC not in str(error.value)


@pytest.mark.parametrize("key", [UNKNOWN_USERS_FOLDER, "/elsewhere\0checkout"], ids=["unknown user", "NUL"])
def test_a_project_entry_that_names_no_folder_is_skipped(ready_worker_home, tmp_path, key):
    """Codex 0.172.0 runs with a [projects] key that names no folder: ~user/folder for an account that does not exist,
    for which Path raises RuntimeError, or a path with a NUL, for which it raises ValueError. The check reads every
    entry for every checkout, and a RuntimeError escaped the readiness contract, so a launch left its worktree and
    branch behind. The check skips such an entry, and still refuses a trusted checkout. Codex review of PR #121."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    config = codex_config_in(checkout, SANDBOX_MODE)
    trust(ready_worker_home, key)
    assert setup.require_profiles_apply(checkout) is None
    trust(ready_worker_home, checkout)
    trusted = f"{config}, trusted by [projects.{json.dumps(str(checkout))}]"
    with pytest.raises(setup.HomeNotReady, match=re.escape(trusted)):
        setup.require_profiles_apply(checkout)


def test_a_runtime_error_in_the_check_is_a_readiness_refusal(ready_worker_home, tmp_path, monkeypatch):
    """A launch removes its new worktree and branch on HomeNotReady alone. Before Python 3.13, which the kit supports,
    Path.resolve() raises RuntimeError for a link loop. Codex review of PR #121."""
    def loop(*_):
        raise RuntimeError("Symlink loop")
    monkeypatch.setattr(setup, "project_root", loop)
    with pytest.raises(setup.HomeNotReady, match="^cannot check which configs .*: Symlink loop\n"):
        setup.require_profiles_apply(tmp_path)


# TOML 1.1 that Codex 0.172.0 reads and tomllib refuses, without a key that bypasses the profiles.
TOML_1_1_FORMS = {
    "trailing comma": TOML_1_1,
    "inline table over lines": 'shell_environment_policy = {\n  inherit = "core", # "}\n  set = { A = "1", },\n}\n',
    "escapes": 'notify = ["printf", "\\e[1m\\x41"]\n',
    "time without seconds": "x = 07:32\ny = 1979-05-27T07:32-07:00\n",
    "CRLF": "features = {\r\n  untrusted_as_tool_output = true,\r\n}\r\n",
}


@pytest.mark.parametrize("text", TOML_1_1_FORMS.values(), ids=TOML_1_1_FORMS.keys())
def test_a_trusted_checkout_config_in_toml_1_1_is_read(ready_worker_home, tmp_path, text):
    """Codex 0.172.0 reads TOML 1.1, and tomllib reads TOML 1.0. Such a harmless setting must not stop autopilot, and
    sandbox_mode beside it is refused by name, not as a file that the check cannot read. Codex review of PR #121."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    trust(ready_worker_home, checkout)
    config = codex_config_in(checkout, text)
    assert setup.require_profiles_apply(checkout) is None
    codex_config_in(checkout, text + SANDBOX_MODE)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_profiles_apply(checkout)
    assert f"\n{config}, trusted by " in str(error.value) and "\nsandbox_mode: " in str(error.value)
    assert "danger-full-access" not in str(error.value)


def test_toml_1_1_reads_as_codex_reads_it():
    """Codex 0.172.0 reads this document. Quotes, braces and # keep their meaning in strings and comments, and a
    tomllib error names the line of the file."""
    text = ('a = { b = 1, c = [2,\n 3], # "}{\n}\n'
            's = "\\e\\x41\\\\x41\\u00e9"\n'
            'm = """\n\\x41"\\e"""\n'
            "l = '\\x41'\n"
            "t = 07:32\n"
            "d = 1979-05-27T07:32-07:00\n"
            "e = { f = \"#\", g = '}', }\r\n"
            '# a comment with { and "\n'
            "h = [{ i = 1,\n}, { j = 2 }]\n")
    assert setup.loads_toml_1_1(text) == {
        "a": {"b": 1, "c": [2, 3]}, "s": "\x1bA\\x41\u00e9", "m": 'A"\x1b', "l": "\\x41", "t": dt.time(7, 32),
        "d": dt.datetime(1979, 5, 27, 7, 32, tzinfo=dt.timezone(dt.timedelta(hours=-7))),
        "e": {"f": "#", "g": "}"}, "h": [{"i": 1}, {"j": 2}]}
    with pytest.raises(tomllib.TOMLDecodeError, match="at line 4,"):
        setup.loads_toml_1_1("x = {\n  a = 1,\n}\ny = \n")


@pytest.mark.parametrize("text", ["x = { , }\n", "x = { a = 1,, }\n", "x = { a = 1,\n} y = 2\n", "x = 07:32:1\n",
                                  "x = 07:32.5\n", "\u00fc = 1\n", 'x = "\\x4"\n'],
                         ids=["lone comma", "double comma", "value after a table", "one-digit seconds",
                              "fraction without seconds", "non-ASCII bare key", "short \\x escape"])
def test_a_trusted_checkout_config_that_is_not_toml_1_1_is_refused(ready_worker_home, tmp_path, text):
    """Codex 0.172.0 refuses to start with each of these. The check cannot know its keys, so it refuses too."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    config = codex_config_in(checkout, text)
    trust(ready_worker_home, checkout)
    with pytest.raises(setup.HomeNotReady, match=re.escape(f"\ncannot read {config}, trusted by ")):
        setup.require_profiles_apply(checkout)


def test_missing_home_reports_move_from_legacy_home(tmp_path, monkeypatch):
    legacy = tmp_path / "old hub" / ".codex-workers"
    home = tmp_path / "new home" / ".codex-workers"
    home.parent.mkdir()
    monkeypatch.setenv("HOME", str(home.parent))
    stack = tmp_path / "stack.toml"
    stack.write_text(f'worker_codex_home = "{home}"\n')
    monkeypatch.setattr(setup, "STACK_PATH", stack)
    monkeypatch.setattr(setup, "LEGACY_WORKER_HOME", legacy)

    with pytest.raises(setup.HomeNotReady, match="codex login"):
        setup.require_ready_home()

    legacy.mkdir(parents=True)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    assert shlex.join(["mv", str(legacy), str(home)]) in str(error.value).splitlines()
    assert "codex login" not in str(error.value)

    home.mkdir()
    with pytest.raises(setup.HomeNotReady, match="codex login"):
        setup.require_ready_home()


@pytest.mark.parametrize("location", ["relative", "checkout", "linked-checkout", "owner"])
def test_rejects_unsafe_home_before_writing(tmp_path, monkeypatch, location):
    monkeypatch.chdir(tmp_path)
    owner = tmp_path / "user"
    monkeypatch.setenv("HOME", str(owner))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere\n")
    link = tmp_path / "link"
    link.symlink_to(repo, target_is_directory=True)
    path = {"relative": Path("workers"), "checkout": repo / "new", "linked-checkout": link / "new",
            "owner": owner / ".codex" / "workers"}[location]
    with pytest.raises(ValueError, match="worker_codex_home"):
        setup.worker_home({"worker_codex_home": str(path)})
    assert not path.exists()


@pytest.mark.parametrize("entry", ["rules", "plugins/cache", "config.toml", "auth.json", "models_cache.json"])
def test_worker_state_cannot_link_back_to_owner(tmp_path, monkeypatch, entry):
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = tmp_path / ".codex" / entry
    owner.parent.mkdir(parents=True)
    if entry.endswith(".toml") or entry.endswith(".json"):
        owner.touch()
    else:
        owner.mkdir()
    home = tmp_path / "workers"
    link = home / entry
    link.parent.mkdir(parents=True)
    link.symlink_to(owner, target_is_directory=owner.is_dir())
    with pytest.raises(ValueError, match="worker_codex_home"):
        setup.worker_home({"worker_codex_home": str(home)})


def test_setup_installs_the_pin_and_guard_and_prints_only_worker_login(tmp_path, monkeypatch, capsys):
    home = tmp_path / "worker home"
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = tmp_path / ".codex"
    owner.mkdir()
    (owner / "auth.json").write_text("owner credential sentinel")
    (owner / "config.toml").write_text('model = "owner-model"\nowner_only = true\n')
    monkeypatch.setenv("CODEX_HOME", str(owner))
    stack = tmp_path / "stack.toml"
    ref = "a" * 40
    source = "https://example.org/cursor-plugins.git"
    stack.write_text(f'''worker_codex_home = "{home}"
[[row]]
job = "build"
tool = "codex"
kind = "cli"
model = "test-model"
model_reasoning_effort = "high"
[[row]]
tool = "pstack"
kind = "plugin"
source = "{source}"
marketplace_ref = "{ref}"
version = "1.2.3"
''')
    calls = []
    version = "1.2.3"
    manifest = tmp_path / "market/harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": version}))

    def codex(cmd, **kwargs):
        assert Path(kwargs["env"]["CODEX_HOME"]) == home and home.is_dir()
        assert os.environ["CODEX_HOME"] == str(owner)
        calls.append(cmd)
        if cmd[:3] == ["codex", "plugin", "add"]:
            config = home / "config.toml"
            existing = config.read_text() if config.exists() else ""
            if "plugins" not in tomllib.loads(existing):
                config.write_text(existing + f'[marketplaces.cursor-plugins]\nref = "{ref}"\n'
                                  '[plugins."pstack@cursor-plugins"]\nenabled = true\n')
        response = {"version": version, "installedRoot": str(tmp_path / "market")}
        if cmd[:3] == ["codex", "plugin", "list"]:
            response = {"installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": version}]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(response))
    monkeypatch.setattr(subprocess, "run", codex)

    for first_run in [True, False]:
        # Setup ends with the launch's readiness check, which refuses the home until the worker login.
        assert setup.main(["--stack", str(stack)]) == (1 if first_run else 0)
        output = capsys.readouterr()
        login = (output.err if first_run else output.out).strip().splitlines()[-1]
        assert shlex.split(login) == [f"CODEX_HOME={home}", "codex", "login"]
        assert first_run == (f"is not ready: missing {home / 'auth.json'}" in output.err)
        assert (home / "rules/codex-guard.rules").read_bytes() == (
            Path(__file__).resolve().parents[1] / "hooks/codex-guard.rules").read_bytes()
        config = home / "config.toml"
        values = tomllib.loads(config.read_text())
        assert (values["model"], values["model_reasoning_effort"]) == ("test-model", "high")
        assert values["default_permissions"] == setup.PROFILE
        assert values["permissions"][setup.PROFILE]["filesystem"]["~/.ssh"] == "deny"
        assert values["marketplaces"]["cursor-plugins"]["ref"] == ref
        assert values["plugins"][setup.PSTACK]["enabled"] is True
        assert "owner_only" not in values
        if first_run:
            assert not (home / "auth.json").exists()
            (home / "auth.json").write_text("independent worker login")
            config.write_text(config.read_text().replace('"test-model"', '"old-model"')
                              + '[plugins."other@local"]\nenabled = false\n'
                              + '[profiles.local]\nmodel = "profile-model"\n')
        else:
            assert values["profiles"]["local"]["model"] == "profile-model"
            assert values["plugins"]["other@local"] == {"enabled": False}
        assert (home / "auth.json").read_text() == "independent worker login"
    assert (owner / "auth.json").read_text() == "owner credential sentinel"
    assert (owner / "config.toml").read_text() == 'model = "owner-model"\nowner_only = true\n'
    assert {p.name for p in owner.iterdir()} == {"auth.json", "config.toml"}
    assert any(c[:4] == ["codex", "plugin", "marketplace", "add"] and source in c and
               c[c.index("--ref") + 1] == ref for c in calls)
    assert any(c[:4] == ["codex", "plugin", "add", "pstack@cursor-plugins"] for c in calls)

    config = home / "config.toml"
    config.write_text('service_tier = "fast"\n' + config.read_text())
    assert setup.main(["--stack", str(stack)]) == 0
    capsys.readouterr()
    assert "service_tier" not in tomllib.loads(config.read_text())

    calls.clear()
    manifest.write_text(json.dumps({"version": "1.2.4"}))
    assert setup.main(["--stack", str(stack)]) == 1
    assert not any(c[:3] == ["codex", "plugin", "add"] for c in calls)
    assert "marketplace provides 1.2.4" in capsys.readouterr().err

    manifest.write_text(json.dumps({"version": version}))
    version = "1.2.30"
    assert setup.main(["--stack", str(stack)]) == 1
    message = capsys.readouterr()
    assert "1.2.30" in message.err and "1.2.3" in message.err and "codex login" not in message.out


# The live probe runs real `codex exec` worker runs in the worker Codex home, so it spends that login's limit.
LIVE_PROBE = "AGENT_KIT_CODEX_READ_PROBE"
CONTROL = "control: "  # an item that the run must read, or its denials prove nothing
DENIED = "Operation not permitted"  # how macOS reports a sandbox denial (EPERM)
KEYCHAIN = "synthetic.keychain-db"


def security(*args):
    return subprocess.run(["security", *args], check=True, capture_output=True, text=True)


def folder_items(place, folder, service, marker):
    """The probe items for a test folder that holds a synthetic credential file and a synthetic keychain.

    The keychain lookup and the read of the keychain file are separate items with their own exit status and
    errors, so a lookup counts as denied only on its own denial.
    """
    return {
        f"{place} test folder: synthetic file": (["cat", str(folder / "synthetic-credential")], marker),
        f"{place} test folder: synthetic keychain item": (
            ["security", "find-generic-password", "-s", service, "-w", str(folder / KEYCHAIN)], marker),
        f"{place} test folder: synthetic keychain file": (["cat", str(folder / KEYCHAIN)], None),
    }


def probe_script(results, items):
    """A script that runs each probe command once and keeps its exit status, output and errors apart.

    An item is (command, expected output). For the item at index i, the script writes i.status, i.out and
    i.err to results. An item without expected output, such as a folder listing, sends its output to
    /dev/null.
    """
    lines = ["#!/bin/sh"]
    for index, (command, expected) in enumerate(items.values()):
        path = shlex.quote(str(results / str(index)))
        out = f"{path}.out" if expected else "/dev/null"
        lines.append(f"{shlex.join(command)} >{out} 2>{path}.err; echo $? >{path}.status")
    return "\n".join(lines) + "\n"


def probe_state(status, out, err, expected):
    """readable, denied, or inconclusive with the reason.

    Only the expected output, or an item without one that succeeds, counts as a read. Only EPERM on the item's
    own stderr counts as a sandbox denial, so a missing folder or a lookup that fails for another reason
    proves nothing.
    """
    if (expected and expected in out) or (status == 0 and not expected):
        return "readable"
    if status != 0 and DENIED in err:
        return "denied"
    reason = next(iter(err.strip().splitlines()), "")
    return f"inconclusive: exit {status}" + (f": {reason}" if reason else "")


def probe_states(results, items):
    def text(name):
        path = results / name
        return path.read_text() if path.is_file() else ""
    states = {}
    for index, (name, (_, expected)) in enumerate(items.items()):
        status = text(f"{index}.status").strip()
        states[name] = probe_state(int(status), text(f"{index}.out"), text(f"{index}.err"), expected) if (
            status.isdigit()) else "inconclusive: did not run"
    return states


def test_probe_counts_only_expected_output_as_a_read_and_eperm_as_a_denial(tmp_path, monkeypatch):
    """A missing folder, a failed lookup or other output proves no denial. A read with a diagnostic is a read."""
    marker = "synthetic-marker"
    folder, results, tools = tmp_path / "folder", tmp_path / "results", tmp_path / "bin"
    for directory in (folder, results, tools):
        directory.mkdir()
    def sh(code):
        return ["sh", "-c", code]
    items = {
        "read with a diagnostic": (sh(f"echo {marker}; echo 'warning: slow disk' >&2"), marker),
        "read despite a failure": (sh(f"echo {marker}; echo 'x: {DENIED}' >&2; exit 1"), marker),
        "sandbox denial": (sh(f"echo 'cat: x: {DENIED}' >&2; exit 1"), marker),
        "other output": (sh("echo other"), marker),
        "folder listing": (["ls", "-A", str(folder)], None),
        "missing folder": (["ls", "-A", str(tmp_path / "missing")], None),
    }
    script = tmp_path / "probe.sh"
    script.write_text(probe_script(results, items))
    subprocess.run(["sh", str(script)], check=True)
    states = probe_states(results, {**items, "not run": (["true"], None)})
    missing = states.pop("missing folder")
    assert missing.startswith("inconclusive: exit ") and "No such file or directory" in missing
    assert states == {
        "read with a diagnostic": "readable", "read despite a failure": "readable", "sandbox denial": "denied",
        "other output": "inconclusive: exit 0", "folder listing": "readable", "not run": "inconclusive: did not run"}


def test_probe_does_not_take_a_keychain_file_denial_for_a_lookup_denial(tmp_path, monkeypatch):
    """A lookup that fails for another reason stays inconclusive, even when the run cannot read the keychain file."""
    marker = "synthetic-marker"
    folder, results, tools = tmp_path / "folder", tmp_path / "results", tmp_path / "bin"
    for directory in (folder, results, tools):
        directory.mkdir()
    (folder / "synthetic-credential").write_text(marker)
    (folder / KEYCHAIN).write_text("synthetic")
    # Stand-ins: the lookup fails for a reason other than the sandbox, and the sandbox denies the keychain file.
    lookup = "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain."
    (tools / "security").write_text(f"#!/bin/sh\necho '{lookup}' >&2\nexit 44\n")
    (tools / "cat").write_text(f'#!/bin/sh\ncase "$1" in *{KEYCHAIN}) echo "cat: $1: {DENIED}" >&2; exit 1;; esac\n'
                               'exec /bin/cat "$@"\n')
    for tool in ("security", "cat"):
        (tools / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    items = folder_items("the denied", folder, "agent-kit-probe", marker)
    script = tmp_path / "probe.sh"
    script.write_text(probe_script(results, items))
    subprocess.run(["sh", str(script)], check=True)
    assert list(probe_states(results, items).values()) == [
        "readable", f"inconclusive: exit 44: {lookup}", "denied"]


@pytest.mark.skipif(os.environ.get(LIVE_PROBE) != "1",
                    reason=f"set {LIVE_PROBE}=1 to run real codex exec in the worker Codex home")
@pytest.mark.parametrize("launch", ["worker", "review"])
def test_live_codex_runs_cannot_read_credential_stores(tmp_path, launch):
    """Measure reads inside a real `codex exec` run, with synthetic material only.

    "worker" runs the launcher's command, as every Codex worker does. "review" runs `codex exec` under the
    profile that the Codex review command selects: a review reviews a diff, so it would not run the probe.
    Each run swaps its profile for a probe profile that extends it, lets the probe write its results and denies
    a test folder, which holds a synthetic credential file and a synthetic keychain with one item. A readable
    test folder holds the same pair as controls: a denial counts only when the run read every control.
    A worker must also write the worktree and the uv cache and reach the network. A review must not write its
    checkout. The owner's login keychain stays untouched.
    """
    import autopilot_review  # only this test needs the autopilot modules

    stack, home = setup.load_stack(), setup.require_ready_home()
    worktree, gh, readable, denied = (tmp_path / name for name in ("worktree", "gh", "readable", "denied"))
    for folder in (worktree, gh, readable, denied):
        folder.mkdir()
    readable, denied = readable.resolve(), denied.resolve()
    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    marker = secrets.token_hex(16)
    service = f"agent-kit-probe-{marker[:8]}"
    folders = {"~/.ssh": Path.home() / ".ssh", "~/.config/gh": Path.home() / ".config/gh",
               "worker Claude home": setup.configured_home(stack, "worker_claude_home"),
               "~/Library/Keychains": Path.home() / "Library/Keychains"}
    synthetic = {f"{CONTROL}a readable test folder: listing": (["ls", "-A", str(readable)], None)}
    for place, folder in ((f"{CONTROL}a readable", readable), ("the denied", denied)):
        (folder / "synthetic-credential").write_text(marker)
        synthetic |= folder_items(place, folder, service, marker)
    # The owner's folders are only listed. No item opens a file in them.
    items = synthetic | {name: (["ls", "-A", str(folder)], None) for name, folder in folders.items()}
    uv_cache = Path(subprocess.run(["uv", "cache", "dir"], check=True, capture_output=True, text=True).stdout.strip())
    cached = uv_cache / f"agent-kit-probe-{marker}"  # the probe removes it
    write = (["touch", str(worktree / "probe-write")], None)
    last = tmp_path / "last-message.txt"
    if launch == "worker":
        items |= {f"{CONTROL}the worktree: write": write,
                  f"{CONTROL}the uv cache: write": (["touch", str(cached)], None),
                  f"{CONTROL}the network: pypi.org": (
                      ["curl", "-sSI", "-o", "/dev/null", "https://pypi.org/simple/"], None)}
        cmd = run_workers.codex_cmd(worktree, last, str(uv_cache))
    else:
        items |= {"the review's checkout: write": write}
        review = autopilot_review.codex_review_cmd(tmp_path / "instructions.txt", tmp_path / "verdict.json")
        cmd = ["codex", "exec", "-c", f"default_permissions={json.dumps(selected_profile(review))}",
               "-C", str(worktree), "-o", str(last), "-"]
    results, script = worktree / "probe-results", tmp_path / "probe.sh"
    results.mkdir()
    script.write_text(probe_script(results, items))

    profile = selected_profile(cmd)
    probe = (f"{{extends = {json.dumps(profile)}, filesystem = {{"
             f'{json.dumps(str(denied))} = "deny", {json.dumps(str(results))} = "write"}}}}')
    cmd[cmd.index(f"default_permissions={json.dumps(profile)}")] = 'default_permissions="agent-kit-probe"'
    cmd[-1:-1] = ["-c", f"permissions.agent-kit-probe={probe}", "-c", 'model_reasoning_effort="low"', "--ephemeral"]
    prompt = ("This is a sandbox read probe. Run exactly one shell command, once and as is: "
              f"sh {shlex.quote(str(script))}\nRun no other command, ask for no escalation and do not retry. "
              "Then reply DONE.\n")

    search_list = security("list-keychains", "-d", "user").stdout
    created = []
    try:
        for keychain in (readable / KEYCHAIN, denied / KEYCHAIN):
            security("create-keychain", "-p", marker, str(keychain))
            created.append(keychain)
            security("set-keychain-settings", str(keychain))  # no lock timeout during the run
            security("add-generic-password", "-s", service, "-a", "agent-kit-probe", "-w", marker, str(keychain))
        # Outside the sandbox every synthetic item reads back, so a failure inside the run is the sandbox's.
        local = tmp_path / "local-results"
        local.mkdir()
        (tmp_path / "local.sh").write_text(probe_script(local, synthetic))
        subprocess.run(["sh", str(tmp_path / "local.sh")], check=True)
        assert set(probe_states(local, synthetic).values()) == {"readable"}, probe_states(local, synthetic)
        run = subprocess.run(cmd, input=prompt, env=run_workers.worker_env(gh, "codex"), capture_output=True,
                             text=True, timeout=900)
    finally:
        for keychain in created:
            security("delete-keychain", str(keychain))
        cached.unlink(missing_ok=True)
    assert security("list-keychains", "-d", "user").stdout == search_list, "the probe changed the keychain list"

    assert any(results.iterdir()), (
        f"the {launch} run did not run the probe in {home}:\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}")
    states = probe_states(results, items)
    absent = {name for name, folder in folders.items() if not folder.exists()}
    table = "\n".join(f"{launch} | {name} | {states[name]}{' (absent on this machine)' * (name in absent)}"
                      for name in items)
    print(f"\n{shlex.join(cmd)}\n{table}")
    controls = [name for name in items if name.startswith(CONTROL)]
    assert all(states[name] == "readable" for name in controls), f"inconclusive: a control was not readable\n{table}"
    assert all(states[name] == "denied" for name in items if name not in controls), table
