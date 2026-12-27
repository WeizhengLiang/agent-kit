"""Exercise one queue item: revalidation, escalation labels, fork pauses, branch updates and a lost home."""
import dataclasses
import json
import math
import os
import re
import shlex
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_job
import autopilot_merge
from autopilot_github import OUTAGE_LIMIT_S, Stale
import merge_pr
import new_hub
import review_grade
import run_workers as launcher
import setup_claude_home
from test_autopilot import (BASE, COMMIT, HEAD, MAIN, REQUIRED, SECOND_COMMIT, TLS, UPDATED_AGAIN, check,
                            claude_world, fail_reads, inline_job, labels, ready_claude_home, ready_worker_home,
                            reasons, runner_hubs, world)
from test_setup_claude_home import REAL_GIT_CONFIG, REAL_RUN, synthetic_store

REAL_UNREVIEWED_FILES = merge_pr.unreviewed_files  # before a world replaces it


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


@pytest.mark.parametrize(("action", "options"), [("review", ("--reviewer", "claude")), ("fix", ())])
def test_checkout_checks_the_clones_git_settings_before_it_fetches_the_pr(claude_world, monkeypatch, tmp_path, action,
                                                                         options):
    """The private clone has main checked out when it fetches the PR head, so an includeIf "onbranch:main" in git's
    settings can name a store for that fetch. The review and the fix check the clone once it is on the PR branch, where
    git no longer names it. The owner's checkout is on another branch, so only the clone's check can find the store.
    A fix round's engine counts as well as the reviewer: the job can go on to a fix."""
    if action == "fix":
        claude_world.checks = [check(conclusion="failure")]
    store = synthetic_store(tmp_path / "stores/main")
    home, include = tmp_path / "home", tmp_path / "main.gitconfig"
    home.mkdir()
    REAL_RUN(["git", "config", "--file", str(include), "credential.helper", f"store --file {shlex.quote(str(store))}"],
             check=True)
    REAL_RUN(["git", "config", "--file", str(home / ".gitconfig"), "includeIf.onbranch:main.path", str(include)],
             check=True)
    REAL_RUN(["git", "symbolic-ref", "HEAD", "refs/heads/owner-topic"], cwd=claude_world.repo, check=True)
    isolated = {"HOME": str(home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    # Real git, with neither the machine's settings nor a deadline from the world's clock.
    monkeypatch.setattr(setup_claude_home, "git_config",
                        lambda folder="/", env=None, deadline=math.inf: REAL_GIT_CONFIG(folder, isolated))

    def run(cmd, **kw):
        if cmd[:2] == ["git", "config"]:  # the kit's reads of git's settings
            return REAL_RUN(cmd, **kw)
        if cmd[:2] == ["git", "clone"]:  # a clone of main, with main checked out
            REAL_RUN(["git", "init", "-q", "-b", "main", cmd[-1]], check=True)
        elif cmd[:2] == ["git", "checkout"] and "-b" in cmd:  # the switch to the PR branch
            REAL_RUN(["git", "symbolic-ref", "HEAD", f"refs/heads/{cmd[cmd.index('-b') + 1]}"], cwd=kw["cwd"],
                     check=True)
        return claude_world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert setup_claude_home.credential_stores() == []  # outside a repository git does not name the store
    assert setup_claude_home.require_denied_stores(claude_world.repo) is None
    assert claude_world.execute(*options) == 1
    stops = [r[3] for r in claude_world.rows() if r[2] == "stop"]
    assert stops and all(re.search(r"git in \S.*/item-[^/]+/worktree names credential stores that the worker Claude "
                                   "home does not deny: ", stop) and f"['{store}']" in stop for stop in stops)
    assert claude_world.has("git", "clone") and not claude_world.has("git", "fetch")
    assert not claude_world.prompts and claude_world.slots == []
    assert not any(label.startswith(("autopilot-fix", "autopilot-invalid-review"))
                   for label in ap.tags(claude_world.prs[0]))


@pytest.mark.parametrize("origin", [None, "https://github.com/octo/checked.git"], ids=["read", "given"])
def test_clone_main_clones_the_origin_url_that_it_gets_or_reads(monkeypatch, tmp_path, origin):
    """review_eval.py gives clone_main the origin URL that it read and checked once. Without that URL, clone_main runs
    the Git commands that autopilot's checkout always ran: it reads origin's URL in the checkout and clones it."""
    calls, ready = [], []

    def run(cmd, **kw):
        calls.append((cmd, kw["cwd"]))
        return subprocess.CompletedProcess(cmd, 0, "https://github.com/octo/project.git\n" if "get-url" in cmd else "",
                                           "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(launcher.ENGINES, "codex", dataclasses.replace(launcher.ENGINES["codex"],
                                                                       folder_ready=ready.append))
    repo, wt = tmp_path / "project", tmp_path / "worktree"
    autopilot_job.clone_main(repo, wt, ("codex", "codex"), **({} if origin is None else {"origin": origin}))
    clone = ["git", "clone", "--quiet", "--no-checkout", "--reference-if-able", repo, "--single-branch", "--branch",
             "main", "--", origin or "https://github.com/octo/project.git", str(wt)]
    assert calls == [*([(["git", "remote", "get-url", "origin"], repo)] if origin is None else []), (clone, repo)]
    assert ready == [wt]


def test_fork_fix_stays_in_the_fork_owners_hub(world):
    world.prs[0]["isCrossRepository"] = True
    world.checks = [check(conclusion="failure")]
    assert world.execute() == 0
    assert not world.has("git", "push") and not world.has("gh", "pr", "update-branch")
    assert any("fork" in row[3] for row in world.rows())


def test_kept_approval_waits_for_a_skipped_required_check(world, monkeypatch):
    """merge_pr refuses a required check that GitHub skipped, so only the owner's rerun lets the approval merge."""
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    def run(cmd, **kw):
        if world.clock >= 20:
            world.checks[1]["conclusion"] = "success"  # the owner reruns the required check
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    # The review's merge try and the try after the rerun. The polls in between only wait.
    assert sum(c[:2] == ["git", "clone"] for c in world.calls) == 2
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"


def test_kept_approval_of_a_behind_head_with_a_skipped_and_a_pending_required_check_updates_it(world, monkeypatch):
    """Two workflows report the required check. GitHub skipped one on the approved head, so the merge stopped.
    Then main moved while the other still ran."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.mains.append(MAIN)
        pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        world.checks.append(check(name=REQUIRED, status="in_progress", conclusion=None))
        return code
    monkeypatch.setattr(ap, "worker", worker)
    assert world.execute() == 0
    rows = world.rows()
    assert any(r[2] == "merge" and r[3] == f"kept approval of {HEAD}; behind main" for r in rows)
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("change", ["rerun", "late-report"])
def test_kept_approval_reviews_an_uncovered_head_only_once_its_required_check_passes(world, monkeypatch, change):
    """GitHub skipped the approved head's required check, so the merge stopped. Then the author pushed beyond the
    review. The required check on the pushed head was rerun while the job compared it with the approved head, or
    reported after an optional check had passed."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    lint, passed = check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [lint, passed] if change == "rerun" else [lint]
        return code
    monkeypatch.setattr(ap, "worker", worker)
    reruns, reviews = [], []
    def run(cmd, **kw):
        if world.clock >= 30 and pull["headRefOid"] == SECOND_COMMIT:
            world.checks = [lint, passed]
        if change == "rerun" and cmd[:2] == ["git", "clone"] and pull["headRefOid"] == SECOND_COMMIT and not reruns:
            reruns.append(world.clock)  # the queue saw the check pass, and the owner reran it
            world.checks = [lint, dict(passed, status="in_progress", conclusion=None)]
        if cmd[0] == "codex":
            reviews.append((world.clock, [dict(c) for c in world.checks]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert len(reviews) == 2 and reviews[1][0] >= 30 and passed in reviews[1][1]
    assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in rows)
    assert any(r[2] == "wait" and f"{REQUIRED} has not reported" in r[3] for r in rows) == (change == "late-report")
    assert not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT


@pytest.mark.parametrize("change", ["poll", "update"])
def test_deferred_review_of_an_uncovered_head_keeps_waiting_for_its_required_check(world, monkeypatch, change):
    """GitHub skipped the approved head's required check, so the merge stopped. Then the author pushed beyond the
    review, and the merge step left the review of the push to a later poll: the owner had rerun the required check, or
    main had moved. GitHub skipped the rerun, or the required check on the update of the push. Only the owner's next
    rerun lets the review start."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)]
        if change == "update":
            world.mains.append(MAIN)
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        return code
    monkeypatch.setattr(ap, "worker", worker)
    deferred, reviews = [], []
    def required(conclusion, status="completed"):
        head = pull["headRefOid"]
        world.checks = [check(head=head, name="lint"), check(head=head, name=REQUIRED, status=status,
                                                              conclusion=conclusion)]
    def run(cmd, **kw):
        if deferred and world.clock >= deferred[0] + 30:
            required("success")  # the owner reruns the required check again
        elif change == "poll" and deferred and world.clock >= deferred[0] + 10:
            required("skipped")
        if cmd[0] == "codex":
            reviews.append([(c["head_sha"], c["name"], c["conclusion"]) for c in world.checks])
        result = world.run(cmd, **kw)
        if not deferred and pull["headRefOid"] != HEAD:
            if change == "poll" and cmd[:2] == ["git", "clone"]:
                deferred.append(world.clock)  # the queue saw the check pass, and the owner reran it
                required(None, "in_progress")
            elif change == "update" and cmd[:3] == ["gh", "pr", "update-branch"] and pull["headRefOid"] == COMMIT:
                deferred.append(world.clock)
                required("skipped")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    head = SECOND_COMMIT if change == "poll" else COMMIT
    assert len(reviews) == 2 and (head, REQUIRED, "success") in reviews[1]
    assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in rows)
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == head


def test_update_process_that_ends_before_its_item_keeps_a_deferred_review_waiting(world, monkeypatch):
    """Review of PR #103: the author pushed beyond the review and main moved, so the merge step left the review of the
    push to a later poll. The process of the push's first update ended before it ran the item, as when its check of
    the checkout fails. GitHub skipped the required check on the update of the push. Only the owner's rerun lets the
    review start."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)]
        world.mains.append(MAIN)
        pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        return code
    monkeypatch.setattr(ap, "worker", worker)
    ended, updated, reviews = [], [], []
    def start(job, scratch):
        if job.action == "update" and not ended:
            ended.append(world.clock)
            return SimpleNamespace(poll=lambda: 1)  # the process exits before it runs the item
        return inline_job(job, scratch)
    def required(conclusion):
        head = pull["headRefOid"]
        world.checks = [check(head=head, name="lint"), check(head=head, name=REQUIRED, conclusion=conclusion)]
    def run(cmd, **kw):
        if updated and world.clock >= updated[0] + 30:
            required("success")  # the owner reruns the required check
        if cmd[0] == "codex":
            reviews.append([(c["head_sha"], c["name"], c["conclusion"]) for c in world.checks])
        result = world.run(cmd, **kw)
        if not updated and cmd[:3] == ["gh", "pr", "update-branch"] and pull["headRefOid"] == COMMIT:
            updated.append(world.clock)
            required("skipped")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    rows = world.rows()
    assert ended and updated and ended[0] < updated[0]
    assert len(reviews) == 2 and (COMMIT, REQUIRED, "success") in reviews[1]
    assert any(r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3] for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_merge_process_that_ends_before_its_item_keeps_the_approval_as_the_check_guard(world, monkeypatch):
    """Review of PR #103: GitHub skipped the approved head's required check, so the merge stopped. The author pushed
    beyond the review, and GitHub skipped the required check on the push too, so the kept approval waited. Then main
    moved, and the process of the next merge try ended before it ran the item. GitHub skipped the required check on
    the update of the push. Only the owner's rerun lets the review start."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    pushed, ended, updated, reviews = [], [], [], []
    def required(conclusion):
        head = pull["headRefOid"]
        world.checks = [check(head=head, name="lint"), check(head=head, name=REQUIRED, conclusion=conclusion)]
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        pushed.append(world.clock)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        required("skipped")
        return code
    monkeypatch.setattr(ap, "worker", worker)
    def start(job, scratch):
        if job.action == "merge" and not ended:
            ended.append(world.clock)
            return SimpleNamespace(poll=lambda: 1)  # the process exits before it runs the item
        return inline_job(job, scratch)
    def run(cmd, **kw):
        if pushed and world.clock >= pushed[0] + 2 and MAIN not in world.mains:  # once the queue waited on the push
            world.mains.append(MAIN)
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
        if updated and world.clock >= updated[0] + 30:
            required("success")  # the owner reruns the required check
        if cmd[0] == "codex":
            reviews.append([(c["head_sha"], c["name"], c["conclusion"]) for c in world.checks])
        result = world.run(cmd, **kw)
        if not updated and cmd[:3] == ["gh", "pr", "update-branch"] and pull["headRefOid"] == COMMIT:
            updated.append(world.clock)
            required("skipped")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    rows = world.rows()
    waits = [r for r in rows if r[2] == "wait" and f"{REQUIRED} finished with skipped" in r[3]]
    assert any(f"kept approval of {HEAD}" in r[3] for r in waits)
    assert ended and updated and ended[0] < updated[0]
    assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in rows)
    assert any("approval does not cover the head" in r[3] for r in waits)
    assert len(reviews) == 2 and (COMMIT, REQUIRED, "success") in reviews[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_fallback_review_reads_the_checks_again_once_it_has_a_reviewer_slot(world, monkeypatch):
    """GitHub skipped the approved head's required check, so the merge stopped. The author pushed beyond the review,
    and the required check passed on the push. The owner reran it while the review of the push waited for a reviewer
    slot."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    lint, passed = check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [lint, passed]
        return code
    monkeypatch.setattr(ap, "worker", worker)
    reruns, reviews = [], []
    @contextmanager
    def slot():
        if pull["headRefOid"] == SECOND_COMMIT and not reruns:
            reruns.append(world.clock)
            world.checks = [lint, dict(passed, status="in_progress", conclusion=None)]
        yield ()
    monkeypatch.setitem(launcher.ENGINES, "codex", dataclasses.replace(launcher.ENGINES["codex"], slot=slot))
    def run(cmd, **kw):
        if reruns and world.clock >= reruns[0] + 30:
            world.checks = [lint, passed]
        if cmd[0] == "codex":
            reviews.append([dict(c) for c in world.checks])
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert reruns and len(reviews) == 2 and reviews[1] == [lint, passed]
    assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in rows)
    assert not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT


def test_review_of_an_uncovered_head_that_requests_changes_starts_a_fix_round_while_its_checks_run_again(world,
                                                                                                         monkeypatch):
    """The review of a push beyond the kept approval requested changes. The owner reran the required check while the
    review ran, and the fix round needs no passed check."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)]
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
        return code
    monkeypatch.setattr(ap, "worker", worker)
    def rerun():
        if pull["headRefOid"] == SECOND_COMMIT:
            world.checks[1].update(status="in_progress", conclusion=None)
    world.after_review = rerun
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"  # stop the queue after the fix round
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute()
    assert world.has("git", "push") and "autopilot-fix-1" in ap.tags(pull)
    assert len(world.prompts) == 3 and "handle the empty list" in world.prompts[-1]


def test_kept_approval_of_an_uncovered_head_waits_for_its_update_and_checks(world):
    """After the review, the author pushed beyond it and main moved. The pushed head's checks failed."""
    pull = world.prs[0]
    def push_and_move_main():
        if pull["headRefOid"] == HEAD:
            world.advance_head(SECOND_COMMIT)
            world.checks = [check(head=SECOND_COMMIT, conclusion="failure", name=REQUIRED)]
            world.unreviewed = [b"src/extra"]
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
    world.after_review = push_and_move_main
    assert world.execute() == 0
    assert any(r[2] == "unreviewed" and "src/extra" in r[3] for r in world.rows())
    # The second review reads the update of the pushed head, once its checks pass.
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize(("action", "steps"), [
    ("review", ["review", "wait", "merge"]),
    ("fix", ["fix", "label", "push", "review", "wait", "merge"]),
    ("update", ["update", "label", "push", "review", "wait", "merge"]),
    ("merge", ["review", "wait", "skip", "merge", "covered", "wait", "merge"]),
])
def test_every_action_checks_out_a_pr_whose_old_base_github_still_shows(world, monkeypatch, action, steps):
    """Autopilot run of 2026-12-17: main had moved hours before, and GitHub still showed older bases for the
    conflicting PRs #103 and #107. Each of their updates stopped with "branch moved before checkout"."""
    pull = world.prs[0]
    world.mains.append(MAIN)  # GitHub shows BASE as the PR's base
    if action == "fix":
        world.checks = [check(conclusion="failure")]
    elif action == "update":
        pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    elif action == "merge":
        # GitHub skipped the approved head's required check, so the merge waited. Then an update of the approved head
        # brought main's tip and nothing else, and its checks passed. Against BASE, main's changes look unreviewed.
        world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
        first_worker = ap.worker
        def worker(job, scratch):
            code = first_worker(job, scratch)
            monkeypatch.setattr(ap, "worker", first_worker)
            world.advance_head(COMMIT)
            world.merged[COMMIT] = MAIN
            return code
        monkeypatch.setattr(ap, "worker", worker)
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:  # the fix round resolved the conflicts
            pull.update(mergeStateStatus="CLEAN", mergeable="MERGEABLE")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")  # the code before the fix skipped each poll's item until this deadline
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert [r[3] for r in rows if r[2] == "skip" and "checkout" in r[3]] == []
    assert [r[2] for r in rows] == steps
    assert pull["state"] == "MERGED" and pull["baseRefOid"] == BASE
    if action == "merge":  # the merge compares the update with the approved head only against main's tip
        assert world.compared == [(HEAD, COMMIT, MAIN)] and pull["headRefOid"] == COMMIT
        assert rows[-1][3] == f"approved {COMMIT}, merged {COMMIT}"


@pytest.mark.parametrize("approval", ["review", "kept"])
def test_rules_table_that_main_added_after_the_base_github_shows_gates_the_merge(world, monkeypatch, approval):
    """GitHub still shows the older base of a conflicting PR, from before main added a rules table. The conflict fix
    merges main's tip and deletes the table. Its review approves it, or a later poll merges it with the kept approval
    once the owner reruns a required check that GitHub skipped. Either merge leaves that deletion to the owner."""
    pull = world.prs[0]
    pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    world.mains.append(MAIN)
    world.rules_revisions.add(MAIN)  # COMMIT, the head that the conflict fix pushes, has no table
    refused = []
    def refuse(rules, head, remaining):
        refused.append(head)
        raise merge_pr.RulesRefused(f"{rules.name} at {head}: no such file", head)
    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:  # the fix round resolved the conflicts
            world.merged[COMMIT] = MAIN
            pull.update(mergeStateStatus="CLEAN", mergeable="MERGEABLE")
            if approval == "kept":
                world.checks = [check(head=COMMIT, name="lint"),
                                check(head=COMMIT, name=REQUIRED, conclusion="skipped")]
        return result
    monkeypatch.setattr(subprocess, "run", run)
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        if job.action == "review" and approval == "kept":
            world.checks[1]["conclusion"] = "success"  # the owner reruns the required check
        return code
    monkeypatch.setattr(ap, "worker", worker)
    world.execute("--hours", "0.01")
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert refused == [COMMIT] and "needs-owner" in ap.tags(pull)
    assert pull["state"] == "OPEN" and not world.has("gh", "pr", "merge") and pull["baseRefOid"] == BASE
    assert any(r[2] == "merge" and r[3].startswith(f"kept approval of {COMMIT}") for r in rows) == (approval == "kept")


@pytest.mark.parametrize("moved", ["head", "main at the clone", "main after the clone"])
def test_a_move_during_checkout_stops_the_job_while_github_shows_an_old_base(world, monkeypatch, moved):
    """GitHub still shows an older base than main's tip. While the job checks out the PR, its author pushes, or another
    PR merges as the job clones main or after it did. The next poll reviews the PR again."""
    pull = world.prs[0]
    world.mains.append(MAIN)
    later = "9" * 40
    moves = []
    def run(cmd, **kw):
        if not moves and cmd[:2] == ["git", "clone"] and moved != "main after the clone":
            moves.append(cmd)
            if moved == "head":
                world.advance_head(SECOND_COMMIT)
            else:
                world.mains.append(later)
        result = world.run(cmd, **kw)
        if not moves and cmd[:3] == ["git", "rev-parse", "FETCH_HEAD"] and moved == "main after the clone":
            moves.append(cmd)
            world.mains.append(later)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    reason = {"head": "branch moved before checkout",
              "main at the clone": f"main moved from {MAIN} to {later} before checkout",
              "main after the clone": f"main moved from {MAIN} to {later} during checkout"}[moved]
    assert [r[2:4] for r in rows if r[2] in {"review", "skip"}] == [
        ["review", "head checks passed"], ["skip", reason], ["review", "head checks passed"]]
    assert len(world.prompts) == 1 and pull["state"] == "MERGED"
    assert pull["headRefOid"] == (SECOND_COMMIT if moved == "head" else HEAD)


@pytest.mark.parametrize("shown", ["old base", "main's tip"])
def test_main_moving_while_a_fix_collects_ci_logs_stops_the_fix(world, monkeypatch, shown):
    """Review of PR #113: another PR merged while the fix read the failed job's log, and made this PR conflict. GitHub
    showed main's tip as the PR's base, or not yet. The fix round must not start on main's new tip: the next poll
    sees the conflict and resolves it."""
    pull = world.prs[0]
    world.checks = [check(conclusion="failure")]
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "run", "view"] and MAIN not in world.mains:
            world.mains.append(MAIN)
            pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
            if shown == "main's tip":
                pull["baseRefOid"] = MAIN
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"  # stop the queue once a round pushed
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert [r[0] for r in rows] == ["fix", "skip", "update", "label", "push"], rows
    assert rows[1][1] == f"main moved from {BASE} to {MAIN} before checkout"
    assert len(world.prompts) == 1 and "Resolve the merge conflicts" in world.prompts[0]
    assert rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT},")


