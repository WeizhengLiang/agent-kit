"""Exercise the merge step: product rules at merge, a head or owner change after review, and main moving
while an approved PR waits for its checks."""
import dataclasses
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import autopilot as ap
import merge_pr
import run_workers
from test_autopilot import (BASE, COMMIT, HEAD, MAIN, REQUIRED, SECOND_COMMIT, UPDATED_AGAIN, check, inline_job,
                            issue, labels, pr, ready_worker_home, runner_hubs, world)


def behind_after_review(world, base=MAIN):
    """Merge another PR while the review runs. GitHub may report main's new tip as the PR base, or not yet."""
    pull = world.prs[0]
    def advance_main():
        if pull["headRefOid"] == HEAD and MAIN not in world.mains:
            world.mains.append(MAIN)
            pull.update(baseRefOid=base, mergeStateStatus="BEHIND")
    world.after_review = advance_main


@pytest.mark.parametrize("revision", [HEAD, BASE], ids=["added-at-head", "deleted-at-head"])
def test_rules_refusal_pauses_pr_for_owner(world, monkeypatch, revision):
    world.rules_revisions.add(revision)

    def refuse(rules, head, remaining):
        assert head == HEAD and rules.name == "rules.toml"
        assert (rules.parent / ".git").is_dir()
        raise merge_pr.RulesRefused("missing enforcer", head)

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
        raise merge_pr.RulesRefused("missing enforcer", head)

    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0]) and not world.has("gh", "pr", "merge")


def test_rules_refusal_of_a_replaced_head_leaves_the_pr_to_the_queue(world, monkeypatch):
    world.rules_revisions.add(HEAD)
    refused = []

    def refuse(rules, head, remaining):
        if not refused:
            refused.append(head)
            world.advance_head(SECOND_COMMIT)  # the author pushes a corrected table while the checker runs
            world.unreviewed = [b"rules.toml"]
            raise merge_pr.RulesRefused("missing enforcer", head)

    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert refused == [HEAD] and "needs-owner" not in ap.tags(world.prs[0])
    assert any(r[2] == "skip" and "missing enforcer" in r[3] and SECOND_COMMIT in r[3] for r in world.rows())
    assert len(world.prompts) == 2 and SECOND_COMMIT in world.prompts[1]
    assert world.prs[0]["state"] == "MERGED"


@pytest.mark.parametrize("during", ["the rules check", "the readiness checks"])
@pytest.mark.parametrize("shown", ["old base", "main's tip"])
def test_rules_refusal_while_main_moves_leaves_the_pr_to_the_next_poll(world, monkeypatch, shown, during):
    """Review round 3 of PR #113: the merge step read the PR, but not main's tip, before it paused a PR whose rules
    table the checker refused. During the check another PR merged the missing enforcer into main. GitHub showed main's
    tip as the PR's base, or not yet. The next poll updates the branch, and the update's rules pass.

    Review of PR #122: the label checks that the worker homes are ready, which can take minutes, and main can move
    during those checks too."""
    pull = world.prs[0]
    world.rules_revisions.add(HEAD)
    refused = []

    def move_main():
        world.mains.append(MAIN)
        pull["mergeStateStatus"] = "BEHIND"
        if shown == "main's tip":
            pull["baseRefOid"] = MAIN

    def refuse(rules, head, remaining):
        refused.append(head)
        if head == HEAD:
            if during == "the rules check":
                move_main()
            raise merge_pr.RulesRefused("missing enforcer", head)

    for name, engine in run_workers.ENGINES.items():
        def ready(*args, home_ready=engine.ready, **kw):
            if during == "the readiness checks" and refused == [HEAD] and MAIN not in world.mains:
                move_main()
            return home_ready(*args, **kw)
        monkeypatch.setitem(run_workers.ENGINES, name, dataclasses.replace(engine, ready=ready))
    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert rows[:3] == [["review", "head checks passed"], [
        "wait", "up to 900 s for ci to pass on the PR head and a clean merge state"], [
        "skip", f"missing enforcer; main moved from {BASE} to {MAIN}, so the next poll updates the branch"]], rows
    assert refused[0] == HEAD and refused[-1] == COMMIT and world.has("gh", "pr", "update-branch")
    assert pull["state"] == "MERGED" and "needs-owner" not in ap.tags(pull) and len(world.prompts) == 1


def test_rules_check_that_outlasts_the_merge_wait_is_retried(world, monkeypatch):
    world.rules_revisions.add(COMMIT)  # the update brings main's rules table
    behind_after_review(world)
    checked = []

    def slow(rules, head, remaining):
        checked.append(head)
        if len(checked) == 1:
            raise TimeoutError("time limit reached")

    monkeypatch.setattr(merge_pr, "check_rules", slow)
    assert world.execute() == 0
    assert checked == [COMMIT, COMMIT] and "needs-owner" not in ap.tags(world.prs[0])
    assert any(r[2] == "skip" and "main moved" in r[3] for r in world.rows())
    assert world.prs[0]["state"] == "MERGED" and len(world.prompts) == 1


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
    assert world.compared == [(HEAD, COMMIT, BASE)] * 2  # merge_pr's comparison, then the merge step's
    assert any(r[2] == "skip" and "src/extra" in r[3] for r in world.rows())


def test_push_beyond_the_review_during_the_merge_is_reviewed_once_its_required_check_passes(world, monkeypatch):
    """The author pushed beyond the review as the merge began, and GitHub skipped the required check on the push."""
    pull = world.prs[0]
    pushed, reviews = [], []
    def run(cmd, **kw):
        if pushed and world.clock >= pushed[0] + 20:  # the owner reruns the required check
            world.checks = [check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)]
        if cmd[:3] == ["gh", "pr", "view"] and cmd[-1].startswith("headRefOid,") and not pushed:
            pushed.append(world.clock)  # a push that GitHub shows to merge_pr's first read
            world.advance_head(SECOND_COMMIT)
            world.unreviewed = [b"src/extra"]
            world.checks = [check(head=SECOND_COMMIT, name="lint"),
                            check(head=SECOND_COMMIT, name=REQUIRED, conclusion="skipped")]
        if cmd[0] == "codex":
            reviews.append([(c["head_sha"], c["name"], c["conclusion"]) for c in world.checks])
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert len(reviews) == 2 and (SECOND_COMMIT, REQUIRED, "success") in reviews[1]
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT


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


@pytest.mark.parametrize("when", ["before-command", "during-command"])
def test_main_moving_at_the_merge_command_updates_the_branch_again(world, monkeypatch, when):
    """GitHub showed a clean state, and another PR merged before or while gh ran the merge."""
    pull = world.prs[0]
    moved = []
    def run(cmd, **kw):
        merging = cmd[:3] == ["gh", "pr", "merge"]
        if when == "during-command" and merging and not moved:
            moved.append(cmd)
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        result = world.run(cmd, **kw)
        if when == "before-command" and cmd[-1] == "headRefOid,mergeStateStatus" and not moved:
            moved.append(cmd)  # merge_pr saw a clean state, and main moved right after
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert [r[2] for r in rows if r[2] in {"review", "updated", "wait", "moved", "merge", "failure"}] == [
        "review", "wait", "moved", "updated", "wait", "merge"]
    assert world.compared == [(HEAD, COMMIT, MAIN)]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_merge_waits_for_the_required_check_that_hub_toml_names(world):
    """An optional check of the reviewed head need not run on the head that an update makes."""
    world.checks = [check(name="lint"), check(name=REQUIRED)]
    behind_after_review(world)
    assert world.execute("--hours", "0.5") == 0
    waits = [r[3] for r in world.rows() if r[2] == "wait"]
    assert len(waits) == 1 and f" for {REQUIRED} to pass" in waits[0]
    assert world.prs[0]["state"] == "MERGED" and len(world.prompts) == 1


@pytest.mark.parametrize("change", ["opt-out", "pause", "retarget"])
def test_owner_change_during_the_wait_stops_branch_updates(world, monkeypatch, change):
    pull = world.prs[0]
    world.ci_seconds = 300
    behind_after_review(world)
    polls = []
    def run(cmd, **kw):
        if cmd[1:2] == ["api"] and COMMIT in cmd[2]:
            polls.append(cmd)
            if len(polls) == 3:  # main moves again, and the owner acts on the PR
                pull.update(baseRefOid="9" * 40, mergeStateStatus="BEHIND")
                if change == "opt-out":
                    world.issues[0]["labels"] = []
                elif change == "pause":
                    pull["labels"] = labels("needs-owner")
                else:
                    pull["baseRefName"] = "release"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert sum(c[:3] == ["gh", "pr", "update-branch"] for c in world.calls) == 1
    assert not world.has("gh", "pr", "merge") and pull["headRefOid"] == COMMIT
    assert not any(r[2] == "failure" for r in world.rows())


def test_update_that_changes_reviewed_paths_gets_a_second_review(world):
    behind_after_review(world)
    world.unreviewed = [b"src/change"]  # main edited a file that the PR changes
    assert world.execute() == 0
    assert world.compared == [(HEAD, COMMIT, MAIN)] * 2  # merge_pr's comparison, then the merge step's
    assert any(r[2] == "skip" and "src/change" in r[3] for r in world.rows())
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert world.prs[0]["state"] == "MERGED"


@pytest.mark.parametrize(("options", "wait"), [([], 1200), (["--merge-wait", "1500"], 1500)],
                         ids=["three-check-runs", "configured"])
def test_merge_wait_covers_the_checks_on_the_updated_head(world, options, wait):
    world.checks = [check(seconds=400, name=REQUIRED)]  # three runs take longer than the 900 s default
    world.ci_seconds = 1000
    behind_after_review(world)
    assert world.execute(*options) == 0
    waits = [r[3] for r in world.rows() if r[2] == "wait"]
    assert len(waits) == 1 and waits[0].startswith(f"up to {wait} s for {REQUIRED}")
    assert world.prs[0]["state"] == "MERGED" and len(world.prompts) == 1


@pytest.mark.parametrize("change", ["none", "push", "scope"])
def test_approval_outlives_a_merge_wait_that_main_outlasts(world, monkeypatch, change):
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
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        if change == "push":  # the author changes the PR's own files
            world.advance_head(SECOND_COMMIT)
            world.unreviewed = [b"src/extra"]
        elif change == "scope":
            world.issues[0]["body"] += "\nAlso log each update."
        return code
    monkeypatch.setattr(ap, "worker", worker)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows)
    assert not any(r[2] == "failure" and r[1] != "queue" for r in rows)
    assert not any(r[2] == "stop" and "failures" in r[3] for r in rows)
    assert pull["state"] == "MERGED"
    if change == "none":  # the kept approval covers the updated head
        assert any(r[2] == "merge" and r[3].startswith(f"kept approval of {HEAD}") for r in rows)
        assert len(world.prompts) == 1 and pull["headRefOid"] == COMMIT
        assert world.compared == [(HEAD, COMMIT, MAIN)] * 3  # GitHub shows main's tip once the update lands
    else:
        head = SECOND_COMMIT if change == "push" else COMMIT
        assert len(world.prompts) == 2 and head in world.prompts[1] and pull["headRefOid"] == head
    if change == "push":
        assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in rows)


def test_merge_wait_on_a_moved_base_is_not_a_failure(world):
    """Main moved after the review. GitHub kept the unchanged head blocked, not BEHIND, past the wait."""
    pull = world.prs[0]
    def advance_main():
        if pull["baseRefOid"] == BASE:
            pull["baseRefOid"] = MAIN
            world.ci_done = world.clock + 100
    world.after_review = advance_main
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == HEAD and len(world.prompts) == 1


