"""Exercise one queue item: revalidation, escalation labels, the fork guard, branch updates and a lost home."""
import dataclasses
import json
import math
import os
import re
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_job
from autopilot_github import Stale
import merge_pr
import review_grade
import run_workers as launcher
import setup_claude_home
from test_autopilot import (BASE, COMMIT, HEAD, MAIN, REPO, REQUIRED, SECOND_COMMIT, URL, check, claude_world,
                            inline_job, labels, ready_claude_home, ready_worker_home, runner_hubs, skip_after_review,
                            world)
from test_review_eval import product
from test_setup_claude_home import REAL_GIT_CONFIG, REAL_RUN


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
            world.move_main()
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
    home, include = tmp_path / "home", tmp_path / "main.gitconfig"
    home.mkdir()
    REAL_RUN(["git", "config", "--file", str(include), "credential.helper", "store --file /product-credentials"],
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
    assert setup_claude_home.check_git_settings() is None  # outside a repository git does not name the store
    assert setup_claude_home.require_denied_stores(claude_world.repo) is None
    assert claude_world.execute(*options) == 1
    stops = [r[3] for r in claude_world.rows() if r[2] == "stop"]
    assert stops and all(re.search(r"cannot check git's credential stores in \S.*/item-[^/]+/worktree: "
                                   r"credential\.helper \(file:", stop) for stop in stops)
    assert not any("product-credentials" in stop for stop in stops)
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
    clone = ["git", "clone", "--quiet", "--no-checkout", "--no-tags", "--reference-if-able", repo, "--single-branch",
             "--branch", "main", "--", origin or "https://github.com/octo/project.git", str(wt)]
    assert calls == [*([(["git", "remote", "get-url", "origin"], repo)] if origin is None else []), (clone, repo)]
    assert ready == [wt]


@pytest.mark.parametrize("tagged", ["older main", "PR head"])
def test_a_tag_named_main_in_the_origin_does_not_change_main_in_the_clone(monkeypatch, tmp_path, tagged):
    """Review of PR #182: Git prefers a tag over a branch of the same name. The clone would take a tag on main's
    history, and the fetch of the PR head one on the PR's commit."""
    origin, wt = tmp_path / "origin", tmp_path / "worktree"

    def git(*args):
        return REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=origin, check=True,
                        capture_output=True, text=True).stdout.strip()

    def commit(message):
        git("commit", "-q", "--allow-empty", "-m", message)
        return git("rev-parse", "HEAD")
    origin.mkdir()
    git("init", "-q", "-b", "main")
    older, main = commit("older"), commit("main")
    git("checkout", "-q", "-b", "topic")
    head = commit("PR")
    git("update-ref", "refs/pull/20/head", head)
    git("checkout", "-q", "main")
    git("tag", "main", older if tagged == "older main" else head)
    git("remote", "add", "origin", str(origin))  # the checkout, whose main and tag the clone must not take either
    monkeypatch.setitem(launcher.ENGINES, "codex", dataclasses.replace(launcher.ENGINES["codex"],
                                                                       folder_ready=lambda *folders: None))
    job = autopilot_job.Job(str(origin), REPO, URL, "codex", "", {}, "review", engine="codex",
                            pr={"number": 20, "headRefName": "topic", "headRefOid": head})
    job.checkout(wt)
    assert job.main == main
    assert REAL_RUN(["git", "rev-parse", "main", "HEAD"], cwd=wt, check=True, capture_output=True,
                    text=True).stdout.split() == [main, head]


def test_a_missing_claude_home_stops_the_eval_at_its_first_clone_without_a_report(product, capsys, tmp_path):
    """Each later case would fail alike, so the eval must not store a report in which every case is an error."""
    product.claude_home.rename(tmp_path / "moved")
    code, out, err = product.evaluate(capsys, "--reviewer", "claude")
    assert code == 1 and not out and "workers/setup_claude_home.py" in err
    assert sum(cmd[0] == "git" and "clone" in cmd for cmd in product.calls) == 1
    assert not product.reviews and not list(product.logs.glob("review-eval-*"))


@pytest.mark.parametrize("action", ["update", "fix", "review", "merge", "needs-owner"])
def test_job_for_a_pr_from_a_fork_stops_before_its_step(world, tmp_path, action):
    """The queue starts no step for a PR from a fork (#173). Job.live() is the second guard."""
    pull = world.prs[0]
    pull["isCrossRepository"] = True
    job = autopilot_job.Job(str(world.repo), REPO, URL, "codex", "", world.issues[0], action, pull,
                            engine="codex")
    with pytest.raises(Stale, match="fork"):
        job.perform(tmp_path)
    assert all(c[0] == "gh" and c[2] == "view" for c in world.calls)


def test_kept_approval_waits_for_a_skipped_required_check(world, monkeypatch):
    """merge_pr refuses a required check that GitHub skipped, so only the owner's rerun lets the approval merge."""
    skip_after_review(world)
    def run(cmd, **kw):
        if world.clock >= 20:
            world.checks[0]["conclusion"] = "success"  # the owner reruns the required check
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert any(r[2] == "wait" and f"{REQUIRED} to succeed; it finished with skipped" in r[3] for r in world.rows())
    # The review's merge try and the try after the rerun. The polls in between only wait.
    assert sum(c[:2] == ["git", "clone"] for c in world.calls) == 2
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"


