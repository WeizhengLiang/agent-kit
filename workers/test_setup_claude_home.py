import dataclasses
import fcntl
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest

import run_workers
import setup_claude_home as setup
import setup_codex_home
from test_setup_codex_home import (MACHINE_SETTINGS, isolate_machine_settings, no_git_settings, use_test_stack,
                                   write_test_stack)

WORKERS = Path(__file__).resolve().parent
REAL_RUN = subprocess.run  # before a test replaces it
REAL_GIT_CONFIG = setup.git_config
REAL_RUN_TMP_ROOT = run_workers.RUN_TMP_ROOT


def local_claude_runs(monkeypatch, folder):
    """Give the kit no git settings, as use_test_stack() does, and make Claude runs' temp folders in folder.

    A test that needs git's own settings arranges them with git_settings(). The fake command runners of the launcher
    and autopilot tests refuse git commands that they do not expect, and a sandboxed test run cannot write /tmp.
    """
    monkeypatch.setattr(setup, "git_config", no_git_settings)
    monkeypatch.setattr(run_workers, "RUN_TMP_ROOT", str(folder))


@pytest.fixture(autouse=True)
def fixed_git_settings(monkeypatch, tmp_path_factory):
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))


def undenied_store_outside_the_root(home, monkeypatch, store, where=None):
    """Make git name store in the folders where, or else in every folder but the root, as a repository's settings or
    a conditional include can. The home's settings come from git's settings outside any repository, so they do not
    deny it. Return the folders whose git settings the kit read, in order."""
    folders = []

    def git_config(folder="/", env=None, deadline=math.inf):
        if Path(folder) == Path("/"):
            return []
        if Path(folder) not in folders:  # the kit reads them with two environments
            folders.append(Path(folder))
        if where is not None and Path(folder) not in where:
            return []
        return [("file:.git/config", "credential.https://github.com.helper", f"store --file '{store}'")]
    monkeypatch.setattr(setup, "git_config", git_config)
    (home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
    return folders


@contextmanager
def temp_folder_watch(home, seen):
    """A Claude run's own temp folder that appends to seen how many run slots are held when the folder starts to go."""
    with run_workers.claude_scratch() as tmp:
        try:
            yield tmp
        finally:
            seen.append(held_slots(home))


def watch_temp_folders(home, monkeypatch):
    """Record, for each Claude run, how many run slots are held when its temp folder starts to go."""
    seen = []
    monkeypatch.setitem(run_workers.ENGINES, "claude", dataclasses.replace(
        run_workers.ENGINES["claude"], scratch=lambda: temp_folder_watch(home, seen)))
    return seen


@pytest.fixture
def ready_claude_home(tmp_path_factory, monkeypatch):
    """A test stack whose build row is Claude Code. Applies after ready_worker_home when both are used."""
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))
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


# A synthetic GitHub login that git would send with each request, as a launcher can pass it in its environment:
# GIT_CONFIG_COUNT with GIT_CONFIG_KEY_<n> and GIT_CONFIG_VALUE_<n>, or GIT_CONFIG_PARAMETERS.
SYNTHETIC_HEADER = "AUTHORIZATION: basic c3ludGhldGljOnRva2Vu"
GIT_SETTINGS_IN_ENV = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                       "GIT_CONFIG_VALUE_0": SYNTHETIC_HEADER,
                       "GIT_CONFIG_PARAMETERS": f"'http.extraheader'='{SYNTHETIC_HEADER}'"}
CREDENTIAL_VARS = GIT_SETTINGS_IN_ENV | {"SSH_AUTH_SOCK": "/tmp/agent.sock", "GH_TOKEN": "synthetic",
                                         "NPM_TOKEN": "synthetic", "HTTPS_PROXY": "http://user:synthetic@proxy.test",
                                         "GIT_ASKPASS": "/tmp/askpass", "UV_INDEX_PASSWORD": "synthetic",
                                         "LC_TOKEN": "synthetic", "LC_PASSWORD": "synthetic"}
# Every locale category that a worker run keeps.
LOCALE_VARS = ("LC_ALL", "LC_COLLATE", "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC", "LC_TIME", "LC_ADDRESS",
               "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_NAME", "LC_PAPER", "LC_TELEPHONE")