@pytest.mark.parametrize(("when", "reason"), [
    ("during the first check", f"main moved from {BASE} to {MAIN}"), ("as the job starts", "PR baseRefOid changed"),
])
@pytest.mark.parametrize("action", ["update", "fix", "review", "merge"])
def test_main_moving_during_the_first_github_check_stops_the_job_before_a_fix_label(world, monkeypatch, action, when,
                                                                                    reason):
    """Review round 3 of PR #113: the job read main's tip only after its first check of the issue and the PR, so it
    missed a move of main right after that check. Another PR merges and makes this PR conflict, during that check while
    GitHub still shows the older base, or as the job starts while GitHub shows main's new tip as the base. The job
    stops before it uses a fix label, and the next poll resolves the conflicts with main's new tip."""
    pull = world.prs[0]
    if action == "update":
        pull["mergeStateStatus"] = "BEHIND"
    elif action == "fix":
        world.checks = [check(conclusion="failure")]
    elif action == "merge":  # GitHub skipped the approved head's required check, so the approval waits for a rerun
        world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    def move_main():
        world.mains.append(MAIN)
        pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
        if when == "as the job starts":
            pull["baseRefOid"] = MAIN
    started = []
    first_worker = ap.worker
    def worker(job, scratch):
        started.append(job.action)
        if when == "as the job starts" and job.action == action and MAIN not in world.mains:
            move_main()
        return first_worker(job, scratch)
    monkeypatch.setattr(ap, "worker", worker)
    def run(cmd, **kw):
        if action == "merge" and world.clock >= 20 and pull["headRefOid"] == HEAD:
            world.checks[1]["conclusion"] = "success"  # the owner reruns the required check
        if started[-1:] == [action] and MAIN not in world.mains and cmd[:3] == ["gh", "issue", "view"]:
            move_main()
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:  # the conflict fix resolved the conflicts
            world.issues[0]["state"] = "CLOSED"  # stop the queue
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    stop = rows.index(["skip", reason])
    assert rows[stop - 1][0] == action and not any(r[0] == "label" for r in rows[:stop]), rows
    assert [r[0] for r in rows[stop:]] == ["skip", "update", "label", "push"], rows
    assert rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT},") and ap.tags(pull) == {"autopilot-fix-1"}
    assert world.has("git", "merge", "--no-ff", "--no-commit", MAIN)
    assert len(world.prompts) == 1 + (action == "merge") and "Resolve the merge conflicts" in world.prompts[-1]


