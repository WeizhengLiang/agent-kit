"""Exercise the merge step: product rules at merge, a head or owner change after review, and main moving
while an approved PR waits for its checks."""
import dataclasses
import json
import subprocess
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
            world.clock += 900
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
    assert world.compared == [(HEAD, COMMIT, BASE)]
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
    assert world.compared == [(HEAD, COMMIT, MAIN)]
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
        assert world.compared == [(HEAD, COMMIT, MAIN)] * 2  # once in each merge try
    else:
        head = SECOND_COMMIT if change == "push" else COMMIT
        assert len(world.prompts) == 2 and head in world.prompts[1] and pull["headRefOid"] == head
    if change == "push":
        assert any(r[2] == "skip" and "src/extra" in r[3] for r in rows)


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


def test_update_that_only_adds_mains_content_merges_without_a_second_review(world):
    """GitHub shows the PR's older base throughout. Against that base, main's own changes look like the head's."""
    pull = world.prs[0]
    world.base_lag = 10 ** 6
    behind_after_review(world, base=BASE)
    assert world.execute() == 0
    assert world.compared == [(HEAD, COMMIT, MAIN)] and pull["baseRefOid"] == BASE
    assert [r[2] for r in world.rows() if r[1] == "pr#20"] == ["review", "updated", "wait", "merge"]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("case", ["older base", "main moves in the wait", "push in the wait", "push at the merge",
                                  "retarget in the comparison"])
def test_head_with_an_unreviewed_change_is_never_merged(world, monkeypatch, case):
    """Only a comparison of the approved head with the new head at main's tip shows the change.

    older base: GitHub shows a base from before main's tip. The author pushes a merge of main that drops a change of
    main's, so against the older base it adds nothing.
    main moves in the wait: an update of the approved head brought main's tip. Main moves again, and reverts a change
    that the review has too. Against the first update, the second one adds only main's content.
    push in the wait, push at the merge: the author pushes while the checks run, or as GitHub merges.
    retarget in the comparison: the author pushes a change that the branch release has too. merge_pr's first read shows
    the PR into release, and each later read shows it into main again."""
    pull = world.prs[0]
    later = "9" * 40
    unreviewed, tip = {"main moves in the wait": (UPDATED_AGAIN, later), "older base": (SECOND_COMMIT, MAIN)}.get(
        case, (SECOND_COMMIT, BASE))
    if case == "older base":
        world.mains.append(MAIN)
        world.merged.update({HEAD: MAIN, SECOND_COMMIT: MAIN})
    elif case == "main moves in the wait":
        world.ci_seconds = 300
        behind_after_review(world)
    elif case == "push in the wait":
        world.after_review = lambda: setattr(world, "ci_done", max(world.ci_done, 300))
    changed, merges = [], []
    def change():
        changed.append(world.clock)
        if case == "main moves in the wait":
            pull.update(baseRefOid=later, mergeStateStatus="BEHIND")
        else:
            world.advance_head(SECOND_COMMIT)
    def run(cmd, **kw):
        if not changed and (cmd[-1] == "headRefOid,baseRefName" if case == "older base" else
                            cmd[:3] == ["gh", "pr", "merge"] if case == "push at the merge" else
                            cmd[-1] == "headRefOid,mergeStateStatus" and world.clock >= 100):
            change()
        if cmd[:3] == ["gh", "pr", "merge"]:
            if cmd[-1] != pull["headRefOid"]:
                raise subprocess.CalledProcessError(1, cmd, stderr="Head branch was modified.")
            merges.append((cmd[-1], len(world.prompts)))
        if cmd[-1] == "refs/heads/release":
            return subprocess.CompletedProcess(cmd, 0, f"{later}\trefs/heads/release\n", "")
        if case == "retarget in the comparison" and cmd[-1] == "headRefOid,baseRefName" and not changed:
            change()
            return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(pull, baseRefName="release")), "")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    def compare(checkout, reviewed, head, main, remaining):
        world.compared.append((reviewed, head, main))
        return [b"src/unreviewed"] if (reviewed, head, main) == (HEAD, unreviewed, tip) else []
    monkeypatch.setattr(merge_pr, "unreviewed_files", compare)
    assert world.execute() == 0
    rows = world.rows()
    assert changed and world.compared[-1] == (HEAD, unreviewed, tip)
    assert any(r[2] == "skip" and r[3].endswith("src/unreviewed") for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert merges == [(unreviewed, 2)] and unreviewed in world.prompts[1]  # only its own review merges it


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


def test_head_that_gh_finds_up_to_date_while_github_shows_behind_waits_for_a_rerun(world, monkeypatch):
    """GitHub skipped the approved head's required check, so the merge stopped. GitHub showed the head BEHIND although
    it had main's tip, and gh pr update-branch found it up to date. Only the owner's rerun lets the approval merge.
    Review of PR #103: the owner's checkout can be shallow, with the head as a boundary whose parents it lacks. So
    the queue asks GitHub whether the head has main's tip, and the world refuses that question to Git."""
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
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    # The merge try after the review, and the try after the rerun. The polls in between only wait.
    assert sum(c[-1] == "headRefOid,baseRefName" for c in world.calls) == 2
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] in {"failure", "updated"} for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == HEAD


