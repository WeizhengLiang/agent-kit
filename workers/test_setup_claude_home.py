import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

import setup_claude_home as setup
import setup_codex_home
from test_setup_codex_home import use_test_stack, write_test_stack

WORKERS = Path(__file__).resolve().parent


@pytest.fixture
def ready_claude_home(tmp_path_factory, monkeypatch):
    """A test stack whose build row is Claude Code. Applies after ready_worker_home when both are used."""
    directory = tmp_path_factory.mktemp("kit")
    write_test_stack(directory, default="claude")
    use_test_stack(directory, monkeypatch)
    return directory / "claude worker home"


def break_claude_home(home, fault, monkeypatch):
    path = home / "settings.json"
    settings = json.loads(path.read_text())
    if fault == "settings.json":
        settings["sandbox"]["enabled"] = False
    elif fault == "additionalDirectories":
        settings["permissions"]["additionalDirectories"] = ["/tmp/uv-cache"]
    elif fault == "credential read":
        settings["permissions"]["deny"].remove("Read(~/.ssh/**)")
    elif fault == "env":
        settings["env"] = {"GH_TOKEN": "restored"}
    elif fault == "hooks":
        settings["hooks"] = {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}
    elif fault == "moved credential store":
        monkeypatch.setenv("GH_CONFIG_DIR", str(home.parent / "launcher gh"))
    elif fault == "pstack-models.md":
        (home / setup.RULE).write_text("feature, refactoring: haiku low\n")
    elif fault == "skill sync":
        settings["syncClaudeAiSkills"] = True
    elif fault == "skill sync 0":  # equal to false in Python, but not the JSON boolean Claude Code reads
        settings["syncClaudeAiSkills"] = 0
    elif fault == "plugin sync":  # a home set up before the kit turned plugin sync off
        del settings["syncClaudeAiPlugins"]
    elif fault == "sandbox 1":
        settings["sandbox"]["enabled"] = 1
    elif fault == "skills":
        (home / "skills/grill-me").mkdir(parents=True)
    elif fault == "skills file":
        (home / "skills").write_text("synthetic\n")
    elif fault == "skills link":  # even a link that stays inside the home
        (home / "empty").mkdir()
        (home / "skills").symlink_to(home / "empty")
    elif fault == "synced":  # claude.ai skills that a logged-in run downloaded
        (home / "skills/synced/docx").mkdir(parents=True)
        (home / "skills/.trash/pdf").mkdir(parents=True)
    else:
        group, reply = {
            "login": ("auth", {"loggedIn": False}),
            "api_key": ("auth", {"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}),
            "pstack": ("plugin", [{"id": setup.PSTACK, "version": "1.2.30", "enabled": True}]),
            "other@market": ("plugin", [{"id": setup.PSTACK, "version": "1.2.3", "enabled": True},
                                        {"id": "other@market", "version": "1.0.0", "enabled": True}]),
            "finance@synced": ("plugin", [{"id": setup.PSTACK, "version": "1.2.3", "enabled": True},
                                          {"id": "finance@synced", "version": "1.0.0", "enabled": True}]),
        }[fault]
        ready = setup.claude_cli
        monkeypatch.setattr(setup, "claude_cli", lambda path, *args, **kw: (
            json.dumps(reply) if args[0] == group else ready(path, *args, **kw)))
    path.write_text(json.dumps(settings))


def held_slots(home):
    """Count Claude run slots that another open file holds."""
    held = 0
    for path in (home / "slots").glob("*"):
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held += 1
        finally:
            os.close(fd)
    return held


def test_shipped_stack_makes_claude_the_default_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    stack = setup_codex_home.load_stack()
    assert stack["worker_claude_home"] == "~/.claude-workers"
    assert setup.worker_home() == tmp_path / ".claude-workers"
    assert setup.max_workers(stack) == 2
    build = setup_codex_home.pinned_row(stack, job="build")
    assert (build["tool"], build["model"], build["effort"]) == ("claude-code", "opus", "xhigh")


@pytest.mark.parametrize("configured", ["~", "~/.claude", "~/.claude/workers"])
def test_rejects_home_overlapping_owner_claude(tmp_path, monkeypatch, configured):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="worker_claude_home must be separate from"):
        setup.worker_home({"worker_claude_home": configured})


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "2", None])
def test_cap_must_be_a_positive_integer(value):
    with pytest.raises(ValueError, match="claude_max_workers"):
        setup.max_workers({} if value is None else {"claude_max_workers": value})


