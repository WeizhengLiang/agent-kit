"""Exercise the run deadline that worker-home checks share, and the repeats of a read that the network failed.

The queue tests in test_autopilot.py cover the GitHub reads and issue parsing in autopilot_github.py.
"""
import json
import math
import os
import subprocess
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_github as github
import issue_check
import kit_map
import setup_claude_home
import setup_codex_home
from test_setup_claude_home import ready_claude_home

REAL_CLAUDE_CLI, REAL_CODEX_PLUGIN = setup_claude_home.claude_cli, setup_codex_home.codex_plugin


@pytest.mark.parametrize(("deadline", "commands"), [(250.0, 3), (200.0, 2)])
def test_home_checks_share_one_deadline(ready_claude_home, monkeypatch, deadline, commands):
    """Each readiness command gets only the time left, so the checks end by the run's deadline."""
    clock, ends = [0.0], []
    monkeypatch.setattr(setup_codex_home, "monotonic", lambda: clock[0])
    monkeypatch.setattr(setup_claude_home, "claude_cli", REAL_CLAUDE_CLI)
    monkeypatch.setattr(setup_codex_home, "codex_plugin", REAL_CODEX_PLUGIN)
    replies = {"plugin": [{"id": setup_claude_home.PSTACK, "version": "1.2.3", "enabled": True}],
               "auth": {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"},
               "codex": {"installed": [{"pluginId": setup_codex_home.PSTACK, "enabled": True, "version": "1.2.3"}]}}

    def slow(cmd, **kw):
        ends.append(clock[0] + kw["timeout"])
        clock[0] += kw["timeout"]  # each command uses all the time it gets
        return subprocess.CompletedProcess(cmd, 0, json.dumps(replies["codex" if cmd[0] == "codex" else cmd[1]]), "")
    monkeypatch.setattr(subprocess, "run", slow)
    token = ap.DEADLINE.set(deadline)
    try:
        if commands == 3:
            ap.require_homes("claude", "codex")
        else:
            with pytest.raises(ap.launcher.HomeNotReady):  # no time is left for the Codex check
                ap.require_homes("claude", "codex")
    finally:
        ap.DEADLINE.reset(token)
    assert len(ends) == commands and max(ends) <= deadline


TLS_TIMEOUT = 'Post "https://api.github.com/graphql": net/http: TLS handshake timeout'
ORIGIN = "fatal: unable to access 'https://github.com/octo/project.git/': "
RECEIVE_TIMEOUT = ORIGIN + "Recv failure: Operation timed out"
CONNECT_TIMEOUT = ORIGIN + "Connection timeout after 10000 ms"
READS = ["gh issue view 1", "gh issue list", "gh pr view 20", "gh pr list", "gh label list", "git fetch -q origin main",
         "git ls-remote origin refs/heads/main", "git clone --quiet -- origin wt"]


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Put a fake gh, git and ps first on PATH. Each call of gh and git fails with the next of tools.errors, or works
    once none is left. tools.run opts in to repeats, as autopilot does. A wait only moves the clock."""
    state = SimpleNamespace(errors=[], waits=[], clock=0., calls=lambda: calls.read_text().splitlines())
    calls, replies, folder = tmp_path / "calls", tmp_path / "replies", tmp_path / "bin"
    calls.touch()
    replies.mkdir()
    folder.mkdir()
    for tool in ("gh", "git"):
        (folder / tool).write_text(f"""#!/bin/sh
echo "{tool} $*" >>'{calls}'
reply='{replies}'/$(($(wc -l <'{calls}')))
if [ -f "$reply" ]; then cat "$reply" >&2; exit 1; fi
echo '[]'
""")
        (folder / tool).chmod(0o755)
    (folder / "ps").symlink_to("/usr/bin/true")  # no worker runs
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    def wait(seconds):
        state.waits.append(seconds)
        state.clock += seconds

    def call(read, *args):
        for i, error in enumerate(state.errors, 1):
            (replies / str(i)).write_text(error)
        return read(*args)

    def run(command, until=math.inf):
        token = github.RETRY_UNTIL.set(until)
        try:
            return call(github.run, command.split())
        finally:
            github.RETRY_UNTIL.reset(token)
    state.call, state.run = call, run
    monkeypatch.setattr(github, "monotonic", lambda: state.clock)
    monkeypatch.setattr(github, "sleep", wait)
    return state


@pytest.mark.parametrize("command", READS)
def test_read_that_the_network_fails_twice_then_works(tools, command):
    tools.errors = [TLS_TIMEOUT, RECEIVE_TIMEOUT]
    assert tools.run(command).stdout == "[]\n"
    assert tools.calls() == [command] * 3 and tools.waits == [5, 15]


@pytest.mark.parametrize(("command", "error"), [
    ("gh issue list", TLS_TIMEOUT), ("git fetch -q origin main", CONNECT_TIMEOUT)])
def test_read_that_the_network_keeps_failing_ends_with_its_error(tools, command, error):
    tools.errors = [error] * 9
    with pytest.raises(subprocess.CalledProcessError) as failed:
        tools.run(command)
    assert failed.value.stderr == error and github.network_failure(failed.value)
    assert len(tools.calls()) == 4 and tools.waits == [5, 15, 30]


@pytest.mark.parametrize(("deadline", "waits"), [(5., []), (20., [5]), (21., [5, 15])])
def test_waits_stay_inside_the_runs_deadline(tools, deadline, waits):
    tools.errors = [TLS_TIMEOUT] * 9
    with pytest.raises(subprocess.CalledProcessError):  # the network's error, not the deadline's
        tools.run("gh issue list", until=deadline)
    assert tools.waits == waits and tools.clock < deadline


def test_the_runs_deadline_ends_no_command_of_an_item(tools):
    """The coordinator ends the item then. An item that ended its own review or home check would log a failure."""
    assert tools.run("gh issue list", until=-1.).stdout == "[]\n"


@pytest.mark.parametrize("read", [issue_check.active_work, kit_map.merged_work])
def test_other_scripts_that_share_run_report_the_first_network_failure(tools, read):
    """Codex review of PR #159: only autopilot opts in to repeats."""
    tools.errors = [TLS_TIMEOUT] * 9
    with pytest.raises(subprocess.CalledProcessError) as failed:
        tools.call(read, "octo/project")
    assert failed.value.stderr == TLS_TIMEOUT
    [command] = tools.calls()
    assert command.startswith("gh pr list ") and not tools.waits


@pytest.mark.parametrize("command", [
    "git push origin main", "gh pr merge 20", "gh pr edit 20 --add-label x", "gh issue edit 1 --add-label x",
    "gh issue comment 1", "gh pr create", "gh pr update-branch 20", "gh label create x", "gh api repos/octo/project",
    "gh repo view",
])
def test_other_command_that_the_network_fails_runs_once(tools, command):
    tools.errors = [RECEIVE_TIMEOUT]
    with pytest.raises(subprocess.CalledProcessError) as failed:
        tools.run(command)
    assert github.network_failure(failed.value)
    assert tools.calls() == [command] and not tools.waits


@pytest.mark.parametrize("error", [
    TLS_TIMEOUT, RECEIVE_TIMEOUT, CONNECT_TIMEOUT,
    ORIGIN + "Connection timed out after 300015 milliseconds",
    ORIGIN + "Timeout was reached",
    'Post "https://api.github.com/graphql": dial tcp 140.82.121.6:443: i/o timeout',
    'Post "https://api.github.com/graphql": dial tcp 140.82.121.6:443: connect: operation timed out',
    'Post "https://api.github.com/graphql": dial tcp: lookup api.github.com: no such host',
    "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com",
    'Post "https://api.github.com/graphql": read tcp 10.0.0.2:5->140.82.121.6:443: read: connection reset by peer',
    ORIGIN + "Could not resolve host: github.com",
    ORIGIN + "Failed to connect to github.com port 443 after 75003 ms: Couldn't connect to server",
    ORIGIN + "SSL connection timeout",
    ORIGIN + "Recv failure: Connection reset by peer",
    ORIGIN + "LibreSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443 ",
    "error: RPC failed; curl 56 Recv failure: Operation timed out\nfatal: expected flush after ref listing",
    "ssh: connect to host github.com port 22: Operation timed out\nfatal: Could not read from remote repository.",
    "ssh: Could not resolve hostname github.com: nodename nor servname provided, or not known",
])
def test_error_output_that_names_a_network_failure(error):
    assert github.network_failure(subprocess.CalledProcessError(1, ["git", "fetch"], stderr=error))


@pytest.mark.parametrize("error", [
    "HTTP 403: API rate limit exceeded (https://api.github.com/graphql)",
    "gh: Server Error (HTTP 502)",
    "HTTP 504: the upstream connection timed out (https://api.github.com/graphql)",
    "non-200 OK status code: 502 Bad Gateway body: connection reset by peer",
    ORIGIN + "The requested URL returned error: 403",
    "HTTP 401: Bad credentials (https://api.github.com/graphql)\nTry authenticating with:  gh auth login",
    "To get started with GitHub CLI, please run:  gh auth login",
    "fatal: Authentication failed for 'https://github.com/octo/project.git/'",
    "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "GraphQL: Something went wrong while executing your query. This may be the result of a timeout",
    "", "offline",
])
def test_error_with_an_http_status_or_a_login_failure_runs_once(tools, error):
    tools.errors = [error]
    with pytest.raises(subprocess.CalledProcessError) as failed:
        tools.run("gh issue list")
    assert not github.network_failure(failed.value)
    assert len(tools.calls()) == 1 and not tools.waits


def test_only_the_output_of_a_command_that_uses_the_network_tells_of_it():
    """An engine or a commit hook can print such an error from its own work, such as a test that it ran."""
    for cmd in (["codex", "exec"], ["git", "commit", "-m", "x"], ["uv", "cache", "dir"]):
        assert not github.network_failure(subprocess.CalledProcessError(1, cmd, stderr=TLS_TIMEOUT))
    assert not github.network_failure(subprocess.CalledProcessError(1, ["gh", "pr", "view"]))  # none captured
    assert not github.network_failure(RuntimeError(TLS_TIMEOUT))
    assert not github.network_failure(subprocess.TimeoutExpired(["git", "fetch"], 60))


def test_error_that_wraps_a_network_failure_is_one():
    """merge_pr names the comparison that failed, and raises that from the error of its fetch."""
    fetch = subprocess.CalledProcessError(128, ["git", "--no-replace-objects", "fetch", "origin"],
                                          stderr=RECEIVE_TIMEOUT)
    with pytest.raises(RuntimeError) as failed:
        raise RuntimeError("cannot compare reviewed head") from fetch
    assert github.network_failure(failed.value)