def test_kept_approval_of_a_behind_head_with_a_skipped_and_a_pending_required_check_updates_it(world, monkeypatch):
    """Two workflows report the required check. GitHub skipped one on the approved head, so the merge stopped. Then
    main moved while the other still ran. The update runs the checks again, and the merge starts once they passed."""
    pull = world.prs[0]
    skip_after_review(world)
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.move_main()
        world.checks.append(check(name=REQUIRED, status="in_progress", conclusion=None))
        return code
    monkeypatch.setattr(ap, "worker", worker)
    assert world.execute() == 0
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert [r[0] for r in rows] == ["review", "wait", "skip", "update", "updated", "merge", "wait", "merge"], rows
    assert rows[5][1] == f"kept approval of {HEAD}; head checks passed"
    assert len(world.prompts) == 1 and pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


def test_kept_approval_reviews_an_uncovered_head_only_once_its_required_check_passes(world, monkeypatch):
    """GitHub skipped the approved head's required check, so the merge stopped. Then the author pushed beyond the
    review. The required check on the pushed head reported after an optional check had passed."""
    pull = world.prs[0]
    skip_after_review(world)
    lint, passed = check(head=SECOND_COMMIT, name="lint"), check(head=SECOND_COMMIT, name=REQUIRED)
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        monkeypatch.setattr(ap, "worker", first_worker)
        world.advance_head(SECOND_COMMIT)
        world.unreviewed = [b"src/extra"]
        world.checks = [lint]
        return code
    monkeypatch.setattr(ap, "worker", worker)
    reviews = []
    def run(cmd, **kw):
        if world.clock >= 30:
            world.checks = [lint, passed]
        if cmd[0] == "codex":
            reviews.append(world.clock)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = world.rows()
    assert len(reviews) == 2 and reviews[1] >= 30
    assert any(r[2] == "skip" and "src/extra" in r[3] for r in rows) and not any(r[2] == "failure" for r in rows)
    assert pull["state"] == "MERGED" and pull["headRefOid"] == SECOND_COMMIT