def test_kept_approval_stays_the_reviewed_head_after_a_covered_head_stops(world, monkeypatch):
    """Review of PR #113: coverage is not transitive. The review changed two files, and main landed the same change to
    one of them. A covered update of the approved head then matches main in that file. GitHub showed the old base, so
    the merge expected the covered update. Main moved again, and its update reverted that change. Against the covered
    update the revert looks like main's own content. Against the review it does not."""
    pull = world.prs[0]
    later = "9" * 40
    world.mains.append(MAIN)  # GitHub shows BASE as the PR's base throughout
    world.base_lag = 10 ** 6
    world.update_heads = [UPDATED_AGAIN]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):  # the merge stopped on the skipped check, and an update brought main's tip
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(COMMIT)
        world.merged[COMMIT] = MAIN
        return code
    monkeypatch.setattr(ap, "worker", worker)
    def run(cmd, **kw):
        if cmd[-1] == "headRefOid,mergeStateStatus" and pull["headRefOid"] == COMMIT and later not in world.mains:
            world.mains.append(later)  # main moves while the merge of the covered update waits
            pull["mergeStateStatus"] = "BEHIND"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    def compare(checkout, reviewed, head, tip, remaining):
        if (reviewed, head) == (HEAD, UPDATED_AGAIN):
            world.compared.append((reviewed, head, tip))
            return [b"src/shared"]  # the review's change that main reverted
        return world.unreviewed_files(checkout, reviewed, head, tip, remaining)
    monkeypatch.setattr(merge_pr, "unreviewed_files", compare)
    assert world.execute() == 0
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert any(r[2] == "covered" and r[3].startswith(f"approval of {HEAD} covers {COMMIT}") for r in rows)
    assert any(r[2] == "skip" and r[3].startswith(f"PR head moved from {COMMIT} to {UPDATED_AGAIN}") for r in rows)
    # The next poll compares the update with the review, not with the covered update, and reviews it again.
    assert (HEAD, UPDATED_AGAIN, later) in world.compared and (COMMIT, UPDATED_AGAIN, later) not in world.compared
    assert any(r[2] == "unreviewed" and "src/shared" in r[3] for r in rows)
    assert len(world.prompts) == 2 and UPDATED_AGAIN in world.prompts[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == UPDATED_AGAIN


def test_push_during_the_merge_is_compared_with_mains_tip_while_github_shows_an_old_base(world, monkeypatch):
    """Review of PR #113: merge_pr compares a head other than the approved one with the base that GitHub shows. The
    author pushed a merge of main as the merge began. It kept the reviewed tree and dropped a change of main's, so
    against GitHub's old base it adds nothing. Merging it would revert main's change without a review."""
    pull = world.prs[0]
    world.mains.append(MAIN)  # GitHub shows BASE as the PR's base
    world.merged[HEAD] = MAIN  # the approved head has main's tip, as after a conflict fix
    def run(cmd, **kw):
        if cmd[-1] == "headRefOid,baseRefName,baseRefOid" and pull["headRefOid"] == HEAD:
            world.advance_head(SECOND_COMMIT)  # a push that GitHub shows to merge_pr's first read
            world.merged[SECOND_COMMIT] = MAIN
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    def compare(checkout, reviewed, head, tip, remaining):
        world.compared.append((reviewed, head, tip))
        return [b"src/from-main"] if (head, tip) == (SECOND_COMMIT, MAIN) else []
    monkeypatch.setattr(merge_pr, "unreviewed_files", compare)
    assert world.execute() == 0
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert world.compared[0] == (HEAD, SECOND_COMMIT, BASE)  # merge_pr's comparison finds nothing
    assert any(r[2] == "skip" and r[3].startswith(f"PR head moved from {HEAD} to {SECOND_COMMIT}") for r in rows)
    assert any(r[2] == "unreviewed" and "src/from-main" in r[3] for r in rows)
    assert len(world.prompts) == 2 and SECOND_COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT


def test_timeout_reading_mains_tip_for_the_checkout_defers_the_item(world, monkeypatch):
    """Reading main's tip from origin ran out of time before the job checked out the PR. As after a timeout reading it
    for a comparison, the next poll tries again."""
    pull = world.prs[0]
    world.mains.append(MAIN)
    timed_out = []
    def run(cmd, **kw):
        if cmd[:2] == ["git", "ls-remote"] and not timed_out:
            timed_out.append(cmd)
            raise subprocess.TimeoutExpired(cmd, 60)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert [r[2] for r in rows] == ["review", "skip", "review", "wait", "merge"], rows
    assert rows[1][3].startswith("reading main's tip ran out of time")
    assert len(world.prompts) == 1 and pull["state"] == "MERGED"


def test_each_review_has_a_review_row_that_names_its_stored_verdict(world, monkeypatch):
    """A kept approval did not cover a push, whose required check had passed, so the merge job reviewed the push. The
    queue's row for that job named a merge, so the job writes the review row."""
    pull = world.prs[0]
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)  # its required check passed
        world.unreviewed = [b"src/extra"]
        return code
    monkeypatch.setattr(ap, "worker", worker)
    assert world.execute() == 0
    assert len(world.prompts) == 2 and pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    steps = [(r[2], r[3]) for r in rows if r[2] in {"review", "merge", "unreviewed"}]
    assert steps[0] == ("review", "head checks passed") and steps[-2:] == [
        ("review", "the kept approval does not cover the head"), ("merge", f"approved {SECOND_COMMIT}, merged "
                                                                          f"{SECOND_COMMIT}")]
    folder = world.repo.parent / "project-wt/logs/reviews"
    assert [r[4] for r in rows if r[2] == "review"] == [str(folder / f"pr20-{head[:12]}.json")
                                                        for head in (HEAD, SECOND_COMMIT)]
    assert {path.name: json.loads(path.read_text())["head"] for path in folder.iterdir()} == {
        f"pr20-{head[:12]}.json": head for head in (HEAD, SECOND_COMMIT)}


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "store-failed"])
def test_a_review_row_names_its_verdict_where_audit_would_change_the_path(world, monkeypatch, tmp_path, stored):
    """Review of PR #131: audit() writes each field with its runs of whitespace collapsed, so in a hub at "product  hub"
    the review row named a file that does not exist. That row, and the failure row of a verdict that could not be
    stored, name the file relative to the logs folder, which holds the audit log."""
    hub = world.repo.parent.rename(world.repo.parent.with_name("product  hub"))
    owner = tmp_path / "production"
    (owner / "hubs.toml").write_text("hubs = " + json.dumps([str(owner), str(hub)]))
    monkeypatch.chdir(hub / "notes/today")
    world.repo = hub / "project"
    if not stored:
        def store(path, review):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(review_grade, "store", store)
    assert world.execute() == 0
    assert world.prs[0]["state"] == "MERGED"
    logs = hub / "project-wt/logs"
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    [review] = [r for r in rows if r[2] == "review"]
    assert review[4] == f"reviews/pr20-{HEAD[:12]}.json"
    if stored:
        assert json.loads((logs / review[4]).read_text(encoding="utf-8"))["head"] == HEAD
        assert not [r for r in rows if r[2] == "failure"]
    else:
        [failure] = [r for r in rows if r[2] == "failure"]
        assert failure[4] == review[4] and (logs / failure[4]).read_bytes() == b""


