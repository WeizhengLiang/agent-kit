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


KIT_REPO = "team/agent-kit"
FEATURE = "- Started by: workers/tool.py\n- First use: project"
NO_FEATURE = "Adds no feature"


def kit_issue(*sections):
    return BODY + "".join(f"\n### Used by\n\n{section}\n" for section in sections)


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A kit checkout with KIT_REPO as its origin. It holds one script and one guide."""
    folder = tmp_path / "agent-kit"
    for name in ("workers/tool.py", "skills/guide.md"):
        (folder / name).parent.mkdir(parents=True)
        (folder / name).touch()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", f"git@github.com:{KIT_REPO}.git"], check=True)
    monkeypatch.setattr(issue_check, "KIT", folder)
    return folder


@pytest.mark.parametrize("body", [
    kit_issue(FEATURE), kit_issue(NO_FEATURE), kit_issue(FEATURE).replace("\n", "\r\n"),
    kit_issue(FEATURE) + "\n### Notes\nMore text.\n",
    kit_issue(FEATURE.replace("tool.py", "tool.py  ").replace("\n", "\n\n")),
    kit_issue(FEATURE.replace("workers/tool.py", "tests/test_x.py")),  # a new file that Allowed paths names
    kit_issue(NO_FEATURE).replace("`src/with spaces/**`", "/absolute"),  # the rule reads no other section
    kit_issue(FEATURE).replace("`src/with spaces/**`", "/absolute"),
], ids=["feature", "no-feature", "crlf", "section-after-it", "spaces", "new-file", "bad-paths-no-feature",
        "bad-paths-existing-file"])
def test_kit_issue_says_what_starts_its_feature_and_who_uses_it_first(kit, body):
    issue_check.check_used_by(KIT_REPO, body)


@pytest.mark.parametrize("body", [
    BODY, kit_issue(""), kit_issue("_No response_"), kit_issue(FEATURE, NO_FEATURE),
    *[kit_issue(section) for section in (
        FEATURE.splitlines()[0], FEATURE.splitlines()[1], "- Started by: workers/tool.py\n- First use:",
        "- Started by:\n- First use: project", FEATURE.replace("\n", " "), f"{FEATURE}\n{NO_FEATURE}",
        f"{FEATURE}\n- First use: other", f"{NO_FEATURE}\nIt is a fix.", "Adds a feature")],
    kit_issue("Nothing yet.") + f"\n### Notes\n{FEATURE}\n",
], ids=["no-section", "empty", "no-response", "two-sections", "no-first-use", "no-start", "empty-first-use",
        "empty-start", "one-line", "both-forms", "three-lines", "extra-line", "other-text", "in-another-section"])
def test_kit_issue_without_a_valid_used_by_section_is_refused(kit, body):
    with pytest.raises(ValueError) as refusal:
        issue_check.check_used_by(KIT_REPO, body)
    assert str(refusal.value) == issue_check.USED_BY


@pytest.mark.parametrize("path", [
    "skills/guide.md", "tests/new.md", "tests/NEW.MD",  # a guide starts nothing, also a new one
    "workers/missing.py", "workers", "workers/", "tests/", ".", "..", "../agent-kit/workers/tool.py",
    "tests/../../tool.py", "/workers/tool.py", "{kit}/workers/tool.py",
    "tests/*.py", "tests/a.py,tests/b.py", "tests/a.py tests/b.py", "tests/a.py, tests/b.py", "<path>"])
def test_started_by_names_one_file_of_the_kit_that_is_no_guide(kit, path):
    body = kit_issue(FEATURE.replace("workers/tool.py", path.format(kit=kit))).replace("tests/test_?.py", "tests/**")
    with pytest.raises(ValueError) as refusal:
        issue_check.check_used_by(KIT_REPO, body)
    assert str(refusal.value) == issue_check.USED_BY


def test_new_file_needs_readable_allowed_paths(kit):
    body = kit_issue(FEATURE.replace("workers/tool.py", "tests/test_x.py"))
    for paths in ("/absolute, tests/**", "_No response_", ""):
        with pytest.raises(ValueError) as refusal:
            issue_check.check_used_by(KIT_REPO, body.replace("`src/with spaces/**`, tests/test_?.py", paths))
        assert str(refusal.value) == issue_check.USED_BY


@pytest.mark.parametrize(("origin", "applies"), [
    ("https://github.com/Team/Agent-Kit", True), ("https://github.com/other/agent-kit.git", False),
    ("https://gitlab.com/team/agent-kit.git", False), (None, False)])
def test_used_by_applies_only_to_the_repo_that_the_kit_checkout_names_as_origin(kit, origin, applies):
    command = ["set-url", "origin", origin] if origin else ["remove", "origin"]
    subprocess.run(["git", "-C", str(kit), "remote", *command], check=True)
    issue_check.check_used_by("org/project", BODY)
    if applies:
        with pytest.raises(ValueError):
            issue_check.check_used_by(KIT_REPO, BODY)
    else:
        issue_check.check_used_by(KIT_REPO, BODY)


def test_kit_draft_without_the_section_is_refused_with_both_forms(check, kit, capsys):
    draft = Path("draft.md")
    draft.write_text(BODY)
    assert issue_check.main(["--repo", KIT_REPO, str(draft)]) == 1
    error = capsys.readouterr().err
    assert error == f"issue_check: {issue_check.USED_BY}\n"
    assert all(form in error for form in ("### Used by", "- Started by: <path>", "- First use: <project>", NO_FEATURE))
    assert issue_check.main(["--repo", "org/project", str(draft)]) == 0
    draft.write_text(kit_issue(FEATURE))
    assert issue_check.main(["--repo", KIT_REPO, str(draft)]) == 0


def test_warns_only_for_overlapping_active_work(check, tmp_path):
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    (tmp_path / "processes").write_text(f"/bin/codex exec -C {wt} -o {wt.parent}/logs/8.result.md -\n")
    (tmp_path / "pr").write_text(json.dumps([
        {"number": 20 + n, "isCrossRepository": n == 5,  # #5's PR comes from a fork, so it reserves no paths
         "closingIssuesReferences": [{"number": n, "url": f"https://github.com/{repo}/issues/{n}"}]}
        for n, repo in [(5, "org/project"), (6, "org/project"), (7, "other/project"), (9, "org/project")]]))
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