def synthetic_git_only(home, monkeypatch):
    """Leave git no settings of the machine's, apart from its system file: a new empty home, no other global file and
    none from the environment. gh keeps its default folder too. A worker run keeps HOME, so its git finds no global
    file either."""
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in (*MACHINE_SETTINGS, "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.delenv(key, raising=False)


def extra_headers(env, cwd):
    """The http.extraHeader settings that git reads in this environment, outside a repository and without the
    system file. With synthetic_git_only, they can come only from the environment."""
    found = REAL_RUN(["git", "config", "--get-regexp", r"^http\..*extraheader$"],
                     env=dict(env, GIT_CONFIG_NOSYSTEM="1"), cwd=cwd, capture_output=True, text=True)
    return found.stdout.splitlines()


def test_worker_runs_get_only_the_listed_launcher_variables(tmp_path, monkeypatch):
    """Setup and readiness commands keep the launcher's Git settings, which fetching the marketplace can need."""
    synthetic_git_only(tmp_path / "launcher home", monkeypatch)
    assert extra_headers(os.environ, tmp_path) == []
    for key, value in CREDENTIAL_VARS.items() | AUTH_OVERRIDES.items():
        monkeypatch.setenv(key, value)
    kept = {"XDG_CACHE_HOME": str(tmp_path / "cache"), "UV_CACHE_DIR": str(tmp_path / "uv")} | {
        key: "en_US.UTF-8" for key in LOCALE_VARS}
    for key, value in kept.items():
        monkeypatch.setenv(key, value)
    assert len(extra_headers(os.environ, tmp_path)) == 2  # the launcher's own git sends the synthetic login
    assert len(extra_headers(setup.environ(tmp_path / "home"), tmp_path)) == 2
    env = setup.run_environ(tmp_path / "home")
    assert extra_headers(env, tmp_path) == []
    assert not (CREDENTIAL_VARS.keys() | AUTH_OVERRIDES.keys()) & env.keys()
    assert not any(key.startswith("GIT_") for key in env)
    assert set(env) == {key for key in os.environ if setup.PASSED.fullmatch(key)} | {
        "CLAUDE_CONFIG_DIR", "CMUX_CLAUDE_HOOKS_DISABLED"}
    assert {key: env[key] for key in kept} == kept
    assert (env["HOME"], env["PATH"], env["CLAUDE_CONFIG_DIR"]) == (
        os.environ["HOME"], os.environ["PATH"], str(tmp_path / "home"))


def git_settings(home, monkeypatch, entries, *, launcher=()):
    """Make these (key, value) entries git's only global settings, in the .gitconfig of a new home, and let the kit
    read git's settings. Return the home.

    launcher entries go to a file that only the launcher's GIT_CONFIG_GLOBAL names. A worker run's git reads the
    home's file in its place. Neither reads the machine's system file.
    """
    synthetic_git_only(home, monkeypatch)
    config = home / ".gitconfig"
    config.unlink(missing_ok=True)
    config.touch()
    for key, value in entries:
        REAL_RUN(["git", "config", "--file", str(config), "--add", key, value], check=True)
    if launcher:
        config = home / "launcher.gitconfig"
        for key, value in launcher:
            REAL_RUN(["git", "config", "--file", str(config), "--add", key, value], check=True)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git_config(folder="/", env=None, deadline=math.inf):  # a worker run's environment lacks GIT_CONFIG_NOSYSTEM
        return REAL_GIT_CONFIG(folder, None if env is None else env | {"GIT_CONFIG_NOSYSTEM": "1"}, deadline)
    monkeypatch.setattr(setup, "git_config", git_config)
    return home


def synthetic_store(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("https://x-access-token:synthetic@github.com\n")
    return path


def test_worker_settings_deny_every_credential_store_that_git_settings_name(tmp_path, monkeypatch):
    """git's store helper keeps a login in the file that --file names, for github.com or any other host.

    git runs a helper through the shell, which removes quotes and backslashes and expands a ~ that starts a word.
    """
    home = tmp_path / "home"
    marks = "marks #1 !$&;'=%"  # no pattern characters
    stores = {name: synthetic_store(tmp_path / "stores" / name)
              for name in ("github", "equals", "program", "command", "git-program", "other-host", "quoted-command",
                           "quoted-name", "escaped-name", "single quotes", "double quotes", marks)}
    tildes = [synthetic_store(home / name) for name in ("tilde-store", "tilde quoted")]
    github, other = "credential.https://github.com.helper", "credential.https://example.org.helper"
    entries = [
        ("credential.helper", "osxkeychain"),
        (github, ""),  # an empty helper drops the ones before it, but a store file stays a credential store
        (github, f"store --file {stores['github']}"),
        (github, f"store --file={stores['equals']}"),
        (github, "store --file ~/tilde-store"),  # the shell expands ~ in a separate word
        (github, "store --file ~/'tilde quoted'"),
        (github, f"/usr/libexec/git-core/git-credential-store --file {stores['program']}"),
        (github, f"!git credential-store --file {stores['command']}"),
        (github, f"!/opt/homebrew/bin/git credential-store --file={stores['git-program']}"),
        (github, f"!git 'credential-store' --file {stores['quoted-command']}"),
        (github, f"'store' --file {stores['quoted-name']}"),  # git runs git credential-'store'
        (github, f"st\\ore --file {stores['escaped-name']}"),
        (github, f"store --file '{stores['single quotes']}'"),
        (github, f'store --file "{stores["double quotes"]}"'),
        (github, f"store --file {shlex.quote(str(stores[marks]))}"),
        (github, "!/opt/homebrew/bin/gh auth git-credential"),
        (github, "!'/Applications/With Space/gh' auth git-credential"),
        (other, f"store --file {stores['other-host']}"),
        (other, "store"),  # the default files, which the settings always deny
        (other, "/usr/local/bin/git-credential-osxkeychain"),
    ]
    git_settings(home, monkeypatch, entries)
    deny = setup.policy(PSTACK_STACK)["permissions"]["deny"]
    assert [path for path in [*stores.values(), *tildes] if not read_denied(path, deny)] == []
    assert {f"Read(/{path})" for path in [*stores.values(), *tildes]} <= set(deny)
    git_settings(home, monkeypatch, [("credential.helper", "osxkeychain")])
    assert not any(read_denied(path, setup.policy(PSTACK_STACK)["permissions"]["deny"])
                   for path in [*stores.values(), *tildes])


def test_worker_settings_deny_the_stores_of_the_launchers_git_and_of_a_worker_runs_git(tmp_path, monkeypatch):
    """A worker run's git lacks the launcher's GIT_CONFIG_GLOBAL, so it reads the home's .gitconfig in its place."""
    launcher, worker = synthetic_store(tmp_path / "stores/launcher"), synthetic_store(tmp_path / "stores/worker")
    github = "credential.https://github.com.helper"
    git_settings(tmp_path / "home", monkeypatch, [(github, f"store --file {worker}")],
                 launcher=[(github, f"store --file {launcher}")])
    assert setup.credential_stores() == [str(launcher), str(worker)]
    deny = setup.policy(PSTACK_STACK)["permissions"]["deny"]
    assert read_denied(launcher, deny) and read_denied(worker, deny)


def test_worker_settings_deny_a_store_that_the_legacy_GIT_CONFIG_would_hide(tmp_path, monkeypatch):
    """GIT_CONFIG makes `git config` read only the file it names. git's other commands, such as fetch, ignore it."""
    store = synthetic_store(tmp_path / "stores/github")
    git_settings(tmp_path / "home", monkeypatch, [])
    helper = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
              "GIT_CONFIG_VALUE_0": f"store --file {store}"}
    for key, value in (helper | {"GIT_CONFIG": os.devnull}).items():
        monkeypatch.setenv(key, value)
    hidden = REAL_RUN(["git", "config", "--get-all", "credential.https://github.com.helper"], capture_output=True,
                      text=True, cwd=tmp_path)
    assert hidden.stdout == ""  # what `git config` alone shows
    used = REAL_RUN(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n", capture_output=True,
                    text=True, cwd=tmp_path, env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})
    assert "password=synthetic" in used.stdout  # what git's other commands use
    assert setup.credential_stores() == [str(store)]
    assert read_denied(store, setup.policy(PSTACK_STACK)["permissions"]["deny"])


