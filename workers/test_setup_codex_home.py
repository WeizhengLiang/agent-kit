import json
import os
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

import setup_codex_home as setup


def write_test_stack(directory):
    home = directory / "worker home"
    home.mkdir()
    (home / "auth.json").touch()
    (home / "config.toml").write_text('model = "test-model"\nmodel_reasoning_effort = "high"\n')
    (directory / "stack.toml").write_text(f'''worker_codex_home = "{home}"
[[row]]
job = "build"
tool = "codex"
kind = "cli"
model = "test-model"
model_reasoning_effort = "high"
[[row]]
tool = "pstack"
kind = "plugin"
version = "1.2.3"
''')
    return home


@pytest.fixture
def ready_worker_home(tmp_path_factory, monkeypatch):
    directory = tmp_path_factory.mktemp("kit")
    home = write_test_stack(directory)
    monkeypatch.setattr(setup, "STACK_PATH", directory / "stack.toml")

    def plugins(codex_home, *args, timeout):
        assert codex_home == home and args == ("list", "--marketplace", "cursor-plugins")
        return {"installed": [{"pluginId": setup.PSTACK, "enabled": True, "version": "1.2.3"}]}
    monkeypatch.setattr(setup, "codex_plugin", plugins)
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


def test_shipped_worker_home():
    assert setup.worker_home() == Path("/Volumes/DevSSD/dev/production/.codex-workers")
    build = next(row for row in tomllib.loads(setup.STACK_PATH.read_text())["row"] if row["job"] == "build")
    assert (build["model"], build["model_reasoning_effort"]) == ("gpt-6.2-astra", "xhigh")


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
