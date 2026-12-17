"""Validate rendered task forms without contacting GitHub."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import issue_check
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


# `gh issue list` and `gh pr list` print the file named after their kind. `gh issue view N` prints view-N, and
# fails as GitHub does when that file is missing.
GH = """#!/usr/bin/env python3
import sys
from pathlib import Path
kind, action = sys.argv[1:3]
assert '--repo' in sys.argv
if action == 'view':
    saved = Path('view-' + sys.argv[3])
    if not saved.exists():
        sys.exit('GraphQL: Could not resolve to an issue with the number of ' + sys.argv[3])
    print(saved.read_text())
else:
    assert action == 'list' and '--limit' in sys.argv
    print(Path(kind).read_text())
"""


@pytest.fixture
def check(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("gh", "ps"):
        exe = tmp_path / name
        exe.write_text(GH if name == "gh" else
                       "#!/usr/bin/env python3\nfrom pathlib import Path\nprint(Path('processes').read_text())\n")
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


@pytest.mark.parametrize("readable", [True, False])
def test_warns_for_a_closed_issue_that_is_still_active(check, tmp_path, readable):
    """The owner can close an issue while its worker runs. The open issues omit it, so its body comes from its own
    view, and an issue that cannot be read reserves every path."""
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    (tmp_path / "processes").write_text(f"/bin/codex exec -C {wt} -o {wt.parent}/logs/8.result.md -\n")
    if readable:
        (tmp_path / "view-8").write_text(json.dumps({"body": "Allowed paths: tests/test_?.py"}))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == ("warning: allowed path tests/test_?.py overlaps #8's tests/test_?.py "
                                             "(#8 has a running worker)" if readable else
                                             "warning: #8 cannot be read, so it reserves every path "
                                             "(#8 has a running worker)")


def test_a_launchs_open_pr_keeps_the_body_its_worker_started_from_until_it_closes():
    """GitHub links PR #21 to #1, and the owner edits #1's Allowed paths, while the PR is open (Codex review of
    PR #107). #1 reserves both bodies until the PR closes, and the hold then ends."""
    started, edited = "Allowed paths: workers/**", "Allowed paths: docs/**"
    github = {"pr": [{"number": 21, "closingIssuesReferences": [
        {"number": 1, "url": "https://github.com/org/project/issues/1"}]}], "issue": [{"number": 1, "body": edited}]}

    def run(cmd, check):
        if cmd[0] == "ps":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert cmd[2] == "list" or cmd[:4] == ["gh", "pr", "view", "21"], cmd
        out = github[cmd[1]] if cmd[2] == "list" else {"state": "MERGED"}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    held = [(1, "new PR #21", started, 21)]
    assert issue_check.active_work("org/project", run, held) == ({1}, {1: ("open PR #21", [edited, started])}, set())
    github["pr"] = []  # the PR merged
    assert issue_check.active_work("org/project", run, held) == ({1}, {}, {21})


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