@pytest.mark.parametrize("folders", [[], ["skills"], ["skills/.trash/docx"],
                                     ["plugins/.trash/1a2b/finance", "plugins/synced/org_1"]])
def test_ready_home_passes(ready_claude_home, folders):
    """Claude Code moves the claude.ai skills and plugins that it no longer loads to .trash folders."""
    for folder in folders:
        (ready_claude_home / folder).mkdir(parents=True)
    assert setup.require_ready_home() == ready_claude_home


@pytest.mark.parametrize("fault", ["login", "api_key", "pstack", "other@market", "finance@synced", "skills",
                                   "skills file", "skills link", "synced", "skill sync", "skill sync 0", "plugin sync",
                                   "sandbox 1", "settings.json", "additionalDirectories", "credential read", "env",
                                   "hooks", "moved credential store", "pstack-models.md"])
def test_unready_home_is_refused_with_setup_and_login(ready_claude_home, monkeypatch, fault):
    break_claude_home(ready_claude_home, fault, monkeypatch)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    assert {"login": "not logged in", "api_key": "its own claude.ai login", "pstack": "1.2.30",
            "skills file": "skills must be a real folder", "skills link": "skills must be a real folder",
            "skill sync": "settings.json", "skill sync 0": "settings.json", "plugin sync": "settings.json",
            "sandbox 1": "settings.json", "additionalDirectories": "settings.json", "credential read": "settings.json",
            "moved credential store": "settings.json"}.get(fault, fault) in message
    assert "workers/setup_claude_home.py" in message
    assert f"CLAUDE_CONFIG_DIR='{ready_claude_home}' claude auth login" in message


def outside_skills(folder):
    """Plant synthetic skills/synced and skills/.trash folders outside the worker home. Return a listing."""
    for skill in ("synced/docx", ".trash/pdf"):
        (folder / skill).mkdir(parents=True)
        (folder / skill / "SKILL.md").write_text("---\nname: synthetic\n---\n")
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))


@pytest.mark.parametrize("kind", ["file", "link"])
def test_readiness_refuses_a_trash_that_is_not_a_real_folder(ready_claude_home, kind):
    """Claude Code moves skills to a .trash folder. A file or link there is not its own, and setup cannot remove it."""
    outside = ready_claude_home.parent / "outside"
    listing = outside_skills(outside)
    trash = ready_claude_home / "skills" / setup.TRASH
    trash.parent.mkdir()
    trash.symlink_to(outside / setup.TRASH) if kind == "link" else trash.write_text("synthetic\n")
    with pytest.raises(setup.HomeNotReady, match=r"holds user skills \['\.trash'\]"):
        setup.require_ready_home()
    assert trash.is_symlink() if kind == "link" else trash.read_text() == "synthetic\n"
    assert sorted(path.relative_to(outside).as_posix() for path in outside.rglob("*")) == listing


AUTH_OVERRIDES = {"ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_AUTH_TOKEN": "test", "CLAUDE_CODE_OAUTH_TOKEN": "test",
                  "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_BASE_URL": "https://proxy.test"}


def test_claude_commands_use_only_the_worker_home_login(tmp_path, monkeypatch):
    for key, value in AUTH_OVERRIDES.items():
        monkeypatch.setenv(key, value)
    seen = []

    def run(cmd, **kw):
        seen.append(kw["env"])
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "0")  # a terminal that would add its hooks
    setup.claude_cli(tmp_path, "auth", "status", "--json")
    assert seen[0]["CLAUDE_CONFIG_DIR"] == str(tmp_path) and seen[0]["PATH"] == os.environ["PATH"]
    assert not AUTH_OVERRIDES.keys() & seen[0].keys()
    assert seen[0]["CMUX_CLAUDE_HOOKS_DISABLED"] == "1"


PSTACK_STACK = {"row": [{"tool": "pstack", "kind": "plugin", "version": "1.2.3",
                         "source": "https://example.org/cursor-plugins.git", "marketplace_ref": "a" * 40}]}