@pytest.mark.parametrize("head", [HEAD, SECOND_COMMIT], ids=["first", "second"])
def test_each_review_reads_the_checks_again_once_it_has_a_reviewer_slot(world, monkeypatch, head):
    """The required check had passed when the queue chose the review. The owner reran it while the review waited for a
    reviewer slot. The second review reads a push beyond the approved head."""
    pull = world.prs[0]
    def push():
        if pull["headRefOid"] != head:
            world.advance_head(head)
            world.unreviewed = [b"src/extra"]
    world.after_review = push
    reruns, reviews = [], []
    @contextmanager
    def slot():
        if pull["headRefOid"] == head and not reruns:
            reruns.append(world.clock)
            world.checks[0].update(status="in_progress", conclusion=None)
        yield ()
    monkeypatch.setitem(launcher.ENGINES, "codex", dataclasses.replace(launcher.ENGINES["codex"], slot=slot))
    def run(cmd, **kw):
        if reruns and world.clock >= reruns[0] + 30:
            world.checks[0].update(status="completed", conclusion="success")
        if cmd[0] == "codex":
            reviews.append((pull["headRefOid"], world.checks[0]["conclusion"]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert reruns and reviews == [(sha, "success") for sha in dict.fromkeys([HEAD, head])]
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    waiting = f"waiting for all head checks to end and {REQUIRED} to succeed"
    stop = rows.index(["skip", waiting])
    assert rows[stop - 1] == ["review", "head checks passed"] and rows[stop + 1][0] == "wait", rows
    assert rows[stop + 1][1].startswith(waiting) and not any(r[0] == "failure" for r in rows), rows
    assert pull["state"] == "MERGED" and pull["headRefOid"] == head


def test_process_that_ends_before_its_item_keeps_the_approval(world, monkeypatch):
    """Review of PR #103: the process of a merge try ended before it ran the item, as when its check of the checkout
    fails. The next poll tries again, without a second review."""
    skip_after_review(world)
    ended = []
    def start(job, scratch):
        if job.action == "merge" and not ended:
            ended.append(world.clock)
            return SimpleNamespace(poll=lambda: 1)  # the process exits before it runs the item
        return inline_job(job, scratch)
    def run(cmd, **kw):
        if world.clock >= 5:
            world.checks[0]["conclusion"] = "success"  # the owner reruns the required check
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    assert ended and len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"


def test_kept_approval_of_an_uncovered_head_waits_for_its_update_and_checks(world):
    """After the review, the author pushed beyond it and main moved. The pushed head's checks failed."""
    pull = world.prs[0]
    def push_and_move_main():
        if pull["headRefOid"] == HEAD:
            world.advance_head(SECOND_COMMIT)
            world.checks = [check(head=SECOND_COMMIT, conclusion="failure", name=REQUIRED)]
            world.unreviewed = [b"src/extra"]
            world.move_main()
    world.after_review = push_and_move_main
    assert world.execute() == 0
    assert any(r[2] == "skip" and "src/extra" in r[3] for r in world.rows())
    # The second review reads the update of the pushed head, once its checks pass.
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and pull["headRefOid"] == COMMIT


@pytest.mark.parametrize("when", ["as the job starts", "before the clone", "after the clone"])
@pytest.mark.parametrize(("action", "steps"), [
    ("review", ["review", "updated", "wait", "merge"]), ("fix", ["fix", "label", "push"]),
    ("update", ["update", "label", "push"]), ("merge", ["review", "wait", "skip", "merge", "updated", "wait", "merge"]),
])
def test_main_moving_before_or_during_a_job_does_not_stop_it(world, monkeypatch, action, steps, when):
    """#175: a job stopped if main moved after the queue chose it, and a fix round lost 16 minutes of work. A job takes
    main from its clone, and a conflict fix merges that main. The one skip row is of the review's merge step, whose
    required check a rerun skipped: the approval waits for the next rerun, and then the merge job starts."""
    pull = world.prs[0]
    if action == "fix":
        world.checks = [check(conclusion="failure")]
    elif action == "update":
        pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    elif action == "merge":
        skip_after_review(world)
    started = []
    def move(now):
        if now == when and started[-1:] == [action] and MAIN not in world.mains:
            world.move_main(state="DIRTY" if action == "update" else "BEHIND")
    first_worker = ap.worker
    def worker(job, scratch):
        started.append(job.action)
        move("as the job starts")
        return first_worker(job, scratch)
    monkeypatch.setattr(ap, "worker", worker)
    def run(cmd, **kw):
        if action == "merge" and world.clock >= 5 and pull["headRefOid"] == HEAD:
            world.checks[0]["conclusion"] = "success"  # the owner reruns the required check
        if cmd[:2] == ["git", "clone"]:
            move("before the clone")
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "clone"]:
            move("after the clone")
        elif cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"  # stop the queue once a round pushed
        return result
    monkeypatch.setattr(subprocess, "run", run)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20" and not r[3].startswith("waiting for all head checks")]
    assert MAIN in world.mains and [r[0] for r in rows] == steps, rows
    assert pull["headRefOid"] == COMMIT and pull["state"] == ("OPEN" if "push" in steps else "MERGED")
    if action == "update":
        assert world.merge_head == (BASE if when == "after the clone" else MAIN)


def test_push_to_the_pr_head_during_the_checkout_stops_the_job(world, monkeypatch):
    def run(cmd, **kw):
        if cmd[:2] == ["git", "clone"] and world.prs[0]["headRefOid"] == HEAD:
            world.advance_head(SECOND_COMMIT)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert [r[2:4] for r in world.rows() if r[1] == "pr#20"][:3] == [
        ["review", "head checks passed"], ["skip", "branch moved before checkout"], ["review", "head checks passed"]]
    assert len(world.prompts) == 1 and SECOND_COMMIT in world.prompts[0] and world.prs[0]["state"] == "MERGED"


@pytest.mark.parametrize("approval", ["review", "kept"])
def test_conflict_fix_that_deletes_mains_rules_table_leaves_the_merge_to_the_owner(world, monkeypatch, approval):
    """Main added a rules table, and the PR conflicts with main. The conflict fix merges main and deletes the table. Its
    review approves it, or a later poll merges it with the kept approval once the owner reruns a required check that
    GitHub skipped. Either merge leaves that deletion to the owner."""
    pull = world.prs[0]
    world.move_main(state="DIRTY")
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
        return result
    monkeypatch.setattr(subprocess, "run", run)
    if approval == "kept":
        world.after_review = lambda: world.checks[0].update(conclusion="skipped")
    first_worker = ap.worker
    def worker(job, scratch):
        code = first_worker(job, scratch)
        if job.action == "review" and approval == "kept":
            world.checks[0]["conclusion"] = "success"  # the owner reruns the required check
        return code
    monkeypatch.setattr(ap, "worker", worker)
    world.execute("--hours", "0.01")
    rows = [r for r in world.rows() if r[1] == "pr#20"]
    assert refused == [COMMIT] and "needs-owner" in ap.tags(pull)
    assert pull["state"] == "OPEN" and not world.has("gh", "pr", "merge")
    assert any(r[2] == "merge" and r[3].startswith(f"kept approval of {COMMIT}") for r in rows) == (approval == "kept")


def test_each_review_has_a_review_row_that_names_its_stored_verdict(world, monkeypatch):
    """A kept approval did not cover a push, whose required check had passed, so the next poll reviewed the push."""
    pull = world.prs[0]
    skip_after_review(world)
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
    steps = [(r[2], r[3]) for r in rows if r[2] in {"review", "merge"}]
    assert steps == [("review", "head checks passed"), ("merge", f"kept approval of {HEAD}; head checks passed"),
                     ("review", "head checks passed"), ("merge", f"approved {SECOND_COMMIT}, merged {SECOND_COMMIT}")]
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