@pytest.mark.parametrize("during", ["update", "label"])
def test_a_change_that_the_network_failed_waits_for_the_next_poll(world, monkeypatch, during):
    """The item ends without a failure that counts. It repeats no change: the next poll reads the PR first."""
    pull = world.prs[0]
    if during == "update":
        pull["mergeStateStatus"] = "BEHIND"
        change = ["gh", "pr", "update-branch"]
    else:
        pull["labels"] = labels("autopilot-invalid-review-2")
        change = ["gh", "pr", "edit"]
    failed = []

    def run(cmd, **kw):
        if cmd[:3] == change and not failed:
            failed.append(len(world.calls))
            if kw["check"]:
                raise subprocess.CalledProcessError(1, cmd, "", TLS)
            return subprocess.CompletedProcess(cmd, 1, "", TLS)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    after = world.calls[failed[0]:]
    assert ["gh", "pr", "view"] in [c[:3] for c in after[:[c[:3] for c in after].index(change)]]
    assert len(reasons(world, "network")) == 1 and TLS in reasons(world, "network")[0]
    assert not reasons(world, "failure")
    assert pull["state"] == "MERGED" if during == "update" else "needs-owner" in ap.tags(pull)


REFUSED = "gh: Resource not accessible by personal access token (HTTP 403)"


