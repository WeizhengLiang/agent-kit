"""Exercise the merge step: product rules at merge, a head or owner change after review, and main moving
while an approved PR waits for its checks."""
import subprocess

import pytest

import autopilot as ap
import merge_pr
from test_autopilot import (BASE, COMMIT, HEAD, MAIN, UPDATED_AGAIN, check, inline_job, labels, ready_worker_home,
                            runner_hubs, world)


def behind_after_review(world, base=MAIN):
    """Merge another PR while the review runs. GitHub may report main's new tip as the PR base, or not yet."""
    pull = world.prs[0]
    def advance_main():
        if pull["headRefOid"] == HEAD:
            pull.update(baseRefOid=base, mergeStateStatus="BEHIND")
    world.after_review = advance_main


@pytest.mark.parametrize("revision", [HEAD, BASE], ids=["added-at-head", "deleted-at-head"])
def test_rules_refusal_pauses_pr_for_owner(world, monkeypatch, revision):
    world.rules_revisions.add(revision)

    def refuse(rules, head, remaining):
        assert head == HEAD and rules.name == "rules.toml"
        assert (rules.parent / ".git").is_dir()
        raise merge_pr.RulesRefused("missing enforcer")

    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0])
    assert len(world.prompts) == 1 and not world.has("gh", "pr", "merge")
    assert any("missing enforcer" in r[3] for r in world.rows())


def test_rules_table_that_main_brings_is_checked_on_the_updated_head(world, monkeypatch):
    world.rules_revisions.add(COMMIT)
    behind_after_review(world)

    def refuse(rules, head, remaining):
        assert head == COMMIT
        raise merge_pr.RulesRefused("missing enforcer")

    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0]) and not world.has("gh", "pr", "merge")


@pytest.mark.parametrize("change", ["head", "owner"])
def test_review_becomes_stale(world, change):
    def change_queue():
        if change == "head":
            world.prs[0]["headRefOid"] = COMMIT
        else:
            world.issues[0]["labels"].extend(labels("needs-owner"))
    world.after_review = change_queue
    ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0002"], start_job=inline_job)
    assert not world.has("gh", "pr", "merge")


def test_head_race_inside_merge_helper_refuses_publication(world, monkeypatch):
    world.unreviewed = [b"src/extra"]
    def moved(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "view"] and cmd[-1].startswith("headRefOid,"):
            world.advance_head(COMMIT)  # a push that GitHub shows to merge_pr's first read
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", moved)
    ap.main(["--repo", str(world.repo), "--hours", "0.0002"], start_job=inline_job)
    assert world.prs[0]["headRefOid"] == COMMIT and not world.has("gh", "pr", "merge")
    assert world.compared == [(HEAD, COMMIT, BASE)]
    assert any(r[2] == "skip" and "src/extra" in r[3] for r in world.rows())


def test_approved_fork_can_merge_into_owned_repo(world):
    world.prs[0]["isCrossRepository"] = True
    assert world.execute() == 0
    assert world.has("gh", "pr", "merge") and not world.has("git", "push")


def test_fork_that_falls_behind_after_approval_waits_for_its_owner(world):
    world.prs[0]["isCrossRepository"] = True
    behind_after_review(world)
    assert world.execute() == 0
    assert not world.has("gh", "pr", "update-branch") and not world.has("gh", "pr", "merge")
    assert "needs-owner" in ap.tags(world.prs[0]) and len(world.prompts) == 1


def test_main_moving_during_the_wait_updates_the_branch_again(world, monkeypatch):
    pull = world.prs[0]
    world.ci_seconds = 300
    behind_after_review(world)
    later_main = "9" * 40
    polls = []
    def run(cmd, **kw):
        if cmd[1:2] == ["api"] and COMMIT in cmd[2]:
            polls.append(cmd)
            if len(polls) == 3:  # a third PR merges while checks run on the first update
                pull.update(baseRefOid=later_main, mergeStateStatus="BEHIND")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[2] in {"review", "updated", "wait", "moved", "merge"}] == [
        "review", "updated", "wait", "moved", "updated", "wait", "merge"]
    assert world.compared == [(HEAD, COMMIT, MAIN), (HEAD, UPDATED_AGAIN, later_main)]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == UPDATED_AGAIN


def test_update_that_changes_reviewed_paths_gets_a_second_review(world):
    behind_after_review(world)
    world.unreviewed = [b"src/change"]  # main edited a file that the PR changes
    assert world.execute() == 0
    assert world.compared == [(HEAD, COMMIT, MAIN)]
    assert any(r[2] == "skip" and "src/change" in r[3] for r in world.rows())
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert world.prs[0]["state"] == "MERGED"


@pytest.mark.parametrize(("options", "wait"), [([], 1200), (["--merge-wait", "1500"], 1500)],
                         ids=["three-check-runs", "configured"])
def test_merge_wait_covers_the_checks_on_the_updated_head(world, options, wait):
    world.checks = [check(seconds=400)]  # three runs take longer than the 900 s default
    world.ci_seconds = 1000
    behind_after_review(world)
    assert world.execute(*options) == 0
    waits = [r[3] for r in world.rows() if r[2] == "wait"]
    assert len(waits) == 1 and waits[0].startswith(f"up to {wait} s for unit")
    assert world.prs[0]["state"] == "MERGED" and len(world.prompts) == 1


def test_merge_wait_that_main_outlasts_is_not_a_failure(world, monkeypatch):
    """The run of 2026-12-07 stopped after two such waits and an invalid review in between."""
    pull = world.prs[0]
    world.ci_seconds = 400
    behind_after_review(world, base=BASE)  # GitHub had not yet moved the PR's base
    offline = iter([True, True])
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "list"] and next(offline, False):
            raise subprocess.CalledProcessError(1, cmd, stderr="offline")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows)
    assert not any(r[2] == "stop" and "failures" in r[3] for r in rows)
    # Without an approval at hand, the next poll waits for the checks and reviews the updated head.
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT
