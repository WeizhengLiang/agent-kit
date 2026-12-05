"""Exercise the merge CLI with a fake gh and clock."""

import json
import subprocess
from dataclasses import dataclass

import pytest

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
def exercise(monkeypatch):
    def invoke(*polls, timeout=120, push_before_merge=False):
        elapsed = 0
        poll = 0
        merges = []

        def sleep(seconds):
            nonlocal elapsed, poll
            assert seconds > 0
            elapsed += seconds
            poll += 1

        def gh(cmd, **kwargs):
            assert cmd[0] == "gh"
            current = polls[min(poll, len(polls) - 1)]
            if cmd[1:3] == ["pr", "view"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                response = {"headRefOid": current.head, "mergeStateStatus": current.state}
            elif cmd[1] == "api":
                assert f"repos/{REPO}/commits/{HEAD}/check-runs" in cmd
                response = {"check_runs": current.runs}
                if "--slurp" in cmd:
                    response = [response]
            elif cmd[1:3] == ["pr", "merge"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                assert "--squash" in cmd and "--admin" not in cmd
                assert cmd[cmd.index("--match-head-commit") + 1] == HEAD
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