@pytest.mark.parametrize("answer", ["back", "still lost", "refused"])
def test_a_read_that_fails_in_the_merge_wait_keeps_the_approval(world, monkeypatch, answer):
    """merge_pr left the error of a failed read in the item's output. Review of PR #154: the merge step then repeated
    each failed read at once, so a refusal whose repeat got an answer became a skip."""
    tries = []

    def fails(cmd):
        if cmd[-1] == "headRefOid,mergeStateStatus" and len(tries) < {"back": 1, "still lost": 5, "refused": 1}[answer]:
            tries.append(world.clock)
            return REFUSED if answer == "refused" else TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute() == 0
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"
    assert set(reasons(world, "skip")) <= {"open closing PR"}  # the issue's own row, not the PR's
    waits = [r.split(":")[0] for r in reasons(world, "network") if r.startswith("trying")]
    assert waits == [f"trying gh pr view again in {s} s" for s in {"back": [5], "still lost": [5, 15, 30, 60],
                                                                   "refused": []}[answer]]
    assert len(reasons(world, "network")) - len(waits) == (answer == "still lost")
    assert [REFUSED in r for r in reasons(world, "failure")] == ([True] if answer == "refused" else [])
    # The item goes on after its wait. Otherwise a later poll merges with the kept approval.
    kept = [] if answer == "back" else [f"kept approval of {HEAD}; head checks passed"]
    assert reasons(world, "merge")[:-1] == kept