def test_conflict_from_main_during_the_wait_goes_to_the_update_step(world, monkeypatch):
    pull = world.prs[0]
    world.ci_seconds = 300
    behind_after_review(world)
    polls = []
    def run(cmd, **kw):
        if cmd[1:2] == ["api"] and COMMIT in cmd[2]:
            polls.append(cmd)
            if len(polls) == 3:  # a PR that edits the same lines merges first
                pull.update(baseRefOid="9" * 40, mergeStateStatus="DIRTY", mergeable="CONFLICTING")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    updates = []
    real_worker = ap.worker
    def worker(job, scratch):
        if job.action != "update":
            return real_worker(job, scratch)
        updates.append(world.clock)  # the conflict fix itself is test_autopilot_fix.py's subject
        return 0
    monkeypatch.setattr(ap, "worker", worker)
    assert world.execute("--hours", "0.1") == 0
    rows = world.rows()
    assert any(r[2] == "moved" and "conflicts" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    # Only a conflict fix makes the branch clean, so the merge step stops waiting for it.
    assert updates and updates[0] < 60


@pytest.mark.parametrize("lag", [30, 100], ids=["within-the-wait", "past-the-wait"])
def test_base_that_github_shows_late_does_not_cost_a_second_review(world, lag):
    """GitHub showed the update of the approved head before it showed main's tip as the PR's base. Against that
    older base, main's own changes look like the head's. Past the wait, the queue reads the older base too."""
    pull = world.prs[0]
    world.base_lag = lag
    behind_after_review(world, base=BASE)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert world.compared[0] == (HEAD, COMMIT, BASE) and world.compared[-1] == (HEAD, COMMIT, MAIN)
    assert not any(r[2] in {"failure", "unreviewed"} for r in rows)
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows) == (lag > 60)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("shown", [None, "CLEAN", "UNKNOWN"], ids=["old-base", "new-base-clean", "new-base-unknown"])
def test_merge_refused_as_main_moves_is_not_a_failure(world, monkeypatch, shown):
    """Another PR merged after merge_pr saw this one clean, and strict branch protection refused the merge. The
    final guard read the old base, or main's new tip as the base before GitHub showed BEHIND."""
    pull = world.prs[0]
    refused = []
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "merge"] and world.merged.get(cmd[-1], BASE) != world.main_tip():
            refused.append(world.clock)
            raise subprocess.CalledProcessError(1, cmd, stderr="Base branch was modified. Review and try the merge "
                                                              "again.")
        if refused and world.clock >= refused[0] + 5 and pull["headRefOid"] == HEAD:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        result = world.run(cmd, **kw)
        if cmd[-1] == "headRefOid,mergeStateStatus" and MAIN not in world.mains:
            world.mains.append(MAIN)  # merge_pr saw a clean state, and main moved right after
            if shown:
                pull.update(baseRefOid=MAIN, mergeStateStatus=shown)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[2] in {"review", "updated", "wait", "moved", "merge", "failure"}] == [
        "review", "wait", "moved", "updated", "wait", "merge"]
    assert len(refused) == 1 and len(world.prompts) == 1
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_fork_refused_after_main_moved_during_review_is_not_a_failure(world, monkeypatch):
    """Another PR merged while the review ran. GitHub showed main's new tip as the fork's base, but kept it CLEAN
    until well after strict branch protection refused the approved head. Only the fork's owner updates its branch."""
    pull = world.prs[0]
    pull["isCrossRepository"] = True
    def advance_main():
        if MAIN not in world.mains:
            world.mains.append(MAIN)
            pull["baseRefOid"] = MAIN
    world.after_review = advance_main
    refused = []
    def run(cmd, **kw):
        if refused and world.clock >= refused[0] + 5:
            pull["mergeStateStatus"] = "BEHIND"
        if cmd[:3] == ["gh", "pr", "merge"] and world.merged.get(cmd[-1], BASE) != world.main_tip():
            refused.append(world.clock)
            raise subprocess.CalledProcessError(1, cmd, stderr="Head branch is out of date.")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert len(refused) >= 3 and not any(r[2] == "failure" for r in rows)
    assert sum(r[2] == "skip" and "only the fork's owner updates" in r[3] for r in rows) == len(refused)
    assert "needs-owner" in ap.tags(pull) and not world.has("gh", "pr", "update-branch")
    assert len(world.prompts) == 1 and pull["state"] == "OPEN"


@pytest.mark.parametrize("shown", ["BLOCKED", "UNKNOWN"])
def test_fork_merge_wait_on_a_new_base_that_it_lacks_is_not_a_failure(world, monkeypatch, shown):
    """Another PR merged while the review ran. GitHub showed main's new tip as the fork's base, but kept the approved
    head BLOCKED or UNKNOWN, not BEHIND, past several merge waits. Only the fork's owner updates its branch."""
    pull = world.prs[0]
    pull["isCrossRepository"] = True
    def advance_main():
        if MAIN not in world.mains:
            world.mains.append(MAIN)
            pull.update(baseRefOid=MAIN, mergeStateStatus=shown)
    world.after_review = advance_main
    def run(cmd, **kw):
        if world.clock >= 300:  # GitHub shows BEHIND at last
            pull["mergeStateStatus"] = "BEHIND"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert not any(r[2] == "failure" for r in rows)
    assert sum(r[2] == "skip" and "main moved" in r[3] for r in rows) >= 4
    assert "needs-owner" in ap.tags(pull) and not world.has("gh", "pr", "update-branch")
    assert len(world.prompts) == 1 and pull["state"] == "OPEN"