def test_skipped_check_on_a_covered_update_stops_merge_tries_while_github_shows_the_old_base(world, monkeypatch):
    """The approved head fell behind, and its update brought only main's content. GitHub skipped the required check
    on the update and showed main's tip as the PR's base late. Only the owner's rerun lets the approval merge."""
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
    assert sum(c[-1] == "headRefOid,baseRefName" for c in world.calls) == 2
    assert any(r[2] == "skip" and f"on {COMMIT} finished with skipped" in r[3] for r in rows)
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("updated", [False, True], ids=["approved-head", "after-an-update"])
def test_merge_refused_on_an_unmoved_main_is_a_failure(world, monkeypatch, updated):
    """Branch protection refused the merge for another reason. The kept approval retries it without a review. A pass
    that updated the branch moved the PR head, so the merge step tries once more before it fails."""
    if updated:
        behind_after_review(world)
    refused = []
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "merge"]:
            refused.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="At least 1 approving review is required.")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 1
    rows = world.rows()
    assert sum(r[2] == "failure" for r in rows) == 3 and len(refused) == 3 + updated
    assert sum(r[2] == "moved" for r in rows) == updated and len(world.prompts) == 1
    assert any(r[2] == "stop" and "three consecutive failures" in r[3] for r in rows)


@pytest.mark.parametrize("main_moves", ["old base", "new base", ""], ids=["main-moved", "base-moved", "main-stayed"])
def test_merge_wait_counts_as_a_failure_only_on_an_unmoved_main(world, monkeypatch, main_moves):
    """GitHub kept the approved head blocked past the wait. Main moved during it, but GitHub showed neither the
    new base nor BEHIND until later, or showed the new base and never BEHIND."""
    pull = world.prs[0]
    def block():
        if world.ci_done <= world.clock:
            world.ci_done = world.clock + 100
    world.after_review = block
    def run(cmd, **kw):
        if main_moves and world.clock >= 30 and MAIN not in world.mains:
            world.mains.append(MAIN)
            if main_moves == "new base":
                pull["baseRefOid"] = MAIN
        if main_moves and world.clock >= 80 and pull["baseRefOid"] == BASE:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert any(r[2] == "failure" for r in rows) != bool(main_moves)
    assert any(r[2] == "skip" and "main moved" in r[3] for r in rows) == bool(main_moves)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED"
    assert pull["headRefOid"] == (COMMIT if main_moves == "old base" else HEAD)


@pytest.mark.parametrize("end", ["timeout", "refusal"])
def test_pass_that_ends_the_wait_with_nothing_moved_fails_also_after_an_update(world, monkeypatch, end):
    """Review of PR #181: the first pass updated the branch, and GitHub refused the merge, so the step went on. Neither
    the PR head nor main moved in the second pass. It ran out of time, or GitHub refused the merge as the wait ended.
    The first pass's update does not excuse that failure."""
    pull = world.prs[0]
    behind_after_review(world)
    refused = []
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "merge"] and len(refused) < (2 if end == "refusal" else 1):
            refused.append(cmd)
            if end == "timeout":
                world.ci_done = world.clock + 100
            elif len(refused) == 2:
                world.clock += 60
            raise subprocess.CalledProcessError(1, cmd, stderr="At least 1 approving review is required.")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    steps = [r[2] for r in world.rows() if r[1] == "pr#20"]
    assert steps[:6] == ["review", "updated", "wait", "moved", "wait", "failure"] and "skip" not in steps
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("main_moves", [True, False], ids=["main-moved", "main-stayed"])
def test_behind_state_as_the_wait_ends_fails_only_on_an_unmoved_main(world, monkeypatch, main_moves):
    """Review of PR #181: GitHub showed the head BEHIND as the wait ended, too late for another pass. The step reads
    main's tip and the PR again, as after a timeout: GitHub can show a head BEHIND that has main's tip."""
    pull = world.prs[0]
    world.after_review = lambda: setattr(world, "ci_done", 100)
    shown = []
    def run(cmd, **kw):
        if cmd[-1] == "headRefOid,mergeStateStatus" and world.clock >= 50 and not shown:
            shown.append(world.clock)
            if main_moves:
                world.mains.append(MAIN)
                pull["mergeStateStatus"] = "BEHIND"
            return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(pull, mergeStateStatus="BEHIND")), "")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    steps = [r[2] for r in rows]
    assert shown == [50] and steps[:3] == ["review", "wait", "moved" if main_moves else "failure"]
    assert "is behind its base branch" in rows[2][3] and ("skip" in steps, "failure" in steps) == (
        main_moves, not main_moves)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED"
    assert pull["headRefOid"] == (COMMIT if main_moves else HEAD)