def test_a_read_in_the_merge_wait_never_waits_past_it(world, monkeypatch):
    seen = []

    def fails(cmd):
        if cmd[-1] == "headRefOid,mergeStateStatus" and world.clock < 100:
            seen.append(world.clock)
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute("--merge-wait", "40") == 0
    assert seen[:3] == [0, 5, 20] and seen[3] < 40  # the next poll's first try, and not one 30 s later
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED" and not reasons(world, "failure")


@pytest.mark.parametrize("error", [TLS, REFUSED], ids=["network", "refused"])
def test_a_merge_that_the_network_failed_is_no_failure_and_never_repeated_blindly(world, monkeypatch, error):
    """Review of PR #154: gh pr merge printed its error to the item's output, so a reset connection counted as a
    failure once the reads of the PR's state got their answers. Three of them stopped the run."""
    merges = []

    def fails(cmd):
        if cmd[:3] == ["gh", "pr", "merge"]:
            merges.append(len(world.calls))
            return error if len(merges) <= 4 else None
    fail_reads(world, monkeypatch, fails)
    code = world.execute()
    assert len(world.prompts) == 1
    if error == REFUSED:
        assert code == 1 and len(merges) == 3 and reasons(world, "stop") == ["three consecutive failures"]
        assert all(REFUSED in r for r in reasons(world, "failure")) and not reasons(world, "network")
        return
    assert code == 0 and len(merges) == 5 and world.prs[0]["state"] == "MERGED"
    assert len(reasons(world, "network")) == 4 and all(TLS in r for r in reasons(world, "network"))
    assert not reasons(world, "failure")
    for before, after in zip(merges, merges[1:]):  # each merge comes after a new read of the PR and its checks
        between = [c[:3] for c in world.calls[before + 1:after]]
        assert ["gh", "pr", "view"] in between and any(c[:2] == ["gh", "api"] for c in between)


