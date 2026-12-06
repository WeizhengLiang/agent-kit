"""Exercise the merge CLI with a fake gh and clock."""

import json
import subprocess
from dataclasses import dataclass

import pytest

from test_new_hub import runner_hubs

import merge_pr


REPO = "octo/project"
HEAD = "a" * 40
OTHER = "b" * 40
CHECK = "CI / unit tests"


def run_info(status="completed", conclusion="success", *, sha=HEAD, name=CHECK):
    return {"head_sha": sha, "name": name, "status": status, "conclusion": conclusion}


@dataclass
class Poll:
    runs: list
    state: str = "CLEAN"
    head: str = HEAD


@pytest.fixture
def exercise(monkeypatch, runner_hubs):
    real_run = subprocess.run

    def invoke(*polls, timeout=120, push_before_merge=False, rules=None):
        elapsed = 0
        poll = 0
        merges = []
        head = polls[0].head

        def sleep(seconds):
            nonlocal elapsed, poll
            assert seconds > 0
            elapsed += seconds
            poll += 1

        def gh(cmd, **kwargs):
            if cmd[0] != "gh":
                return real_run(cmd, **kwargs)
            current = polls[min(poll, len(polls) - 1)]
            if cmd[1:3] == ["pr", "view"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                response = {"headRefOid": current.head, "mergeStateStatus": current.state,
                            "headRefName": "topic", "isCrossRepository": False}
            elif cmd[1] == "api":
                assert f"repos/{REPO}/commits/{head}/check-runs" in cmd
                response = {"check_runs": current.runs}
                if "--slurp" in cmd:
                    response = [response]
            elif cmd[1:3] == ["pr", "merge"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                assert "--squash" in cmd and "--admin" not in cmd
                assert cmd[cmd.index("--match-head-commit") + 1] == head
                merges.append(poll)
                if push_before_merge:
                    raise subprocess.CalledProcessError(1, cmd, stderr="head commit changed")
                return subprocess.CompletedProcess(cmd, 0)
            else:
                pytest.fail(f"unexpected command: {cmd}")
            assert 0 < kwargs["timeout"] <= timeout - elapsed
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(response))

        monkeypatch.setattr(merge_pr, "monotonic", lambda: elapsed)
        monkeypatch.setattr(merge_pr, "sleep", sleep)
        monkeypatch.setattr(merge_pr.subprocess, "run", gh)
        args = ["--repo", REPO, "--pr", "9", "--check", CHECK, "--timeout", str(timeout)]
        if rules is not None:
            args.extend(["--rules", str(rules)])
        return merge_pr.main(args), merges, elapsed

    return invoke


def test_old_green_cannot_merge_new_head_until_its_named_check_passes(exercise):
    other_green = [run_info(sha=OTHER), run_info(name="lint")]
    result, merges, _ = exercise(
        Poll(other_green),
        Poll([*other_green, run_info("in_progress", None)]),
        Poll([run_info()]),
    )
    assert result == 0 and merges == [2]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped"])
def test_unsuccessful_check_refuses_merge(exercise, capsys, conclusion):
    result, merges, elapsed = exercise(Poll([run_info(conclusion=conclusion)]))
    assert result != 0 and merges == [] and elapsed == 0
    assert conclusion in capsys.readouterr().err


@pytest.mark.parametrize("first", [Poll([]), Poll([run_info()], state="UNKNOWN")])
def test_push_during_either_wait_refuses_merge(exercise, capsys, first):
    result, merges, _ = exercise(first, Poll([run_info()], head=OTHER))
    assert result != 0 and merges == []
    assert "head" in capsys.readouterr().err.lower()


def test_waits_for_clean_merge_state(exercise):
    green = [run_info()]
    result, merges, _ = exercise(Poll(green, "UNKNOWN"), Poll(green, "BLOCKED"), Poll(green))
    assert result == 0 and merges == [2]


@pytest.mark.parametrize("stuck", [Poll([]), Poll([run_info()], state="UNKNOWN")])
def test_timeout_in_either_wait_refuses_merge(exercise, capsys, stuck):
    result, merges, elapsed = exercise(stuck, timeout=12)
    assert result != 0 and merges == [] and elapsed == 12
    assert "timed out" in capsys.readouterr().err.lower()


def test_push_at_merge_propagates_github_refusal(exercise):
    result, merges, _ = exercise(Poll([run_info()]), push_before_merge=True)
    assert result != 0 and merges == [0]


@pytest.mark.parametrize(("case", "error"), [
    ("missing-enforcer", "guard.py"),
    ("overdue", "review_by 2000-01-01 has passed"),
    ("deleted-table", "rules.toml"),
    ("clean", ""),
    ("remote-only-head", ""),
])
def test_rules_gate_uses_only_the_pr_head(tmp_path, exercise, runner_hubs, capsys, case, error):
    product = runner_hubs[1] / "project" / "rules-checkout"
    product.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=product, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    table = product / "rules.toml"
    guard = product / "guard.py"
    header = 'schema = 2\n[[rule]]\nid = "guard"\nsource = "2026-12-05 missing check"\n'
    enforced = header + 'enforced_by = ["guard.py"]\n'
    if case == "overdue":
        table.write_text(header + 'rule = "Review the guard."\njudgment = true\nreview_by = 2000-01-01\n')
    elif case != "deleted-table":
        table.write_text(enforced)
    if case != "missing-enforcer":
        guard.touch()
    git("add", ".")
    tree = git("write-tree")
    head = git("-c", "user.name=Fixture", "-c", "user.email=test@example.org",
               "commit-tree", tree, "-m", "Synthetic PR head")
    if case == "remote-only-head":
        git("update-ref", "refs/pull/9/head", head)
        origin = product.rename(tmp_path / "origin")
        product.mkdir()
        git("init", "--quiet")
        git("remote", "add", "origin", str(origin))

    # The index and working copy give the opposite answer to the PR tree.
    table.write_text(enforced if error else "invalid TOML")
    if not error:
        guard.unlink(missing_ok=True)
    else:
        guard.touch()
    git("add", ".")
    dirty_tree = git("write-tree")
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), rules=table)
    if error:
        assert result != 0 and not merges
        assert error in capsys.readouterr().err
    else:
        assert result == 0 and merges == [0]
    assert git("write-tree") == dirty_tree
    assert not git("diff", "--name-only")
    assert not git("ls-files", "--others", "--exclude-standard")


def test_merge_refuses_foreign_slug_before_gh(runner_hubs, monkeypatch, capsys):
    owner, _ = runner_hubs
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: pytest.fail("foreign PR read"))
    assert merge_pr.main(["--repo", "team/agent-kit", "--pr", "9", "--check", CHECK]) == 1
    assert str(owner) in capsys.readouterr().err