@pytest.mark.parametrize("checkout", ["complete", "shallow"])
def test_head_that_gh_finds_up_to_date_while_github_shows_behind_waits_for_a_rerun(world, monkeypatch, checkout):
    """GitHub skipped the approved head's required check, so the merge stopped. GitHub showed the head BEHIND although
    it had main's tip, and gh pr update-branch found it up to date. Only the owner's rerun lets the approval merge.
    Review of PR #103: the owner's checkout can be shallow, with the head as a boundary whose parents it lacks, so
    Git there finds no main's tip in the head."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    def stale_behind():
        pull["mergeStateStatus"] = "BEHIND"
    world.after_review = stale_behind
    def run(cmd, **kw):
        if world.clock >= 30 and pull["mergeStateStatus"] == "BEHIND":
            world.checks = [check(name="lint"), check(name=REQUIRED)]  # the owner reruns the required check
            pull["mergeStateStatus"] = "CLEAN"  # and GitHub catches up
        if cmd[:3] == ["gh", "pr", "update-branch"] and pull["mergeStateStatus"] == "BEHIND":
            world.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "✓ PR branch already up-to-date", "")
        if checkout == "shallow" and cmd[1:3] == ["merge-base", "--is-ancestor"] and (
                Path(kw["cwd"]).resolve() == world.repo.resolve()):
            world.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, "", "")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    # The merge try after the review, and the try after the rerun. The polls in between only wait.
    assert sum(c[-1] == "headRefOid,baseRefName,baseRefOid" for c in world.calls) == 2
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] in {"failure", "updated"} for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == HEAD


def test_skipped_check_on_a_covered_update_stops_merge_tries_while_github_shows_the_old_base(world, monkeypatch):
    """The approved head fell behind, and its update brought only main's content. GitHub skipped the required check
    on the update and showed main's tip as the PR's base late, so merge_pr found main's changes unreviewed before it
    read the checks. Only the owner's rerun lets the approval merge."""
    pull = world.prs[0]
    world.base_lag = 50
    behind_after_review(world, base=BASE)
    skipped = []
    def run(cmd, **kw):
        if skipped and world.clock >= 80:  # the owner reruns the required check
            world.checks = [check(head=COMMIT, name="lint"), check(head=COMMIT, name=REQUIRED)]
        result = world.run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "update-branch"] and not skipped:
            skipped.append(world.clock)
            world.checks = [check(head=COMMIT, name="lint"), check(head=COMMIT, name=REQUIRED, conclusion="skipped")]
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    # The merge try after the update, and the try after the rerun. The polls in between only wait.
    assert sum(c[-1] == "headRefOid,baseRefName,baseRefOid" for c in world.calls) == 2
    assert any(r[2] == "skip" and f"{REQUIRED} on {COMMIT} finished with skipped" in r[3] for r in rows)
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] in {"failure", "unreviewed"} for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_merge_refused_on_an_unmoved_main_is_a_failure(world, monkeypatch):
    """Branch protection refused the merge for another reason. The kept approval retries it without a review."""
    refused = []
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "merge"]:
            refused.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="At least 1 approving review is required.")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 1
    rows = world.rows()
    assert sum(r[2] == "failure" for r in rows) == len(refused) == 3
    assert not any(r[2] == "moved" for r in rows) and len(world.prompts) == 1
    assert any(r[2] == "stop" and "three consecutive failures" in r[3] for r in rows)


@pytest.mark.parametrize("main_moves", [True, False], ids=["main-moved", "main-stayed"])
def test_merge_wait_counts_as_a_failure_only_on_an_unmoved_main(world, monkeypatch, main_moves):
    """GitHub kept the approved head blocked past the wait. Main moved during it, but GitHub showed neither the
    new base nor BEHIND until later."""
    pull = world.prs[0]
    def block():
        if world.ci_done <= world.clock:
            world.ci_done = world.clock + 100
            if main_moves:
                world.mains.append(MAIN)
    world.after_review = block
    def run(cmd, **kw):
        if main_moves and world.clock >= 80 and pull["baseRefOid"] == BASE:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert any(r[2] == "failure" for r in rows) != main_moves
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows) == main_moves
    assert len(world.prompts) == 1 and pull["state"] == "MERGED"
    assert pull["headRefOid"] == (COMMIT if main_moves else HEAD)