def read_denied(path, rules):
    """Whether a Read deny rule covers path, as Claude Code reads it: ~/ is HOME, // is the root."""
    for rule in rules:
        if not rule.startswith("Read("):
            continue
        pattern = rule[len("Read("):-1]
        if pattern.startswith("~/"):
            pattern = f"{Path.home()}/{pattern[2:]}"
        elif pattern.startswith("//"):
            pattern = pattern[1:]
        else:
            continue
        if str(path) == pattern or (pattern.endswith("/**") and path.is_relative_to(pattern[:-3])):
            return True
    return False


def test_worker_settings_deny_the_git_and_gh_stores_the_launcher_uses(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for key in ("XDG_CONFIG_HOME", "GH_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    defaults = [Path.home() / ".config/git/credentials", Path.home() / ".config/gh/hosts.yml"]
    moved = [tmp_path / "xdg/git/credentials", tmp_path / "xdg/gh/hosts.yml", tmp_path / "gh config/hosts.yml"]
    for path in defaults + moved:  # synthetic credential stores
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic\n")
    assert all(read_denied(path, setup.policy(PSTACK_STACK)["permissions"]["deny"]) for path in defaults)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh config"))
    deny = setup.policy(PSTACK_STACK)["permissions"]["deny"]
    assert [path for path in defaults + moved if not read_denied(path, deny)] == []
    assert not read_denied(tmp_path / "xdg/other/config", deny)


def test_readiness_check_never_creates_a_missing_home(ready_claude_home, monkeypatch):
    calls = []
    monkeypatch.setattr(setup, "claude_cli", lambda *args, **kw: calls.append(args))
    (ready_claude_home / "settings.json").unlink()
    (ready_claude_home / setup.RULE).unlink()
    (ready_claude_home / "rules").rmdir()
    ready_claude_home.rmdir()
    with pytest.raises(setup.HomeNotReady, match="missing"):
        setup.require_ready_home()
    assert not ready_claude_home.exists() and not calls


def fake_claude(home, market, calls, owner):
    """Emulate the claude plugin commands on files, as Claude Code 2.1.339 does.

    plugin list enables the claude.ai plugins that a logged-in run downloaded to plugins/synced/<org>_<id>/<name>,
    unless settings.json turns plugin sync off.
    """
    state = home / "fake-plugins.json"

    def run(cmd, **kw):
        assert cmd[0] == "claude" and Path(kw["env"]["CLAUDE_CONFIG_DIR"]) == home and home.is_dir()
        assert os.environ["CLAUDE_CONFIG_DIR"] == str(owner)
        calls.append(cmd[1:])
        data = json.loads(state.read_text()) if state.exists() else {"market": None, "plugins": []}
        out = ""
        if cmd[1:4] == ["plugin", "marketplace", "list"]:
            out = json.dumps([] if not data["market"] else [
                {"name": "cursor-plugins", "url": data["market"][0], "ref": data["market"][1],
                 "installLocation": str(market)}])
        elif cmd[1:4] == ["plugin", "marketplace", "add"]:
            url, ref = cmd[4].split("#")
            if data["market"] and data["market"] != [url, ref]:
                raise subprocess.CalledProcessError(1, cmd, stderr="its source doesn't match")
            data["market"] = [url, ref]
        elif cmd[1:4] == ["plugin", "marketplace", "remove"]:
            data = {"market": None, "plugins": []}
        elif cmd[1:3] == ["plugin", "install"]:
            manifest = market / "harness/pstack/claude-code/.claude-plugin/plugin.json"
            data["plugins"] = [{"id": cmd[3], "version": json.loads(manifest.read_text())["version"], "enabled": True}]
        elif cmd[1:3] == ["plugin", "list"]:
            settings = home / "settings.json"
            sync = not settings.exists() or json.loads(settings.read_text()).get("syncClaudeAiPlugins") is not False
            synced = [{"id": f"{path.name}@synced", "version": "1.0.0", "enabled": True}
                      for path in sorted(home.glob("plugins/synced/*/*")) if sync and path.is_dir()]
            out = json.dumps(data["plugins"] + synced)
        else:
            pytest.fail(f"unexpected command {cmd}")
        state.write_text(json.dumps(data))
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def test_setup_installs_only_pinned_pstack_and_writes_rule_and_settings(tmp_path, monkeypatch, capsys):
    home = tmp_path / "worker home"
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = tmp_path / ".claude"
    owner.mkdir()
    (owner / "settings.json").write_text('{"owner": true}')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(owner))
    market = tmp_path / "market"
    manifest = market / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": "1.2.3"}))
    stack = tmp_path / "stack.toml"
    source = "https://example.org/cursor-plugins.git"
    codex_home = tmp_path / "codex workers"
    text = f'''worker_claude_home = "{home}"
worker_codex_home = "{codex_home}"
claude_max_workers = 2
[[row]]
tool = "pstack"
kind = "plugin"
source = "{source}"
marketplace_ref = "{'a' * 40}"
version = "1.2.3"
'''
    stack.write_text(text)
    calls = []
    monkeypatch.setattr(subprocess, "run", fake_claude(home, market, calls, owner))

    for first_run in (True, False):
        assert setup.main(["--stack", str(stack)]) == 0
        assert shlex.split(capsys.readouterr().out.strip()) == [f"CLAUDE_CONFIG_DIR={home}", "claude", "auth", "login"]
        assert (home / "rules/pstack-models.md").read_bytes() == setup.TEMPLATE.read_bytes()
        settings = json.loads((home / "settings.json").read_text())
        assert settings["sandbox"]["enabled"] is True and settings["sandbox"]["allowUnsandboxedCommands"] is False
        assert settings["sandbox"]["network"]["allowedDomains"] == ["*"]
        assert settings["syncClaudeAiSkills"] is False and settings["syncClaudeAiPlugins"] is False
        assert not (home / "skills/synced").exists() and not (home / "skills/.trash").exists()
        permissions = settings["permissions"]
        assert permissions["allow"] == ["Bash"] and permissions["defaultMode"] == "acceptEdits"
        assert "additionalDirectories" not in permissions
        assert {"Bash(git push *)", "Bash(rm -rf *)", "Bash(gh pr merge *)"} <= set(permissions["deny"])
        assert {"Read(~/.ssh/**)", "Read(~/.config/gh/**)", "Read(~/.git-credentials)", "Read(~/.netrc)",
                "Read(~/.config/git/credentials)", "Read(~/.claude/**)", "Read(~/.codex/**)",
                "Read(~/Library/Keychains/**)", f"Read(/{codex_home}/**)"} <= set(permissions["deny"])
        # The kit writes the whole file, including what `claude plugin` writes for the pinned plugin.
        assert settings == setup.policy(tomllib.loads(text))
        assert settings["enabledPlugins"] == {setup.PSTACK: True}
        assert settings["extraKnownMarketplaces"] == {
            "cursor-plugins": {"source": {"source": "git", "url": source, "ref": "a" * 40}}}
        if first_run:  # keys from an older setup or by hand, which could restore a token or run a command
            settings |= {"env": {"GH_TOKEN": "restored"}, "hooks": {"Stop": [{"hooks": []}]},
                         "enabledPlugins": {setup.PSTACK: True, "other@market": True}}
            settings["permissions"]["additionalDirectories"] = ["/old/grant"]
            (home / "settings.json").write_text(json.dumps(settings))
            # claude.ai skills that a logged-in run downloaded before setup turned sync off
            for skill in ("skills/synced/docx", "skills/.trash/pdf"):
                (home / skill).mkdir(parents=True)
                (home / skill / "SKILL.md").write_text("---\nname: synthetic\n---\n")
    installs = [c for c in calls if c[:2] == ["plugin", "install"]]
    assert installs and all(c[2] == setup.PSTACK for c in installs)
    assert ["plugin", "marketplace", "add", f"{source}#{'a' * 40}", "--json"] in calls
    assert (owner / "settings.json").read_text() == '{"owner": true}'
    assert [p.name for p in owner.iterdir()] == ["settings.json"]

    calls.clear()
    stack.write_text(text.replace("a" * 40, "b" * 40))
    assert setup.main(["--stack", str(stack)]) == 0
    capsys.readouterr()
    order = [c[:3] for c in calls if c[:2] == ["plugin", "marketplace"] and c[2] != "list"]
    assert order == [["plugin", "marketplace", "remove"], ["plugin", "marketplace", "add"]]

    calls.clear()
    manifest.write_text(json.dumps({"version": "1.2.4"}))
    assert setup.main(["--stack", str(stack)]) == 1
    assert not any(c[:2] == ["plugin", "install"] for c in calls)
    message = capsys.readouterr()
    assert "marketplace provides 1.2.4" in message.err and "claude auth login" not in message.out


def test_setup_refuses_a_home_inside_the_owner_codex_home_before_any_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = tmp_path / ".codex"
    owner.mkdir()
    stack = tmp_path / "stack.toml"
    stack.write_text('worker_claude_home = "~/.codex"\n')
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: pytest.fail(f"ran {args}"))
    assert setup.main(["--stack", str(stack)]) == 1
    assert "worker_claude_home must be separate from" in capsys.readouterr().err
    assert list(owner.iterdir()) == []


