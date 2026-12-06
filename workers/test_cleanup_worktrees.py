"""Exercise cleanup against linked Git worktrees and an offline PR inventory."""

import json
import os
import subprocess
import sys

import pytest

from test_new_hub import runner_hubs


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture
def worktrees(runner_hubs, tmp_path, monkeypatch):
    _, hub = runner_hubs
    repo = hub / "project"
    wt = hub / "project-wt"
    tree = git(repo, "write-tree")
    head = git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit-tree", tree, "-m", "PR")
    git(repo, "update-ref", "HEAD", head)
    states = ["MERGED", "CLOSED", "MERGED", "OPEN", None, "MERGED", "MERGED"]
    prs = []
    for n, state in enumerate(states, 1):
        branch = f"{n}-task"
        git(repo, "worktree", "add", "-qb", branch, str(wt / branch), head)
        if state:
            prs.append(dict(state=state, headRefName=branch, headRefOid=head if n != 7 else "b"*40,
                            number=100+n, isCrossRepository=n == 6))
    (wt / "1-task/.venv").mkdir()
    (wt / "1-task/.venv/config").touch()
    (wt / "3-task/unsaved").touch()
    (wt / "logs").mkdir()
    (wt / "logs/worker.log").touch()
    fake = tmp_path / "gh"
    fake.write_text(f"#!{sys.executable}\nimport sys, json\na = sys.argv[1:]\n"
                    "if a[0] == 'api' and '/compare/' in a[1]:\n    print('diverged')\n    sys.exit(0)\n"
                    "assert a[:2] == ['pr', 'list'] and a[a.index('--repo')+1] == 'octo/project'\n"
                    f"print(json.dumps({prs!r}))\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return repo, wt, head


def test_cleanup_matches_pr_branch_and_revision(worktrees, capsys, monkeypatch):
    import cleanup_worktrees
    repo, wt, _ = worktrees
    monkeypatch.chdir(repo.parent.parent)
    assert cleanup_worktrees.main(["--hub", repo.parent.name]) == 0
    assert sorted(p.name for p in wt.iterdir()) == ["3-task", "4-task", "5-task", "6-task", "7-task", "logs"]
    assert (wt / "3-task/unsaved").exists() and (wt / "logs/worker.log").exists()
    branches = git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert "1-task" not in branches and "2-task" not in branches
    output = capsys.readouterr().out
    assert all(f"{n}-task" in output for n in range(1, 8))


@pytest.mark.parametrize("state", ["MERGED", "OPEN"])
def test_merge_cleans_only_merged_head(worktrees, monkeypatch, state):
    import merge_pr
    repo, wt, head = worktrees

    def gh(cmd, **kw):
        if cmd[0] != "gh":
            return real_run(cmd, **kw)
        if cmd[1:3] == ["pr", "view"]:
            response = dict(headRefOid=head, headRefName="1-task", mergeStateStatus="CLEAN",
                            isCrossRepository=False, state=state)
        elif cmd[1] == "api":
            response = [{"check_runs": [dict(name="ci", head_sha=head, status="completed", conclusion="success")]}]
        else:
            assert cmd[1:3] == ["pr", "merge"] and (wt / "1-task").exists()
            response = None
        return subprocess.CompletedProcess(cmd, 0, json.dumps(response))
    real_run = subprocess.run
    monkeypatch.setattr(subprocess, "run", gh)
    assert merge_pr.main(["--repo", "octo/project", "--check", "ci", "--pr", "101"]) == 0
    assert (wt / "1-task").exists() == (state == "OPEN")
    assert (wt / "2-task").exists() and (wt / "logs/worker.log").exists()
    assert ("1-task" in git(repo, "branch", "--format=%(refname:short)").splitlines()) == (state == "OPEN")


def test_production_inventory_cannot_delete_product_branches(worktrees, runner_hubs, monkeypatch):
    import cleanup_worktrees
    owner, project = runner_hubs
    _, wt, _ = worktrees
    monkeypatch.chdir(owner)
    assert cleanup_worktrees.main(["--hub", str(project)]) == 1
    assert cleanup_worktrees.main(["--hub", str(project), "--report-only"]) == 0
    assert (wt / "1-task").is_dir() and (wt / "2-task").is_dir()


def test_cleanup_allows_a_locally_older_merged_worker_branch(worktrees, monkeypatch):
    import cleanup_worktrees
    repo, wt, head = worktrees
    later = git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit-tree",
                git(repo, "write-tree"), "-p", head, "-m", "PR fix")
    cleanup_worktrees.clean_merged(repo, "octo/project", dict(headRefName="1-task", headRefOid=later,
                                               isCrossRepository=False, state="MERGED"))
    assert not (wt / "1-task").exists() and (wt / "2-task").is_dir()