@pytest.mark.parametrize("error", ["time-limit", "command"])
@pytest.mark.parametrize("comparison", ["merge-step", "merge_pr"])
def test_comparison_timeout_is_neither_a_failure_nor_a_review(world, monkeypatch, comparison, error):
    """The approval of a head that main moved past waits for checks on its update. On a later poll, comparing the
    update with the approved head runs out of time in the merge step's clone, or in merge_pr."""
    pull = world.prs[0]
    world.ci_seconds = 400
    behind_after_review(world)
    compare = merge_pr.unreviewed_files
    calls = []
    def slow(checkout, reviewed, head, tip, remaining):
        calls.append(checkout)
        # merge_pr compares once on the first poll. A later poll compares in the clone, then in merge_pr.
        if len(calls) == (2 if comparison == "merge-step" else 3):
            if error == "command":
                raise subprocess.TimeoutExpired(["git", "--no-replace-objects", "fetch"], 60)
            raise RuntimeError(f"cannot compare reviewed head {reviewed} with {head}: time limit reached") from (
                TimeoutError("time limit reached"))
        return compare(checkout, reviewed, head, tip, remaining)
    monkeypatch.setattr(merge_pr, "unreviewed_files", slow)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    slowed = calls[1 if comparison == "merge-step" else 2]
    assert (Path(slowed).name == "worktree") == (comparison == "merge-step")
    assert not any(r[2] in {"failure", "unreviewed"} for r in rows)
    assert any(r[2] == "skip" and "ran out of time" in r[3] for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("step", ["queue", "merge-wait"])
def test_timeout_reading_mains_tip_for_a_comparison_keeps_the_approval(world, monkeypatch, step):
    """An update of the approved head is compared with main's tip, and reading that tip ran out of time. The queue
    kept the approval past a merge wait for the update's checks, or the merge wait found GitHub's base older than
    the update's."""
    pull = world.prs[0]
    if step == "queue":
        world.ci_seconds = 400
    else:
        world.base_lag = 30
    behind_after_review(world, base=BASE)
    timed_out = []
    def run(cmd, **kw):
        if cmd[1:2] == ["ls-remote"] and pull["headRefOid"] != HEAD and not timed_out:
            timed_out.append(world.clock)
            raise subprocess.TimeoutExpired(cmd, 60)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert timed_out and timed_out[0] >= world.ci_seconds  # in the queue, once the update's checks passed
    assert not any(r[2] in {"failure", "unreviewed"} for r in rows)
    assert any(r[2] == "skip" and "ran out of time" in r[3] for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("failure", ["timeout", "refused"])
def test_failed_comparison_with_main_in_the_queue_defers_only_its_pr(world, monkeypatch, failure):
    """Review of PR #103: GitHub skipped the approved head's required check, so the merge stopped. Then main moved,
    and on three polls the queue's question whether the head has main's tip ran out of time, or GitHub refused it.
    Another PR was ready for review."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.mains.append(MAIN)
        pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        world.issues.append(issue(2, "docs/**"))
        world.prs.append(pr(21, 2))
        return code
    monkeypatch.setattr(ap, "worker", worker)
    failed, started = [], []
    def run(cmd, **kw):
        if cmd[:2] == ["gh", "api"] and "/compare/" in cmd[2] and len(world.prs) > 1 and len(failed) < 3:
            failed.append(world.clock)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 60)
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 404: No commit found for SHA")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    def start(job, scratch):
        started.append((world.clock, job.item, job.action))
        if job.item != "pr#21":
            return inline_job(job, scratch)
        world.prs[1]["state"] = world.issues[1]["state"] = "CLOSED"  # the other PR's item ends it
        return SimpleNamespace(poll=lambda: 0)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    rows = world.rows()
    assert len(failed) == 3 and (failed[0], "pr#21", "review") in started
    assert sum(r[1] == "pr#20" and r[2] == "wait" and f"whether {HEAD} has main's tip failed" in r[3]
               for r in rows) == 3
    assert not any(r[2] == "failure" for r in rows)
    assert any(r[2] == "merge" and r[3] == f"kept approval of {HEAD}; behind main" for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT
