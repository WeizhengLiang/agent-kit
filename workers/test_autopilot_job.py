"""Exercise one queue item: revalidation, escalation labels, fork pauses, branch updates and a lost home."""
import pytest

import autopilot as ap
from test_autopilot import COMMIT, HEAD, MAIN, check, inline_job, labels, ready_worker_home, runner_hubs, world


def test_home_lost_during_review_stops_before_fix_round(world, ready_worker_home, capsys):
    world.verdict = {"verdict": "changes", "findings": ["fix parser"]}
    world.after_review = (ready_worker_home / "auth.json").unlink
    assert world.execute() == 1
    assert len(world.prompts) == 1 and not ap.tags(world.prs[0])
    output = capsys.readouterr()
    assert "codex login" in output.out + output.err


@pytest.mark.parametrize(("last_attempt", "pause_issue"), [
    ("autopilot-fix-2", True), ("autopilot-invalid-review-2", False),
])
def test_exhausted_pr_is_paused_after_restart(world, last_attempt, pause_issue):
    world.prs[0]["labels"] = labels(last_attempt)
    world.checks = [check(conclusion="failure")]
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0])
    assert ("needs-owner" in ap.tags(world.issues[0])) == pause_issue
    assert not world.prompts


def test_partial_escalation_retries_only_the_missing_label(world):
    world.prs[0]["labels"] = labels("autopilot-fix-2", "needs-owner")
    assert world.execute() == 0
    assert world.has("gh", "issue", "edit") and not world.has("gh", "pr", "edit")
    assert not world.prompts


def test_cleared_review_limit_allows_review_after_last_fix(world):
    pull = world.prs[0]
    pull["labels"] = labels("autopilot-fix-2", "autopilot-invalid-review-2")
    def start(job, scratch):
        if job.action == "needs-owner":
            pull["labels"] = labels("autopilot-fix-2")
        return inline_job(job, scratch)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    assert pull["state"] == "MERGED" and ap.tags(pull) == {"autopilot-fix-2"}


@pytest.mark.parametrize("legacy", [(), ("autopilot-review-1",), ("autopilot-review-1", "autopilot-review-2")])
def test_approved_pr_that_falls_behind_updates_and_merges(world, legacy):
    pull = world.prs[0]
    pull["labels"] = labels(*legacy)
    world.ci_seconds = 300
    def advance_main():  # another PR merges while the review runs
        if pull["headRefOid"] == HEAD:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
    world.after_review = advance_main
    assert world.execute() == 0
    rows = [r for r in world.rows() if r[2] in {"review", "updated", "wait", "merge"}]
    assert [r[2] for r in rows] == ["review", "updated", "wait", "merge"]
    assert rows[-1][3] == f"approved {HEAD}, merged {COMMIT}"
    # The update added only main's content, so the one review covers the new head.
    assert len(world.prompts) == 1 and world.compared == [(HEAD, COMMIT, MAIN)]
    assert pull["state"] == "MERGED" and ap.tags(pull) == set(legacy)
    assert world.clock >= world.ci_seconds and not world.has("git", "push")


def test_fork_fix_stays_in_the_fork_owners_hub(world):
    world.prs[0]["isCrossRepository"] = True
    world.checks = [check(conclusion="failure")]
    assert world.execute() == 0
    assert not world.has("git", "push") and not world.has("gh", "pr", "update-branch")
    assert any("fork" in row[3] for row in world.rows())