@pytest.mark.parametrize("error", [TLS, None], ids=["handshake", "hung"])
def test_a_launch_waits_out_an_outage_after_its_worker_ended(world, monkeypatch, error):
    """Review of PR #154: a read that hung as the launch checked the issue before its commit ended the launch. Its
    worktree kept later polls from launching the issue again, so the run ended well without a PR."""
    world.prs, ended = [], []
    world.after_fix = lambda: ended.append(world.clock)
    worktrees = subprocess.run

    def run(cmd, **kw):
        result = worktrees(cmd, **kw)
        if cmd[:3] == ["git", "worktree", "add"]:
            world.worktrees = f"worktree {cmd[-2]}\nHEAD {HEAD}\nbranch refs/heads/{cmd[-3]}\n\n"
        return result
    monkeypatch.setattr(subprocess, "run", run)
    fail_reads(world, monkeypatch, lambda cmd: (error or subprocess.TimeoutExpired(cmd, 60)) if (
        ended and world.clock < ended[0] + 1800 and cmd[:3] == ["gh", "issue", "view"]) else None)
    assert world.execute() == 0
    assert sum(c[:3] == ["gh", "pr", "create"] for c in world.calls) == 1 and world.clock >= 1800
    assert len(reasons(world, "opened")) == 1 and world.prs[0]["state"] == "MERGED"
    assert not reasons(world, "failure")
    assert all(r.startswith("trying gh issue view") for r in reasons(world, "network"))


def test_an_outage_that_outlasts_a_waiting_launch_stops_the_run(world, monkeypatch):
    world.prs, ended = [], []
    world.after_fix = lambda: ended.append(world.clock)
    fail_reads(world, monkeypatch, lambda cmd: TLS if ended and cmd[:3] == ["gh", "issue", "view"] else None)
    assert world.execute() == 1
    assert reasons(world, "stop") == [f"network outage of more than 60 minutes: {TLS}"]
    assert not world.has("git", "commit") and not reasons(world, "failure")


@pytest.mark.parametrize("error", ["The requested URL returned error: 403", "fatal: remote error: upload-pack: not our "
                                   "ref"], ids=["refused", "commit-gone"])
def test_a_refused_fetch_for_the_comparison_asks_origin_once(world, monkeypatch, error):
    """Review of PR #154: the merge step fetched the approved commit, and after a refusal the comparison fetched it
    again. The head is not covered, as before, so its next review waits for its checks."""
    pull = world.prs[0]
    world.ci_seconds = 400

    def advance_main():
        if pull["headRefOid"] == HEAD:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
    world.after_review = advance_main
    fetches, compare = [], merge_pr.unreviewed_files

    def unreviewed_files(checkout, *args):
        if checkout.name == "worktree":  # the world leaves out merge_pr's own fetch, here in the item's clone
            subprocess.run(["git", "--no-replace-objects", "fetch", "origin", HEAD], cwd=checkout, check=True)
        return compare(checkout, *args)
    monkeypatch.setattr(merge_pr, "unreviewed_files", unreviewed_files)

    def run(cmd, **kw):
        if cmd[:3] == ["git", "cat-file", "-e"] and cmd[3].startswith(HEAD):
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if "fetch" in cmd and cmd[-1] == HEAD:
            fetches.append(cmd)
            raise subprocess.CalledProcessError(128, cmd, "", error)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    assert len(fetches) == 1 and not reasons(world, "network") and not reasons(world, "failure")
    assert reasons(world, "unreviewed") == [f"approval of {HEAD} does not cover {COMMIT}: cannot compare reviewed head "
                                            f"{HEAD} with {COMMIT}: {error}"]
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1] and pull["state"] == "MERGED"


def test_network_failure_in_the_comparison_with_the_approved_head_keeps_the_approval(world, monkeypatch):
    """The approval of a head that main moved past waits for checks on its update. On a later poll the clone lacks the
    approved head, and the network fails its fetch. The comparison's own fetch took that for an uncovered head."""
    pull = world.prs[0]
    world.ci_seconds = 400

    def advance_main():
        pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
    world.after_review = advance_main
    fetches = []

    def run(cmd, **kw):
        if cmd[:3] == ["git", "cat-file", "-e"] and cmd[3].startswith(HEAD):
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if cmd[:2] == ["git", "fetch"] and cmd[-1] == HEAD:
            fetches.append(cmd)
            if len(fetches) <= 5:
                raise subprocess.CalledProcessError(1, cmd, "", "fatal: unable to access 'https://github.com/': "
                                                                "Could not resolve host: github.com")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--merge-wait", "60") == 0
    assert len(fetches) == 6 and not reasons(world, "unreviewed") and not reasons(world, "failure")
    assert len(reasons(world, "network")) == 5
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_a_hung_fetch_for_merge_prs_own_comparison_defers_the_merge_until_the_outage_is_too_long(world, monkeypatch):
    """Review of PR #154: merge_pr fetched the update of the approved head in the owner's checkout with one attempt of
    its own. The merge step deferred the merge when that ran out of time, and the queue never heard of the outage."""
    pull, fetches = world.prs[0], []

    def advance_main():
        if pull["headRefOid"] == HEAD:
            pull.update(baseRefOid=MAIN, mergeStateStatus="BEHIND")
    world.after_review = advance_main

    def unreviewed_files(checkout, *args):
        return (world.unreviewed_files if checkout.name == "worktree" else REAL_UNREVIEWED_FILES)(checkout, *args)
    monkeypatch.setattr(merge_pr, "unreviewed_files", unreviewed_files)

    def run(cmd, **kw):
        if cmd[:4] == ["git", "--no-replace-objects", "cat-file", "-e"]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"")
        if cmd[:3] == ["git", "--no-replace-objects", "fetch"]:
            fetches.append(world.clock)
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--interval", "180", "--hours", "3") == 1
    assert fetches[:3] == [0, 5, 20]
    [stop] = reasons(world, "stop")
    assert stop.startswith("network outage of more than 60 minutes: ") and "'fetch'" in stop and "timed out" in stop
    assert OUTAGE_LIMIT_S < world.clock < OUTAGE_LIMIT_S + 900
    assert any("ran out of time" in r for r in reasons(world, "skip")) and not reasons(world, "failure")
    assert not reasons(world, "unreviewed") and len(world.prompts) == 1 and pull["state"] == "OPEN"
    assert any(r.startswith(f"kept approval of {HEAD}") for r in reasons(world, "merge"))


