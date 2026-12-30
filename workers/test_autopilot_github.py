"""Exercise the run deadline that worker-home checks and pushes keep, and the retry of a read after a network failure.

The queue tests in test_autopilot.py cover the GitHub reads and issue parsing in autopilot_github.py.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_github
import issue_check
import kit_map
import run_workers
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


HANDSHAKE = 'Post "https://api.github.com/graphql": net/http: TLS handshake timeout'
READ = ["gh", "pr", "list", "--repo", "octo/project"]


@pytest.fixture
def network(monkeypatch):
    """A fake clock, and a fake command that fails once with each text in errors and then works."""
    net = SimpleNamespace(clock=0., errors=[], calls=[], timeouts=[], waits=[])

    def command(cmd, **kw):
        net.calls.append(cmd)
        net.timeouts.append(kw["timeout"])
        if net.errors:
            error = net.errors.pop(0)
            raise subprocess.CalledProcessError(1, cmd, stderr=error if kw["text"] else error.encode())
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    def sleep(seconds):
        net.waits.append(seconds)
        net.clock += seconds
    monkeypatch.setattr(subprocess, "run", command)
    for module in (autopilot_github, run_workers):
        monkeypatch.setattr(module, "monotonic", lambda: net.clock)
    monkeypatch.setattr(run_workers, "sleep", sleep)
    return net


@pytest.mark.parametrize("text", [True, False])
@pytest.mark.parametrize("error", [
    HANDSHAKE, "dial tcp 140.82.121.6:443: i/o timeout", "ssh: connect to host github.com port 22: Operation timed out",
    "read tcp: Connection reset by peer", "dial tcp: lookup api.github.com: no such host",
    "fatal: unable to access 'https://github.com/octo/project.git/': Could not resolve host: github.com",
])
def test_read_that_fails_twice_then_works(network, error, text):
    network.errors = [error, error]
    assert autopilot_github.run(READ, text=text).stdout == "[]"
    assert network.calls == [READ] * 3 and network.waits == [5, 15]


def test_read_that_keeps_failing_runs_four_times(network):
    network.errors = [f"{HANDSHAKE} {n}" for n in range(1, 6)]
    with pytest.raises(subprocess.CalledProcessError) as failure:
        autopilot_github.run(READ)
    assert failure.value.stderr == f"{HANDSHAKE} 4"
    assert network.calls == [READ] * 4 and network.waits == [5, 15, 30]


def test_read_stops_at_an_error_that_is_no_network_failure(network):
    network.errors = [HANDSHAKE, "gh: Resource not accessible by personal access token (HTTP 403)", HANDSHAKE]
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero") as failure:
        autopilot_github.run(READ)
    assert "HTTP 403" in failure.value.stderr and network.waits == [5]


def test_http_403_runs_once(network):
    network.errors = ["gh: Resource not accessible by personal access token (HTTP 403)"]
    with pytest.raises(subprocess.CalledProcessError):
        autopilot_github.run(READ)
    assert network.calls == [READ] and not network.waits


@pytest.mark.parametrize(("command", "read"), [
    ("gh issue view 1", True), ("gh issue list", True), ("gh pr view 1", True), ("gh pr list", True),
    ("gh label list", True), ("gh repo view octo/project", True), ("git fetch -q origin main", True),
    ("git ls-remote --exit-code origin refs/heads/main", True), ("git clone --quiet -- url folder", True),
    ("gh api repos/octo/project/milestones?state=all --paginate --slurp", True),
    ("gh api repos/octo/project/compare/a...b --jq .status", True), ("gh api -i -H X-Field:f user", True),
    ("gh pr merge 1 --squash", False), ("gh pr create", False), ("gh pr update-branch 1", False),
    ("gh issue edit 1 --add-label autopilot", False), ("gh label create autopilot", False),
    ("gh run view 1 --log", False), ("git push origin main", False), ("git merge --no-ff main", False),
    ("gh api user -X POST", False), ("gh api user -XPOST", False), ("gh api user -iXPOST", False),
    ("gh api user --method POST", False), ("gh api user --method=POST", False),
    ("gh api graphql -f query=q", False), ("gh api user -fname=x", False), ("gh api user --raw-field name=x", False),
    ("gh api user -F name=x", False), ("gh api user --field=name=x", False), ("gh api user --input -", False),
    ("gh api user --input=body.json", False),
])
def test_only_a_read_runs_again(network, command, read):
    network.errors = [HANDSHAKE]
    if read:
        autopilot_github.run(command.split())
    else:
        with pytest.raises(subprocess.CalledProcessError):
            autopilot_github.run(command.split())
    assert network.waits == ([5] if read else [])


@pytest.mark.parametrize(("deadline", "timeouts"), [(4., [4]), (5., [5]), (12., [12, 7]), (21., [21, 16, 1])])
def test_wait_that_would_pass_the_deadline(network, deadline, timeouts):
    """The caller gets GitHub's error at once, and each try gets only the time that is left."""
    network.errors = [HANDSHAKE] * 4
    token = ap.DEADLINE.set(deadline)
    try:
        with pytest.raises(subprocess.CalledProcessError):
            autopilot_github.run(READ)
    finally:
        ap.DEADLINE.reset(token)
    assert network.timeouts == timeouts and network.waits == [5, 15][:len(timeouts) - 1]