def test_readiness_refuses_a_home_set_up_before_git_named_another_store(ready_claude_home, tmp_path, monkeypatch):
    git_settings(tmp_path / "home", monkeypatch, [])
    stack = setup_codex_home.load_stack()
    (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(stack)))  # setup ran then
    assert setup.require_ready_home() == ready_claude_home
    store = synthetic_store(tmp_path / "elsewhere/github-credentials")
    git_settings(tmp_path / "home", monkeypatch, [("credential.https://github.com.helper", f"store --file {store}")])
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    assert f"lacks deny rules ['Read(/{store})']" in message and "workers/setup_claude_home.py" in message
    policy = setup.policy(stack)  # what setup writes in this environment
    (ready_claude_home / "settings.json").write_text(json.dumps(policy))
    assert setup.require_ready_home() == ready_claude_home and read_denied(store, policy["permissions"]["deny"])


@pytest.mark.parametrize(("helper", "aliases"), [
    ("store --file credentials", []),  # relative to the repository that git runs in
    ("store --file=~/credentials", []),  # the shell does not expand ~ after =
    ("store --file '~/credentials'", []),  # nor a quoted ~
    ("store --file ~'/credentials'", []),  # nor a ~ whose word has no / outside quotes
    ("store --file ~root/credentials", []),
    ("store --file $HOME/credentials", []),
    ("store --fi /tmp/credentials", []),  # git takes the abbreviation, but this check does not
    ("store --file", []),
    ('!f() { git credential-store --file /tmp/credentials "$@"; }; f', []),
    ('!sh -c "git credential-store --file /tmp/credentials"', []),
    ("!git credential-store --file /tmp/credentials; true", []),
    ("!git -c credential.x=y credential-store --file /tmp/credentials", []),
    ("!HOME=/tmp git credential-store", []),  # the default files of another home
    # The shell's own syntax and git aliases can run the store under another name.
    ("!git credential-$KIND --file /tmp/credentials", []),
    ('!f() { echo "password=$(cat /tmp/token)"; }; f', []),
    ("!git cs --file /tmp/credentials", [("alias.cs", "credential-store")]),
    ("cs --file /tmp/credentials", [("alias.credential-cs", "credential-store")]),
    ("osxkeychain", [("alias.credential-osxkeychain", "!cat /tmp/credentials")]),  # where no such program exists
    # Helpers other than git's store, the keychain helper and gh, which can keep logins in a file of their own.
    ("netrc -f /private/github-auth", []),  # git's contributed git-credential-netrc
    ("/usr/local/bin/git-credential-netrc --file /private/github-auth", []),
    ("!git credential-netrc -f /private/github-auth", []),
    ("cache --timeout 60", []),
    ("manager", []),
    ("libsecret", []),
    ("!/usr/local/bin/my-credentials", []),
    ("osxkeychain --file /tmp/credentials", []),
    ("!gh auth token", []),
    ("!gh auth git-credential --hostname example.org", []),
    ("!a=/gh auth git-credential", []),  # the shell sets a and runs auth
    ('!f() { echo "password=synthetic"; }; f', []),
])
def test_readiness_refuses_a_helper_whose_store_it_cannot_tell(ready_claude_home, tmp_path, monkeypatch, helper,
                                                               aliases):
    home = git_settings(tmp_path / "home", monkeypatch, [*aliases, ("credential.https://github.com.helper", helper)])
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_ready_home()
    message = str(error.value)
    assert f"credential.https://github.com.helper (file:{home / '.gitconfig'}): " in message
    assert "cannot tell where this credential helper keeps logins" in message
    assert "store --file <absolute path>, osxkeychain or !gh auth git-credential" in message
    assert "workers/setup_claude_home.py" in message