@pytest.mark.parametrize("link", ["plugins/cache", "plugins/cache/cursor-plugins", "plugins/marketplaces",
                                  "plugins/known_marketplaces.json", "plugins/installed_plugins.json"])
def test_setup_refuses_a_home_whose_plugin_destinations_leave_it(tmp_path, monkeypatch, capsys, link):
    monkeypatch.setenv("HOME", str(tmp_path))
    personal = tmp_path / ".claude" / link  # the owner's own plugin installation
    personal.parent.mkdir(parents=True)
    personal.write_text("owner") if personal.suffix else personal.mkdir()
    home = tmp_path / "worker home"
    (home / link).parent.mkdir(parents=True)
    (home / link).symlink_to(personal)
    stack = tmp_path / "stack.toml"
    stack.write_text(f'worker_claude_home = "{home}"\n')
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: pytest.fail(f"ran {args}"))
    assert setup.main(["--stack", str(stack)]) == 1
    assert "must stay inside worker_claude_home" in capsys.readouterr().err
    assert (personal.read_text() == "owner") if personal.suffix else list(personal.iterdir()) == []


def fake_setup(tmp_path, monkeypatch, home):
    """Give setup a synthetic pstack 1.2.3 marketplace. Return the fake claude commands for home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = tmp_path / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(owner))
    market = tmp_path / "market"
    manifest = market / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": "1.2.3"}))
    return fake_claude(home, market, [], owner)


def test_setup_readies_a_home_that_synced_claude_ai_plugins(tmp_path, monkeypatch):
    """Before the kit turned plugin sync off, a logged-in run downloaded and enabled the account's plugins."""
    home = tmp_path / "worker home"
    stack = PSTACK_STACK | {"worker_claude_home": str(home)}
    monkeypatch.setattr(subprocess, "run", fake_setup(tmp_path, monkeypatch, home))
    for plugin in ("data", "finance"):
        (home / "plugins/synced/org_1" / plugin).mkdir(parents=True)
    older = setup.policy(stack)
    del older["syncClaudeAiPlugins"]
    (home / "settings.json").write_text(json.dumps(older))

    def enabled():
        return [p["id"] for p in json.loads(setup.claude_cli(home, "plugin", "list", "--json")) if p["enabled"]]
    assert enabled() == ["data@synced", "finance@synced"]
    assert setup.prepare(stack) == home
    assert enabled() == [setup.PSTACK]
    assert setup.check_files(home, stack) + setup.check_plugins(home, "1.2.3") == []


