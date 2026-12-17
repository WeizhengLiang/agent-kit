"""Validate rendered task forms without contacting GitHub."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import run_workers

SCRIPT = Path(__file__).with_name("issue_check.py")
BODY = """### Goal
Read input.

### Done check
Two examples pass.

### Proof to show
_No response_

### What we know
_No response_

### Limits
_No response_

### Allowed paths
`src/with spaces/**`, tests/test_?.py

### Blocked by
#1, #2
"""


@pytest.fixture
def check(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("gh", "ps"):
        exe = tmp_path / name
        exe.write_text("#!/usr/bin/env python3\n" + (
            "import json,sys\nfrom pathlib import Path\n"
            "assert sys.argv[2] == 'list' and '--repo' in sys.argv and '--limit' in sys.argv\n"
            "print(Path(sys.argv[1]).read_text())\n" if name == "gh" else
            "from pathlib import Path\nprint(Path('processes').read_text())\n"))
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    for name in ("issue", "pr"):
        (tmp_path / name).write_text("[]")
    (tmp_path / "processes").touch()

    def execute(body):
        (tmp_path / "draft.md").write_text(body)
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", "org/project", "draft.md"],
                              text=True, capture_output=True)
    return execute


def test_valid_form(check):
    result = check(BODY)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("bad_body", "field"), [
    (BODY.replace("### Limits", "### Other"), "Limits"),
    (BODY.replace("Read input.", "_No response_"), "Goal"),
    (BODY.replace("`src/with spaces/**`", "../escape"), "Allowed paths"),
    (BODY.replace("`src/with spaces/**`", "/absolute"), "Allowed paths"),
    (BODY.replace("spaces/**`", "spaces/**"), "Allowed paths"),
    *[(BODY.replace("#1, #2", token), "Blocked by")
      for token in ("", "1", "#0", "#1 and #2", "#3 none", "https://github.com/org/project/issues/1")],
])
def test_invalid_form(check, bad_body, field):
    result = check(bad_body)
    assert result.returncode == 1 and field in result.stdout + result.stderr


def test_warns_only_for_overlapping_active_work(check, tmp_path):
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    (tmp_path / "processes").write_text(f"/bin/codex exec -C {wt} -o {wt.parent}/logs/8.result.md -\n")
    (tmp_path / "pr").write_text(json.dumps([
        {"number": 20 + n, "closingIssuesReferences": [{"number": n, "url": f"https://github.com/{repo}/issues/{n}"}]}
        for n, repo in [(6, "org/project"), (7, "other/project"), (9, "org/project")]]))
    (tmp_path / "issue").write_text(json.dumps([
        {"number": n, "body": "Allowed paths: " + ("docs/**" if n == 9 else "tests/test_x.py")}
        for n in range(5, 10)]))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    out = result.stdout + result.stderr
    assert "#6" in out and "#8" in out and "warn" in out.lower()
    assert "#6 has open PR #26" in out and "#8 has a running worker" in out
    assert not any(f"#{n}" in out for n in [5, 7, 9])


def test_warns_for_a_running_claude_build(check, tmp_path):
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    command = run_workers.claude_cmd(wt, wt.parent / "logs/8.result.md", "/cache/uv")
    (tmp_path / "processes").write_text(" ".join(["/usr/local/bin/claude", *command[1:]]) + "\n")
    (tmp_path / "issue").write_text(json.dumps([{"number": 8, "body": "Allowed paths: tests/test_x.py"}]))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    assert "#8" in result.stdout and "warn" in result.stdout.lower()
