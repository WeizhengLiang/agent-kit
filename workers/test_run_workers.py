"""Tests for workers/run_workers.py. No test starts Codex or touches GitHub."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import run_workers  # noqa: E402


def fake(state: str = "OPEN"):
    calls: list[list[str]] = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "view"]:
            out = json.dumps({"title": "Replay a hand: PokerKit!", "body": "### Goal\n\nx", "state": state})
        elif cmd[:3] == ["uv", "cache", "dir"]:
            out = "/tmp/uv-cache\n"
        else:
            out = ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    return run, calls


def test_slug_is_short_and_safe():
    assert run_workers.slug("Replay a hand: PokerKit!") == "replay-a-hand-pokerkit"
    assert len(run_workers.slug("x" * 99)) == 40


def test_brief_carries_rules_and_issue():
    text = run_workers.brief(4, "Title", "Body text", pstack=False)
    assert "issue #4" in text and "Body text" in text
    assert "Do not commit, push, merge" in text and "live table" in text
    assert not text.startswith("$pstack")


def test_brief_with_pstack_starts_poteto_mode():
    assert run_workers.brief(4, "T", "B", pstack=True).startswith("$pstack:poteto-mode\n")


def test_codex_cmd_uses_fast_mode_sandbox_and_stdin():
    cmd = run_workers.codex_cmd(Path("/w"), Path("/r.md"), "/c")
    assert cmd[:2] == ["codex", "exec"]
    assert 'service_tier="fast"' in cmd and "workspace-write" in cmd
    assert "sandbox_workspace_write.network_access=true" in cmd
    assert cmd[cmd.index("-C") + 1] == "/w" and cmd[cmd.index("-o") + 1] == "/r.md"
    assert cmd[-1] == "-"


def test_dry_run_reads_issue_and_changes_nothing(tmp_path: Path):
    run, calls = fake()
    line = run_workers.work(2, tmp_path / "pokerlab", pstack=False, dry=True, run=run)
    assert line.startswith("#2: would run in") and "2-replay-a-hand-pokerkit" in line
    assert not any(c[0] == "git" for c in calls)


def test_closed_issue_is_skipped(tmp_path: Path):
    run, _ = fake(state="CLOSED")
    assert run_workers.work(3, tmp_path, pstack=False, dry=True, run=run) == "#3: skipped, issue is CLOSED"


def test_main_runs_each_issue_and_exits_0_on_dry_run(tmp_path: Path, capsys):
    run, _ = fake()
    assert run_workers.main(["--repo", str(tmp_path), "--dry-run", "1", "2"], run=run) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line[:3] for line in out] == ["#1:", "#2:"]


def test_main_reports_a_failed_worker(tmp_path: Path, capsys):
    def broken(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd, stderr="gh: not found")

    assert run_workers.main(["--repo", str(tmp_path), "1"], run=broken) == 1
    assert "#1: failed" in capsys.readouterr().out


def test_base_branch_is_used_for_start_and_pr(tmp_path: Path, capsys):
    run, _ = fake()
    assert run_workers.main(["--repo", str(tmp_path), "--dry-run", "--base", "1-skeleton", "2"], run=run) == 0
    assert "from 1-skeleton:" in capsys.readouterr().out
