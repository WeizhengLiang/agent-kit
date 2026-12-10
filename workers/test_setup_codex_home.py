import json
import math
import os
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

import setup_claude_home
import setup_codex_home as setup


def write_test_stack(directory, default="codex"):
    """Write a stack with ready Codex and Claude worker homes. Return the Codex home."""
    home = directory / "worker home"
    home.mkdir()
    (home / "auth.json").touch()
    (home / "config.toml").write_text('model = "test-model"\nmodel_reasoning_effort = "high"\n')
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
model = "test-model"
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
    policy = setup_claude_home.policy(tomllib.loads(stack.read_text()))
    (claude / "settings.json").write_text(json.dumps(policy))
    return home


def use_test_stack(directory, monkeypatch):
    """Point both setup modules at the test stack. Fake each CLI's view of a ready home."""
    codex_home, claude_home = directory / "worker home", directory / "claude worker home"
    monkeypatch.setattr(setup, "STACK_PATH", directory / "stack.toml")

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


def break_worker_home(home, fault, monkeypatch):
    if fault == "auth.json":
        (home / fault).unlink()
    elif fault == "pstack":
        monkeypatch.setattr(setup, "codex_plugin", lambda *args, **kw: {
            "installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": "1.2.30"}]})
    else:
        path = home / "config.toml"
        config = tomllib.loads(path.read_text())
        config[fault] = "wrong"
        path.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in config.items()))


def test_shipped_worker_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    stack = tomllib.loads(setup.STACK_PATH.read_text())
    assert stack["worker_codex_home"] == "~/.codex-workers"
    assert setup.worker_home() == tmp_path / ".codex-workers"
    codex = setup.engine_row(stack, "codex")
    assert (codex["job"], codex["model"], codex["model_reasoning_effort"]) == ("build-option", "gpt-6.2-astra", "xhigh")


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


@pytest.mark.parametrize("entry", ["rules", "plugins/cache", "config.toml", "auth.json"])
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
        return subprocess.CompletedProcess(cmd, 0, json.dumps(response))
    monkeypatch.setattr(subprocess, "run", codex)

    for first_run in [True, False]:
        assert setup.main(["--stack", str(stack)]) == 0
        assert shlex.split(capsys.readouterr().out.strip()) == [f"CODEX_HOME={home}", "codex", "login"]
        assert (home / "rules/codex-guard.rules").read_bytes() == (
            Path(__file__).resolve().parents[1] / "hooks/codex-guard.rules").read_bytes()
        config = home / "config.toml"
        values = tomllib.loads(config.read_text())
        assert (values["model"], values["model_reasoning_effort"]) == ("test-model", "high")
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