def test_an_item_reports_the_remote_call_behind_a_deferred_merge(world, monkeypatch, tmp_path):
    """Review of PR #154: its report said that the network ended it, and named no call."""
    def perform(job, scratch):
        try:
            raise subprocess.TimeoutExpired(["git", "--no-replace-objects", "fetch", "origin", HEAD], 60)
        except subprocess.TimeoutExpired as exc:
            raise Stale("comparing ran out of time") from exc
    monkeypatch.setattr(ap.Job, "perform", perform)
    job = ap.Job(str(world.repo), "octo/project", world.prs[0]["url"], "codex", str(tmp_path / "log"), world.issues[0],
                 "merge", world.prs[0], approved=HEAD)
    assert ap.worker(job, tmp_path) == 0
    report = json.loads((tmp_path / "network").read_text())
    [[at, call, error]] = report["events"]
    assert report["lost"] and call == f"git --no-replace-objects fetch origin {HEAD}" and "timed out" in error
    assert (tmp_path / "approval").read_text() == HEAD


@pytest.mark.parametrize("answer", ["back", "still lost", "refused"])
def test_a_fetch_for_the_rules_check_that_the_network_failed_does_not_hand_the_pr_to_its_owner(
        world, monkeypatch, answer):
    """merge_pr takes any failed fetch of the head for a refusal by the product rules, which pauses the PR."""
    tries = []

    def run(cmd, **kw):
        if cmd[:4] == ["git", "--no-replace-objects", "cat-file", "-e"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if cmd[:3] == ["git", "--no-replace-objects", "fetch"]:
            tries.append(world.clock)
            if len(tries) <= {"back": 1, "still lost": 5, "refused": 1}[answer]:
                raise subprocess.CalledProcessError(128, cmd, "", "fatal: remote error: upload-pack: not our ref"
                                                    if answer == "refused" else TLS)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert len(world.prompts) == 1 and not reasons(world, "failure")
    if answer == "refused":
        assert "needs-owner" in ap.tags(world.prs[0]) and len(tries) == 1 and not reasons(world, "network")
        return
    assert world.prs[0]["state"] == "MERGED" and "needs-owner" not in ap.tags(world.prs[0])
    assert tries == ([0, 5] if answer == "back" else [0, 5, 20, 50, 110, tries[-1]])


@pytest.mark.parametrize("answer", ["back", "still lost", "refused"])
def test_the_comparison_of_a_finished_worktree_waits_for_the_network(world, monkeypatch, capsys, answer):
    """Review of PR #154: after the merge, the cleanup asks GitHub whether the head contains the worktree's commit. One
    TLS timeout left the worktree behind."""
    pull = world.prs[0]
    pull["headRefName"] = "1-task-1"
    path = (world.repo.parent / "project-wt" / "1-task-1").resolve()
    path.mkdir(parents=True)
    compared, removed = [], []

    def run(cmd, **kw):
        cmd = list(map(str, cmd))
        done = "" if kw.get("text") else b""
        if cmd[:3] == ["git", "worktree", "list"] and "-z" in cmd:
            listed = f"worktree {path}\0HEAD {SECOND_COMMIT}\0branch refs/heads/1-task-1\0\0"
            return subprocess.CompletedProcess(cmd, 0, listed, "")
        if cmd[:4] == ["git", "merge-base", "--is-ancestor", SECOND_COMMIT]:
            return subprocess.CompletedProcess(cmd, 128, done, done)  # the owner's checkout lacks the merged head
        if cmd[:2] == ["gh", "api"] and f"/compare/{SECOND_COMMIT}...{HEAD}" in cmd[2]:
            compared.append(world.clock)
            if answer != "back" or len(compared) == 1:
                raise subprocess.CalledProcessError(1, cmd, "", REFUSED if answer == "refused" else TLS)
            return subprocess.CompletedProcess(cmd, 0, "ahead\n", "")
        if cmd[:2] == ["git", "--no-optional-locks"] or cmd[:2] == ["git", "update-ref"]:
            return subprocess.CompletedProcess(cmd, 0, done, done)
        if cmd[:3] == ["git", "worktree", "remove"]:
            removed.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 0, done, done)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert pull["state"] == "MERGED" and sum(c[:3] == ["gh", "pr", "merge"] for c in world.calls) == 1
    assert compared == {"back": [0, 5], "still lost": [0, 5, 20, 50, 110], "refused": [0]}[answer]
    assert removed == ([str(path)] if answer == "back" else [])
    assert ("local cleanup failed" in capsys.readouterr().err) == (answer != "back")
    assert not reasons(world, "failure") and len(reasons(world, "merge")) == 1


def test_an_item_leaves_the_modules_that_it_shares_as_they_were(world):
    """The item has merge_pr and the cleanup wait for the network. The daily cleanup and merge_pr.py itself do not."""
    before = merge_pr.merge_pr
    assert world.execute() == 0
    assert merge_pr.merge_pr is before
    assert all(module.subprocess is subprocess for module in (merge_pr, autopilot_merge, new_hub))