def test_new_try_first_looks_for_the_result_of_the_failed_one(network):
    """A network failure of the look counts as a failed try, so the write does not run without an answer to it."""
    network.errors = [HANDSHAKE, HANDSHAKE]

    def done():
        autopilot_github.run(["git", "status"])  # a look, which does not run again by itself
        return "found"
    assert run_workers.retry(lambda: autopilot_github.run(["gh", "pr", "create"]), done=done) == "found"
    assert network.calls == [["gh", "pr", "create"], ["git", "status"], ["git", "status"]]
    assert network.waits == [5, 15]


def test_command_that_reaches_its_own_time_limit_runs_once(network, monkeypatch):
    def hang(cmd, **kw):
        network.calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"], stderr=b"Operation timed out")
    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(subprocess.TimeoutExpired):
        autopilot_github.run(READ)
    assert network.calls == [READ] and not network.waits


@pytest.mark.parametrize("read", [kit_map.merged_work, issue_check.active_work])
def test_other_scripts_get_the_retry(network, monkeypatch, read):
    command = subprocess.run

    def fails_first(cmd, **kw):
        if cmd[0] == "gh" and cmd not in network.calls:
            network.errors = [HANDSHAKE]
        return command(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", fails_first)
    read("octo/project")
    reads = [cmd for cmd in network.calls if cmd[0] == "gh"]
    assert reads and all(reads.count(cmd) == 2 for cmd in reads)
    assert network.waits == [5] * (len(reads) // 2)


# An SSH that fails at its first run. From then on it hangs with a child, and only SIGKILL ends the two.
HANGING_SSH = """#!/bin/sh
trap '' HUP INT TERM PIPE
if mkdir "$0.failed" 2>/dev/null; then
    echo "ssh: connect to host github.com port 22: Operation timed out" >&2
    exit 255
fi
sleep 60 &
echo "$$ $!" > "$0.new" && mv "$0.new" "$0.pids"
wait
"""
# An item's process whose push runs again at once.
PUSHING_ITEM = """
import sys
from time import monotonic
import autopilot_github, run_workers
run_workers.RETRY_WAITS = (0, 0, 0)
deadline = monotonic() + float(sys.argv[1])
autopilot_github.DEADLINE.set(deadline)
run_workers.retry(lambda: autopilot_github.run(["git", "push", "origin", "main"]), deadline)
"""


def wait_for(condition, seconds=20):
    end = monotonic() + seconds
    while not (result := condition()) and monotonic() < end:
        sleep(.02)
    return result


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("end", ["deadline", "stop"])
def test_no_process_of_a_hanging_push_outlives_its_item(tmp_path, end):
    """Codex review of PR #228: at the deadline only Git ended, and its SSH could still push after the item's exit. The
    coordinator can also stop the item first, and then the item itself cannot end its push."""
    ssh, pids, log = tmp_path / "ssh", tmp_path / "ssh.pids", tmp_path / "item.log"
    ssh.write_text(HANGING_SSH)
    ssh.chmod(0o755)
    env = os.environ | {"GIT_SSH": str(ssh), "GIT_SSH_VARIANT": "simple", "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_CONFIG_NOSYSTEM": "1", "PYTHONPATH": str(Path(ap.__file__).parent)}
    env.pop("GIT_SSH_COMMAND", None)  # Git prefers it
    for args in ("init -q -b main", "remote add origin ssh://git@github.invalid/octo/project.git",
                 "-c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m x"):
        subprocess.run(["git", *args.split()], cwd=tmp_path, env=env, check=True)
    with log.open("w") as out:
        item = subprocess.Popen([sys.executable, "-c", PUSHING_ITEM, "3" if end == "deadline" else "60"], cwd=tmp_path,
                                env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
    push = []
    try:
        assert wait_for(pids.exists), log.read_text()
        push = [int(pid) for pid in pids.read_text().split()]
        if end == "deadline":
            assert item.wait(timeout=20) == 1 and "TimeoutExpired" in log.read_text()
        ap.stop_job(item)
        assert wait_for(lambda: not any(map(alive, push)), 5), "the push still runs"
    finally:
        ap.stop_job(item)
        for pid in filter(alive, push):
            os.kill(pid, 9)