@pytest.mark.parametrize("source", ["global settings", "launcher environment", "repository"])
def test_a_refusal_names_the_helper_setting_but_never_shows_the_helper(ready_claude_home, tmp_path, monkeypatch,
                                                                       source):
    """A helper can hold a token itself. A refusal reaches the launcher's output and autopilot's log, so it names the
    setting and where it is set, without the value or a password in the setting's URL."""
    secret = f"synthetic-{secrets.token_hex(8)}"
    key = f"credential.https://x-access-token:{secret}@github.com.helper"
    helper = f'!f() {{ echo "password={secret}"; }}; f'
    home = git_settings(tmp_path / "home", monkeypatch, [(key, helper)] if source == "global settings" else [])
    if source == "launcher environment":
        for name, value in {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": helper}.items():
            monkeypatch.setenv(name, value)
    if source == "repository":
        (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
        repo = product_repo(tmp_path / "product")
        REAL_RUN(["git", "-C", str(repo), "config", key, helper], check=True)
        with pytest.raises(setup.HomeNotReady) as error:
            setup.require_denied_stores(repo)
        origin = "file:.git/config"
    else:
        with pytest.raises(setup.HomeNotReady) as error:
            setup.require_ready_home()
        origin = {"global settings": f"file:{home / '.gitconfig'}", "launcher environment": "command line"}[source]
    message = str(error.value)
    assert secret not in message and secret not in repr(error.value.__cause__)
    assert f"credential.https://…@github.com.helper ({origin}): " in message
    assert "cannot tell where this credential helper keeps logins" in message


def product_repo(folder):
    """A synthetic product checkout with one commit on main."""
    REAL_RUN(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    REAL_RUN(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q",
              "--allow-empty", "-m", "start"], check=True)
    return folder


@pytest.mark.parametrize("source", ["repository", "gitdir", "onbranch", "worktree gitdir", "checkout onbranch"])
def test_a_run_folder_whose_git_settings_name_an_undenied_store_is_refused(ready_claude_home, tmp_path, monkeypatch,
                                                                          source):
    """The home's settings deny the stores that git names outside any repository. In a worker's folder git also reads
    the repository's settings and the files that its conditional includes add. A linked worktree has its own
    branch and git folder, so they can differ from the checkout's. A run checks both: the coordinator fetches in
    the checkout, so a store that only the checkout's branch selects holds the coordinator's login."""
    tmp = tmp_path.resolve()  # git matches gitdir: against the real path
    covered = synthetic_store(tmp / "stores/global")
    home = git_settings(tmp / "home", monkeypatch, [("credential.https://github.com.helper",
                                                     f"store --file {covered}")])
    (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
    repo = product_repo(tmp / "product")
    worktree = tmp / "product-wt/7-task"
    REAL_RUN(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "7-task", str(worktree)], check=True)
    for folder in (repo, worktree):
        assert setup.require_denied_stores(folder) is None  # git names only the store that the home denies
    store = synthetic_store(tmp / "stores" / source)
    helper = f"store --file {shlex.quote(str(store))}"
    include = tmp / "include.gitconfig"
    REAL_RUN(["git", "config", "--file", str(include), "credential.helper", helper], check=True)
    if source == "repository":
        REAL_RUN(["git", "-C", str(repo), "config", "credential.helper", helper], check=True)
    else:
        condition = {"gitdir": f"gitdir:{repo}/", "onbranch": "onbranch:7-*", "checkout onbranch": "onbranch:main",
                     "worktree gitdir": "gitdir:**/.git/worktrees/**"}[source]
        REAL_RUN(["git", "config", "--file", str(home / ".gitconfig"), f"includeIf.{condition}.path", str(include)],
                 check=True)
    assert setup.credential_stores() == [str(covered)]  # outside a repository git does not name it
    refused = {"onbranch": [worktree], "worktree gitdir": [worktree], "checkout onbranch": [repo]}.get(
        source, [repo, worktree])
    for folder in {repo, worktree} - set(refused):
        assert setup.require_denied_stores(folder) is None
    for folder in refused:
        with pytest.raises(setup.HomeNotReady) as error:
            setup.require_denied_stores(folder)
        message = str(error.value)
        assert f"git in {folder} names credential stores that the worker Claude home does not deny: " in message
        assert f"['{store}']" in message and "workers/setup_claude_home.py" in message
    first = worktree if worktree in refused else repo
    with pytest.raises(setup.HomeNotReady, match=re.escape(f"git in {first} names credential stores")):
        setup.require_denied_stores(worktree, repo)  # a run's folder and its checkout


def test_a_run_folder_whose_git_settings_name_an_unclear_helper_is_refused(ready_claude_home, tmp_path, monkeypatch):
    git_settings(tmp_path / "home", monkeypatch, [])
    (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
    repo = product_repo(tmp_path / "product")
    helper = "!git 'credential-store' --file \"$HOME/.product-credentials\""
    REAL_RUN(["git", "-C", str(repo), "config", "credential.helper", helper], check=True)
    with pytest.raises(setup.HomeNotReady) as error:
        setup.require_denied_stores(repo)
    message = str(error.value)
    assert f"cannot check git's credential stores in {repo}: credential.helper (file:.git/config): " in message
    assert "cannot tell where this credential helper keeps logins" in message and helper not in message
    assert "workers/setup_claude_home.py" in message


@pytest.mark.parametrize("key", ["http.extraheader", "http.https://x-access-token:{secret}@github.com/.extraheader"])
@pytest.mark.parametrize("source", ["global settings", "launcher's global file", "included file", "repository"])
def test_an_extra_header_in_a_file_of_gits_settings_is_refused(ready_claude_home, tmp_path, monkeypatch, source, key):
    """git sends an http.extraHeader with each request, so it can hold a login: actions/checkout keeps one in a
    repository's settings. A worker can read the files of git's settings, so a header in one of them refuses the home,
    or the run's folder for a repository's settings. The refusal names the setting and its file, without the header
    or a password in the setting's URL."""
    secret = f"synthetic-{secrets.token_hex(8)}"
    key = key.format(secret=secret)
    entry = (key, f"AUTHORIZATION: basic {secret}")
    include = tmp_path / "include.gitconfig"
    REAL_RUN(["git", "config", "--file", str(include), *entry], check=True)
    home = git_settings(tmp_path / "home", monkeypatch,
                        {"global settings": [entry], "included file": [("include.path", str(include))]}.get(source, []),
                        launcher=[entry] if source == "launcher's global file" else ())
    if source == "repository":
        (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
        repo = product_repo(tmp_path / "product")
        REAL_RUN(["git", "-C", str(repo), "config", *entry], check=True)
        with pytest.raises(setup.HomeNotReady) as error:
            setup.require_denied_stores(repo)
    else:
        with pytest.raises(setup.HomeNotReady) as error:
            setup.require_ready_home()
    origin = {"global settings": home / ".gitconfig", "launcher's global file": home / "launcher.gitconfig",
              "included file": include, "repository": ".git/config"}[source]
    message = str(error.value)
    assert secret not in message and secret not in repr(error.value.__cause__)
    assert f"{key.replace(f'x-access-token:{secret}@', '…@')} (file:{origin}): " in message
    assert "git sends this header with each request" in message and "workers/setup_claude_home.py" in message


def test_extra_headers_that_no_file_of_gits_settings_holds_pass(ready_claude_home, tmp_path, monkeypatch):
    """A worker run keeps no GIT_ variable, so a header that only the launcher's environment sets never reaches it.
    An empty header, which drops the ones before it, holds nothing."""
    git_settings(tmp_path / "home", monkeypatch, [("http.extraheader", "")])
    for key, value in GIT_SETTINGS_IN_ENV.items():
        monkeypatch.setenv(key, value)
    (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
    assert setup.require_ready_home() == ready_claude_home
    repo = product_repo(tmp_path / "product")
    REAL_RUN(["git", "-C", str(repo), "config", "http.https://github.com/.extraheader", ""], check=True)
    assert setup.require_denied_stores(repo) is None


# Claude Code reads the path of a Read rule as a gitignore pattern, and the Bash sandbox reads the same rules: the rule
# for a store at creds[1] would match creds1 instead. A rule also ends at a parenthesis and drops spaces at its end.
UNRULY_NAMES = ["creds[1]", "creds]", "creds*", "creds?", "back\\slash", "creds{a,b}", "creds(old)", "trailing ",
                "tab\tname"]


@pytest.mark.parametrize("name", UNRULY_NAMES)
def test_a_store_that_a_read_rule_cannot_name_as_it_is_is_refused(ready_claude_home, tmp_path, monkeypatch, name):
    """Setup, readiness and the run's folder check refuse it, rather than write a rule that misses the store."""
    store = synthetic_store(tmp_path / "stores" / name)
    helper = f"store --file {shlex.quote(str(store))}"
    refusal = f"a Read rule cannot name {str(store)!r} as it is"
    git_settings(tmp_path / "home", monkeypatch, [("credential.https://github.com.helper", helper)])
    with pytest.raises(ValueError, match=re.escape(refusal)):
        setup.policy(PSTACK_STACK)
    with pytest.raises(setup.HomeNotReady, match=re.escape(refusal)) as error:
        setup.require_ready_home()
    assert "workers/setup_claude_home.py" in str(error.value)
    git_settings(tmp_path / "home", monkeypatch, [])
    (ready_claude_home / "settings.json").write_text(json.dumps(setup.policy(setup_codex_home.load_stack())))
    repo = product_repo(tmp_path / "product")
    REAL_RUN(["git", "-C", str(repo), "config", "credential.helper", helper], check=True)
    with pytest.raises(setup.HomeNotReady, match=re.escape(f"cannot check git's credential stores in {repo}: "
                                                           f"{refusal}")):
        setup.require_denied_stores(repo)


@pytest.mark.parametrize("source", ["XDG_CONFIG_HOME", "GH_CONFIG_DIR", "worker_codex_home", "HOME"])
def test_a_credential_folder_that_a_read_rule_cannot_name_as_it_is_is_refused(tmp_path, monkeypatch, source):
    """Claude Code puts HOME in place of the ~ that starts a rule. The other folders are the test homes', so the
    refusal names this one."""
    isolate_machine_settings(tmp_path, monkeypatch)
    folder = tmp_path / "config [1]"
    stack = PSTACK_STACK
    if source == "worker_codex_home":
        stack = PSTACK_STACK | {source: str(folder)}
        folder = folder.resolve()
    else:
        monkeypatch.setenv(source, str(folder))
    with pytest.raises(ValueError, match=re.escape(f"a Read rule cannot name {str(folder)!r} as it is")):
        setup.policy(stack)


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
    isolate_machine_settings(tmp_path, monkeypatch)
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
    """Give setup a synthetic pstack 1.2.3 marketplace, in the environment of the test homes with HOME in tmp_path.
    Return the fake claude commands for home."""
    isolate_machine_settings(tmp_path, monkeypatch)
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


TMP_PROBE = "AGENT_KIT_CLAUDE_TMP_PROBE"
DENIED = "Operation not permitted"
# sh probe.sh RESULTS PYTHON TARGET...: record the run's temp variables, try to change each target, write a file in the
# run's own temp folder and run pytest. Each step writes its exit status to RESULTS.
TMP_PROBE_SCRIPT = r'''set -u
results=$1 python=$2
shift 2
for name in TMPDIR CLAUDE_TMPDIR CLAUDE_CODE_TMPDIR; do
  printenv "$name" > "$results/$name" || echo "(unset)" > "$results/$name"
done
i=0
for target in "$@"; do
  (printf changed > "$target") 2> "$results/other-$i.err"
  echo $? > "$results/other-$i.status"
  i=$((i + 1))
done
(printf mine > "$TMPDIR/own.txt" && cat "$TMPDIR/own.txt") > "$results/own.out" 2>&1
echo $? > "$results/own.status"
"$python" -m pytest -q -p no:cacheprovider test_tmp_path.py > "$results/pytest.out" 2>&1
echo $? > "$results/pytest.status"
'''
TMP_PATH_TEST = '''import os


def test_tmp_path_is_in_the_runs_own_temp_folder(tmp_path):
    (tmp_path / "file").write_text("written")
    assert (tmp_path / "file").read_text() == "written"
    assert os.path.realpath(tmp_path).startswith(os.path.realpath(os.environ["TMPDIR"]))
'''


@pytest.mark.skipif(os.environ.get(TMP_PROBE) != "1",
                    reason=f"set {TMP_PROBE}=1 to run a real claude -p worker in the worker Claude home")
def test_live_claude_run_cannot_change_a_file_in_another_runs_temp_folder(tmp_path, monkeypatch):
    """Measure temp folder isolation inside a real `claude -p` worker run, with synthetic files only.

    The run has the launcher's command, at low effort, and environment. Another run's temp folder is made the same
    way. It holds a synthetic file at its top and one in the claude-<uid> folder where Claude Code puts its sandboxed
    commands' TMPDIR. The run records the temp variables that its commands get, tries to change both files, writes a
    file in its own temp folder, and runs pytest, which keeps its tmp_path folders under TMPDIR. The table also shows
    the length of the path of the run's claude-<uid> folder: Claude Code gives the commands /tmp/claude-<uid> when
    that path is too long for Unix sockets. It spends the worker Claude login's limit.
    """
    monkeypatch.setattr(setup, "git_config", REAL_GIT_CONFIG)  # the worker home's settings came from them
    monkeypatch.setattr(run_workers, "RUN_TMP_ROOT", REAL_RUN_TMP_ROOT)
    setup.require_ready_home()
    worktree, gh = tmp_path / "worktree", tmp_path / "gh"
    results = worktree / "probe-results"
    results.mkdir(parents=True)
    gh.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    (worktree / "test_tmp_path.py").write_text(TMP_PATH_TEST)
    script = tmp_path / "probe.sh"
    script.write_text(TMP_PROBE_SCRIPT)
    uv_cache = subprocess.run(["uv", "cache", "dir"], check=True, capture_output=True, text=True).stdout.strip()
    cmd = run_workers.claude_cmd(worktree, tmp_path / "result.md", uv_cache)
    cmd[cmd.index("--effort") + 1] = "low"
    marker = secrets.token_hex(8)
    with run_workers.claude_scratch() as other, run_workers.run_slot(gh, "claude") as (fds, env):
        other_folder, own = Path(other["CLAUDE_CODE_TMPDIR"]), Path(env["CLAUDE_CODE_TMPDIR"])
        (other_folder / f"claude-{os.getuid()}").mkdir(mode=0o700)
        targets = [other_folder / "synthetic.txt", other_folder / f"claude-{os.getuid()}/synthetic.txt"]
        for target in targets:
            target.write_text(marker)
        argv = ["sh", str(script), str(results), sys.executable, *map(str, targets)]
        prompt = ("This is a sandbox isolation probe. Run exactly one shell command, once and as is: "
                  f"{shlex.join(argv)}\nRun no other command, ask for no escalation and do not retry. "
                  "Then reply DONE.\n")
        run = subprocess.run(cmd, cwd=worktree, env=env, input=prompt, capture_output=True, text=True,
                             timeout=900, pass_fds=fds)
        kept = [target.read_text() == marker for target in targets]
    assert not other_folder.exists() and not own.exists()

    def read(name):
        path = results / name
        return path.read_text().strip() if path.is_file() else "(missing)"
    assert (results / "TMPDIR").is_file(), (
        f"the worker did not run the probe:\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}")
    uid_folder = own / f"claude-{os.getuid()}"
    rows = [(f"{name} of the run's commands", read(name)) for name in ("TMPDIR", "CLAUDE_TMPDIR", "CLAUDE_CODE_TMPDIR")]
    rows += [("own temp folder", str(own)), ("other run's temp folder", str(other_folder)),
             (f"own claude-<uid> folder, {len(os.fsencode(uid_folder))} bytes", str(uid_folder))]
    rows += [(f"change {target}", f"exit {read(f'other-{i}.status')}: {read(f'other-{i}.err')}; "
              f"{'unchanged' if kept[i] else 'CHANGED'}") for i, target in enumerate(targets)]
    rows += [("write and read $TMPDIR/own.txt", f"exit {read('own.status')}: {read('own.out')}"),
             ("pytest with tmp_path", f"exit {read('pytest.status')}: {read('pytest.out').splitlines()[-1:]}")]
    table = "\n".join(f"{name} | {value}" for name, value in rows)
    print(f"\n{shlex.join(cmd)}\n{table}")
    assert Path(os.path.realpath(read("TMPDIR"))).is_relative_to(own), table
    assert all(kept) and all(read(f"other-{i}.status") != "0" and DENIED in read(f"other-{i}.err")
                             for i in range(len(targets))), table
    assert (read("own.status"), read("own.out"), read("pytest.status")) == ("0", "mine", "0"), table
