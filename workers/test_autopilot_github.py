"""Exercise the run deadline that worker-home checks share, and the repeats of a read that the network failed.

The queue tests in test_autopilot.py cover the GitHub reads and issue parsing in autopilot_github.py.
"""
import json
import subprocess
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_github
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


TLS = 'Get "https://api.github.com/repos/octo/project": net/http: TLS handshake timeout'
SSH_LOST = ("fatal: Could not read from remote repository.\n\nPlease make sure you have the correct access rights\n"
            "and the repository exists.")
UNREACHED = {
    "tls-handshake": TLS,
    "gh-lookup": "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com",
    "gh-no-host": 'Post "https://api.github.com/graphql": dial tcp: lookup api.github.com: no such host',
    "gh-connect": 'Post "https://api.github.com/graphql": dial tcp 140.82.112.6:443: i/o timeout',
    "gh-receive": "read tcp 10.0.0.2:5000->140.82.112.6:443: read: connection reset by peer",
    "gh-eof": 'Post "https://api.github.com/graphql": EOF',
    "git-lookup": "fatal: unable to access 'https://github.com/octo/project/': Could not resolve host: github.com",
    "git-connect": "fatal: unable to access 'https://github.com/octo/project/': Failed to connect to github.com port "
                   "443 after 7502 ms: Couldn't connect to server",
    "git-receive": "fatal: unable to access 'https://github.com/octo/project/': Recv failure: Operation timed out",
    "git-reset": "error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: early EOF",
    "ssh-lookup": f"ssh: Could not resolve hostname github.com: nodename nor servname provided\n{SSH_LOST}",
    "ssh-connect": f"ssh: connect to host github.com port 22: Operation timed out\n{SSH_LOST}",
}
ANSWERED = {
    "login": "To get started with GitHub CLI, please run:  gh auth login",
    "credentials": "HTTP 401: Bad credentials (https://api.github.com/graphql)",
    "forbidden": "gh: Resource not accessible by personal access token (HTTP 403)",
    "missing": "gh: Not Found (HTTP 404)",
    "not-resolved": "GraphQL: Could not resolve to a PullRequest with the number of 20. (repository.pullRequest)",
    "server": "HTTP 502: 502 Bad Gateway (https://api.github.com/graphql)",
    "git-password": "fatal: Authentication failed for 'https://github.com/octo/project/'",
    "git-forbidden": "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\n"
                     "send-pack: unexpected disconnect while reading sideband packet",
    "ssh-key": f"git@github.com: Permission denied (publickey).\nConnection closed by 140.82.112.4 port 22\n{SSH_LOST}",
    "other": "offline",
}
VIEW = ["gh", "issue", "view", "1", "--repo", "octo/project", "--json", "state"]
FETCH = ["git", "fetch", "-q", "origin", "main"]


@pytest.fixture
def network(monkeypatch):
    """An autopilot run whose commands fail with each error in turn, and then succeed."""
    state = SimpleNamespace(clock=0., errors=[], calls=[], waits=[])

    def run(cmd, **kw):
        state.calls.append((state.clock, cmd))
        if state.errors:
            error = state.errors.pop(0)
            raise error if isinstance(error, Exception) else subprocess.CalledProcessError(1, cmd, "", error)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(autopilot_github, "monotonic", lambda: state.clock)
    monkeypatch.setattr(autopilot_github, "sleep", lambda s: setattr(state, "clock", state.clock + s))
    token = autopilot_github.WAITING.set(state.waits.append)
    yield state
    autopilot_github.WAITING.reset(token)


@pytest.mark.parametrize("error", UNREACHED.values(), ids=UNREACHED)
@pytest.mark.parametrize("cmd", [VIEW, FETCH], ids=["read", "fetch"])
def test_a_read_that_the_network_failed_waits_and_runs_again(network, cmd, error):
    network.errors = [error] * 2
    assert autopilot_github.run(cmd).stdout == "{}"
    first, second = autopilot_github.RETRY_DELAYS_S[:2]
    assert network.calls == [(0, cmd), (first, cmd), (first + second, cmd)]
    name = " ".join(cmd[:3 if cmd[0] == "gh" else 2])
    assert network.waits == [f"trying {name} again in {delay} s: {error}" for delay in (first, second)]


def test_a_read_that_the_network_keeps_failing_gives_up_with_the_error_of_the_call(network):
    network.errors = [TLS] * 99
    with pytest.raises(subprocess.CalledProcessError) as raised:
        ap.gh("project", "issue", "list")
    assert raised.value.stderr == TLS and autopilot_github.network_failure(raised.value)
    assert len(network.calls) == 1 + len(autopilot_github.RETRY_DELAYS_S)
    assert network.clock == sum(autopilot_github.RETRY_DELAYS_S)


@pytest.mark.parametrize("error", ANSWERED.values(), ids=ANSWERED)
@pytest.mark.parametrize("cmd", [VIEW, FETCH], ids=["read", "fetch"])
def test_an_answer_that_refuses_a_read_is_no_network_failure(network, cmd, error):
    network.errors = [error]
    with pytest.raises(subprocess.CalledProcessError) as raised:
        autopilot_github.run(cmd)
    assert not autopilot_github.network_failure(raised.value)
    assert len(network.calls) == 1 and not network.waits