@pytest.mark.parametrize("read", ["headRefOid,baseRefName", "check-runs", "headRefOid,mergeStateStatus"])
def test_failed_read_after_an_update_is_a_failure(world, monkeypatch, read):
    """Review of PR #181: a GitHub read of merge_pr's failed after the step updated the branch. That is neither the end
    of the wait nor a refused merge, so the move of the PR head does not excuse it. The approval stays."""
    pull = world.prs[0]
    behind_after_review(world)
    failed = []
    def run(cmd, **kw):
        # In the update's pass, merge_pr is the first to read the checks of its head.
        if pull["headRefOid"] == COMMIT and (cmd[-1] == read or read in str(cmd[2])) and not failed:
            failed.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 503: Service Unavailable")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert [r[2] for r in rows] == ["review", "updated", "wait", "failure", "merge", "wait", "merge"]
    assert "HTTP 503" in rows[3][3]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("error", ["time-limit", "command"])
def test_comparison_timeout_after_an_update_keeps_the_approval(world, monkeypatch, error):
    """Comparing the update of the approved head with that head ran out of time. The update moved the PR head, so the
    merge step goes on with its next pass."""
    pull = world.prs[0]
    behind_after_review(world)
    timed_out = []
    def slow(checkout, reviewed, head, tip, remaining):
        if not timed_out:
            timed_out.append(head)
            if error == "command":
                raise subprocess.TimeoutExpired(["git", "--no-replace-objects", "fetch"], 60)
            raise RuntimeError(f"cannot compare reviewed head {reviewed} with {head}: time limit reached") from (
                TimeoutError("time limit reached"))
        return world.unreviewed_files(checkout, reviewed, head, tip, remaining)
    monkeypatch.setattr(merge_pr, "unreviewed_files", slow)
    assert world.execute() == 0
    assert timed_out == [COMMIT]
    assert [r[2] for r in world.rows() if r[1] == "pr#20"] == ["review", "updated", "wait", "moved", "wait", "merge"]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("lost", [False, True], ids=["origin-unreachable", "reviewed-commit-lost"])
def test_failed_comparison_drops_the_approval_only_if_origin_lost_the_reviewed_commit(world, monkeypatch, lost):
    """Review of PR #181: Git could not fetch the commits to compare after the step updated the branch. A short network
    failure is a failure of the step, and the next poll merges with the kept approval. Without the reviewed commit,
    nothing can show that the approval covers the update."""
    pull = world.prs[0]
    behind_after_review(world)
    stderr = f"remote error: upload-pack: not our ref {HEAD}" if lost else "Could not resolve host: github.com"
    failed = []
    def compare(checkout, reviewed, head, tip, remaining):
        if not failed:
            failed.append((reviewed, head))
            raise RuntimeError(f"cannot compare reviewed head {reviewed} with {head}: {stderr}") from (
                subprocess.CalledProcessError(128, ["git", "fetch"], b"", stderr))
        return world.unreviewed_files(checkout, reviewed, head, tip, remaining)
    monkeypatch.setattr(merge_pr, "unreviewed_files", compare)
    assert world.execute() == 0
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert failed == [(HEAD, COMMIT)] and stderr in rows[3][3]
    assert [r[2] for r in rows] == ["review", "updated", "wait", *(
        ["skip", "review", "wait", "merge"] if lost else ["failure", "merge", "wait", "merge"])]
    assert len(world.prompts) == 1 + lost and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize(("read", "clock"), [("comparison", 0), ("end of the wait", 60), ("next poll", 400)])
def test_timeout_reading_mains_tip_keeps_the_approval(world, monkeypatch, read, clock):
    """Main moved after the review, and the checks on the update of the approved head outlast the merge wait. Reading
    main's tip ran out of time as merge_pr compared the update, after the merge wait ended, or as the next poll's job
    started. After the first, the step's next pass outlasts the wait with nothing moved, which is a failure."""
    pull = world.prs[0]
    world.ci_seconds = 400
    behind_after_review(world, base=BASE)
    timed_out = []
    def run(cmd, **kw):
        if cmd[1:2] == ["ls-remote"] and pull["headRefOid"] != HEAD and world.clock >= clock and not timed_out:
            timed_out.append(world.clock)
            raise subprocess.TimeoutExpired(cmd, 60)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    rows = world.rows()
    assert timed_out and timed_out[0] - clock < 10
    assert sum(r[2] == "failure" for r in rows) == (read == "comparison")
    assert any(r[2] == "skip" and "ran out of time" in r[3] for r in rows) == (read != "comparison")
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
