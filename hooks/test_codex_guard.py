"""Prove hooks/codex-guard.rules with `codex execpolicy check`. Skipped where Codex is not installed (CI)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

RULES = Path(__file__).parent / "codex-guard.rules"
pytestmark = pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI not installed")

FORBIDDEN = [
    "git push origin 4-branch",
    "git push --force origin main",
    "git reset --hard HEAD~1",
    "git clean -fdx",
    "git checkout -- .",
    "git restore src/x.py",
    "git branch -D old",
    "git stash clear",
    "git worktree remove ../wt",
    "rm -rf build",
    "rm -fr build",
    "rm -r -f build",
    "gh pr merge 3 --squash",
    "gh repo delete WeizhengLiang/pokerlab",
]
ALLOWED = ["git status", "git diff", "git log --oneline", "uv run pytest", "rm build/out.txt", "gh pr view 3"]


def decision(command: str) -> str:
    out = subprocess.run(
        ["codex", "execpolicy", "check", "--rules", str(RULES), *command.split()],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out).get("decision", "none")


@pytest.mark.parametrize("command", FORBIDDEN)
def test_destructive_command_is_forbidden(command: str):
    assert decision(command) == "forbidden"


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_command_is_not_matched(command: str):
    assert decision(command) == "none"