@pytest.mark.parametrize("cmd", [
    ["gh", "pr", "merge", "20", "--squash"], ["gh", "pr", "edit", "20", "--add-label", "needs-owner"],
    ["gh", "pr", "comment", "20", "--body", "view"], ["gh", "pr", "create"], ["gh", "pr", "update-branch", "20"],
    ["gh", "label", "create", "list"], ["gh", "api", "repos/octo/project/issues/1/comments", "-f", "body=x"],
    ["gh", "api", "repos/octo/project/issues/1", "-XDELETE"],
    ["gh", "api", "repos/octo/project/issues/1", "--method", "PATCH"], ["git", "push", "origin", "fetch"],
], ids=lambda cmd: "-".join(cmd[1:3]).replace("/", "_"))
def test_a_change_that_the_network_failed_never_runs_again(network, cmd):
    """GitHub can have made the change although its answer got lost. The error still tells of the network."""
    network.errors = [TLS]
    with pytest.raises(subprocess.CalledProcessError) as raised:
        autopilot_github.run(cmd)
    assert autopilot_github.network_failure(raised.value)
    assert len(network.calls) == 1 and not network.waits


@pytest.mark.parametrize("cmd", [
    ["gh", "api", "repos/octo/project/commits/abc/check-runs", "--paginate", "--slurp"],
    ["gh", "api", "repos/octo/project/compare/a...b", "--jq", ".status"],
    ["gh", "api", "repos/octo/project/commits/abc/check-runs", "--method", "GET", "-f", "check_name=ci"],
    ["gh", "run", "view", "123", "--log-failed"], ["git", "ls-remote", "origin", "refs/heads/main"],
    ["git", "-c", "core.hooksPath=/dev/null", "clone", "--quiet", "url", "wt"],
    ["git", "--no-replace-objects", "fetch", "origin", "abc"],
], ids=lambda cmd: "-".join(cmd[1:3]).replace("/", "_"))
def test_each_read_and_fetch_of_the_kit_is_safe_to_repeat(network, cmd):
    network.errors = [TLS]
    autopilot_github.run(cmd)
    assert len(network.calls) == 2


def test_a_local_git_command_reports_no_network_failure(network):
    """A commit hook of the product can print any error."""
    network.errors = ["pre-commit: connection refused"]
    with pytest.raises(subprocess.CalledProcessError) as raised:
        autopilot_github.run(["git", "commit", "-m", "fetch"])
    assert not autopilot_github.network_failure(raised.value) and len(network.calls) == 1


def test_a_tool_outside_an_autopilot_run_reads_once_as_before(network):
    """issue_check.py and review_eval.py share run(). Neither has a log that could tell its user of a wait."""
    token = autopilot_github.WAITING.set(None)
    try:
        network.errors = [TLS]
        with pytest.raises(subprocess.CalledProcessError):
            autopilot_github.run(VIEW)
    finally:
        autopilot_github.WAITING.reset(token)
    assert len(network.calls) == 1 and network.clock == 0


def test_a_read_never_waits_past_the_run_deadline(network):
    first, second = autopilot_github.RETRY_DELAYS_S[:2]
    token = ap.DEADLINE.set(first + second)
    network.errors = [TLS] * 99
    try:
        with pytest.raises(subprocess.CalledProcessError):  # the error of the network, not of the time limit
            autopilot_github.run(VIEW)
    finally:
        ap.DEADLINE.reset(token)
    assert [at for at, _ in network.calls] == [0, first]


@pytest.mark.parametrize(("cmd", "seconds", "lost"), [
    (VIEW, 60, True), (FETCH, 60, True), (["gh", "pr", "merge", "20"], 60, False),
    (VIEW, 12.5, False), (["git", "clone", "url", "wt"], 60, False), (["gh", "run", "view", "123", "--log"], 60, False),
    (["git", "ls-remote", "origin"], 60, False), (["git", "diff"], 60, False),
], ids=["read", "fetch", "change", "end-of-the-run", "clone", "log", "ls-remote", "local"])
def test_a_command_that_ran_out_of_time_is_left_to_the_next_poll(network, cmd, seconds, lost):
    """It already waited for a minute. Only a small read tells of the network: a clone or a log can be too large."""
    network.errors = [subprocess.TimeoutExpired(cmd, seconds)]
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        autopilot_github.run(cmd)
    assert autopilot_github.network_failure(raised.value) == lost
    assert len(network.calls) == 1 and not network.waits


def test_the_cause_of_a_wrapped_error_tells_of_the_network():
    """merge_pr.py wraps the error of the fetch for its comparison of two heads."""
    wrapped = RuntimeError("cannot compare")
    assert not autopilot_github.network_failure(wrapped)
    wrapped.__cause__ = subprocess.CalledProcessError(128, ["git", "--no-replace-objects", "fetch"], b"",
                                                      UNREACHED["git-lookup"])
    assert autopilot_github.network_failure(wrapped)
