"""Exercise the run deadline that worker-home checks share.

The queue tests in test_autopilot.py cover the GitHub reads and issue parsing in autopilot_github.py.
"""
import json
import subprocess

import pytest

import autopilot as ap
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