@pytest.mark.parametrize("link", ["skills", "skills/.trash"])
def test_setup_removes_no_skills_through_a_link_that_a_claude_command_planted(tmp_path, monkeypatch, link):
    """worker_home() checks for links before the claude commands run. Setup must not follow one planted after it."""
    home, outside = tmp_path / "worker home", tmp_path / "outside"
    listing = outside_skills(outside)
    fake = fake_setup(tmp_path, monkeypatch, home)

    def run(cmd, **kw):
        if cmd[1:3] == ["plugin", "install"]:
            (home / link).parent.mkdir(exist_ok=True)
            (home / link).symlink_to(outside.joinpath(*Path(link).parts[1:]))
        return fake(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    refusal = {"skills": f"{home / 'skills'} must be a real folder", "skills/.trash": "holds user skills ['.trash']"}
    with pytest.raises(ValueError, match=re.escape(refusal[link])):
        setup.prepare(PSTACK_STACK | {"worker_claude_home": str(home)})
    assert sorted(path.relative_to(outside).as_posix() for path in outside.rglob("*")) == listing


def test_setup_writes_no_rule_through_a_link_that_a_claude_command_planted(tmp_path, monkeypatch):
    home, outside = tmp_path / "worker home", tmp_path / "outside"
    outside.mkdir()
    fake = fake_setup(tmp_path, monkeypatch, home)

    def run(cmd, **kw):
        if cmd[1:3] == ["plugin", "install"]:
            (home / setup.RULE.parent).symlink_to(outside)
        return fake(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(OSError):
        setup.prepare(PSTACK_STACK | {"worker_claude_home": str(home)})
    assert list(outside.iterdir()) == []


def test_setup_works_only_in_the_opened_home_when_a_parent_of_the_home_is_replaced(tmp_path, monkeypatch):
    """A claude command replaces the home's parent with a link to another folder until the next command runs."""
    parent, moved, other = tmp_path / "parent", tmp_path / "moved parent", tmp_path / "other"
    home = parent / "worker home"
    away = other / home.name
    outside_skills(away / "skills")
    listing = sorted(path.relative_to(away).as_posix() for path in away.rglob("*"))
    stack = PSTACK_STACK | {"worker_claude_home": str(home)}
    fake = fake_setup(tmp_path, monkeypatch, home)

    def run(cmd, **kw):
        if parent.is_symlink():
            parent.unlink()
            moved.rename(parent)
        result = fake(cmd, **kw)
        if cmd[1:3] == ["plugin", "install"]:
            parent.rename(moved)
            parent.symlink_to(other)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert setup.prepare(stack) == home
    assert sorted(path.relative_to(away).as_posix() for path in away.rglob("*")) == listing
    assert setup.check_files(home, stack) == []


def test_setup_removes_only_the_exact_skill_folder_names(tmp_path, monkeypatch):
    """On a case-insensitive file system, a lookup of synced finds Synced. Setup leaves it for the check to report."""
    home = tmp_path / "worker home"
    skills = home / "skills"
    for skill in ("Synced/docx", ".Trash/pdf"):
        (skills / skill).mkdir(parents=True)
    if not (skills / "synced").exists():  # a case-sensitive file system holds the exact names beside them
        for skill in ("synced/docx", ".trash/pdf"):
            (skills / skill).mkdir(parents=True)
    monkeypatch.setattr(subprocess, "run", fake_setup(tmp_path, monkeypatch, home))
    with pytest.raises(ValueError, match=re.escape("holds user skills ['.Trash', 'Synced']")):
        setup.prepare(PSTACK_STACK | {"worker_claude_home": str(home)})
    assert sorted(path.relative_to(skills).as_posix() for path in skills.rglob("*")) == [
        ".Trash", ".Trash/pdf", "Synced", "Synced/docx"]


def test_slot_cap_spans_processes_and_waits_instead_of_failing(ready_claude_home):
    stack = setup_codex_home.STACK_PATH
    stack.write_text(stack.read_text().replace("claude_max_workers = 2", "claude_max_workers = 1"))
    holder = subprocess.Popen([sys.executable, "-c", f'''
import sys
from pathlib import Path
sys.path.insert(0, {str(WORKERS)!r})
import setup_codex_home, setup_claude_home
setup_codex_home.STACK_PATH = Path({str(stack)!r})
with setup_claude_home.slot():
    print("held", flush=True)
    sys.stdin.read()
'''], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        acquired = threading.Event()

        def wait_for_slot():
            with setup.slot():
                acquired.set()
        waiter = threading.Thread(target=wait_for_slot)
        waiter.start()
        assert not acquired.wait(0.3)
        holder.stdin.close()
        assert acquired.wait(5)
        waiter.join(5)
    finally:
        holder.kill()
        holder.wait()
    assert held_slots(ready_claude_home) == 0
