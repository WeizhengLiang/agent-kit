"""Exercise issue launches and fix rounds: scope, evidence, the two-round budget and engine run slots."""
import dataclasses
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import autopilot as ap
import run_workers
import setup_claude_home
from test_autopilot import (BASE, COMMIT, HEAD, MAIN, SECOND_COMMIT, UPDATED_AGAIN, World, check, claude_world,
                            labels, ready_claude_home, ready_worker_home, runner_hubs, world)
from test_autopilot import issue as make_issue
from test_run_workers import PILOT_RUN, SEPARATED_RUN, hold_every_slot, long_run, peak_bytes, stream
from test_setup_claude_home import (WORKERS, held_slots, local_claude_runs, undenied_store_outside_the_root,
                                    watch_temp_folders)
from test_setup_codex_home import NEXT_MODEL, TEST_MODELS, write_models_cache


@pytest.fixture(autouse=True)
def fixed_git_settings(monkeypatch, tmp_path_factory):
    """Fixed git settings for every test home, including ready_worker_home's, which autouse fixtures precede."""
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))


@pytest.fixture(autouse=True)
def removable_labels(monkeypatch):
    """The world only adds labels. A fix round that stops as stale takes its label off the PR again."""
    world_run = World.run

    def run(self, cmd, **kw):
        if cmd[:3] != ["gh", "pr", "edit"] or "--remove-label" not in cmd:
            return world_run(self, cmd, **kw)
        self.calls.append(list(cmd))
        name = cmd[cmd.index("--remove-label") + 1]
        pull = next(p for p in self.prs if str(p["number"]) == cmd[3])
        pull["labels"] = [label for label in pull["labels"] if label["name"] != name]
        return subprocess.CompletedProcess(cmd, 0, "" if kw.get("text") else b"", "")
    monkeypatch.setattr(World, "run", run)


@pytest.mark.parametrize("kind", ["changes", "ci", "conflict"])
def test_fix_round_gets_item_evidence_and_pushes_only_scoped_changes(world, kind):
    if kind == "changes":
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
        evidence = "handle the empty list"
    elif kind == "ci":
        world.checks = [check(conclusion="failure")]
        evidence = "assertion failed in parser"
    else:
        world.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
        evidence = "conflict"
    # Stop the test queue after the first completed round.
    original = world.run
    def run(cmd, **kw):
        result = original(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    with pytest.MonkeyPatch.context() as m:
        m.setattr(subprocess, "run", run)
        world.execute()
    assert world.has("git", "push") and not world.has("gh", "pr", "merge")
    assert "autopilot-fix-1" in [x["name"] for x in world.prs[0]["labels"]]
    assert "Must work 1" in world.prompts[-1] and evidence in world.prompts[-1]
    assert any("refs/heads/topic-20" in c[-1] for c in world.calls if c[:2] == ["git", "push"])
    assert not any("--admin" in c for c in world.calls)
    if kind == "conflict":
        assert world.has("gh", "pr", "update-branch") and world.has("git", "merge")


@pytest.mark.parametrize("fault", ["staged", "committed", "owner"])
def test_fix_cannot_publish_after_scope_or_owner_change(world, fault):
    world.checks = [check(conclusion="failure")]
    if fault == "owner":
        world.after_fix = lambda: world.prs[0]["labels"].extend(labels("needs-owner"))
    else:
        setattr(world, fault, b"private.txt\0")
    world.execute()
    assert not world.has("git", "push") and not world.has("gh", "pr", "merge")


def test_ready_launch_goes_through_existing_launcher(world):
    world.prs = []
    assert world.execute() == 0
    assert world.has("git", "worktree", "add") and world.has("gh", "pr", "create")
    assert "Issue #1: Task 1" in world.prompts[0]
    assert world.has("git", "push", "-q", "-u", "origin", "1-task-1")


def test_conflict_outside_allowed_paths_never_reaches_worker(world):
    world.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    world.conflicts = b"other/file\0"
    assert world.execute() == 1
    assert not world.prompts and not world.has("git", "push")


def stop_after_push(world, monkeypatch, run=None):
    """Run commands with run, or the world's, and stop the queue once a fix round pushed."""
    run = run or world.run
    def stop(cmd, **kw):
        result = run(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    monkeypatch.setattr(subprocess, "run", stop)


def test_conflict_fix_starts_resolves_and_pushes_while_github_shows_an_old_base(world, monkeypatch):
    """Autopilot run of 2026-12-17: main moved, and hours later GitHub still showed the older base of the conflicting
    PRs #103 and #107. gh pr update-branch refused them, and their checkouts stopped with "branch moved before
    checkout", so no fix round started."""
    pull = world.prs[0]
    pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    world.mains.append(MAIN)  # GitHub still shows BASE as the PR's base
    stop_after_push(world, monkeypatch)
    world.execute("--hours", "0.01")  # the code before the fix skipped each poll's update until this deadline
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert [r[0] for r in rows] == ["update", "label", "push"], rows
    assert world.has("gh", "pr", "update-branch") and world.has("git", "merge", "--no-ff", "--no-commit", MAIN)
    assert len(world.prompts) == 1 and "Resolve the merge conflicts" in world.prompts[0]
    assert rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT}, Worker model:")
    assert pull["headRefOid"] == COMMIT and pull["baseRefOid"] == BASE


@pytest.mark.parametrize("during", ["main moves", "GitHub shows main's tip", "worker merges another commit"])
def test_conflict_fix_publishes_only_a_merge_of_mains_tip(world, monkeypatch, during):
    """GitHub still shows an older base of the conflicting PR. While the worker resolves the conflicts with main's tip,
    another PR merges, GitHub shows that tip as the PR's base at last, or the worker merges another commit. A move of
    main stops the round, which gives its label back, and the next round merges main's new tip. GitHub's late base
    costs no round."""
    pull = world.prs[0]
    pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    world.mains.append(MAIN)
    later = "9" * 40
    def resolve():
        if len(world.prompts) > 1:
            return
        if during == "main moves":
            world.mains.append(later)  # GitHub keeps showing BASE
        elif during == "GitHub shows main's tip":
            pull["baseRefOid"] = MAIN
    world.after_fix = resolve
    merged = []
    def run(cmd, **kw):
        if cmd[:2] == ["git", "merge"]:
            merged.append(cmd[-1])
        if cmd[:3] == ["git", "rev-parse", "MERGE_HEAD"]:  # the world reads main's tip, which can move after the merge
            world.calls.append(cmd)
            # The other commit is the base that GitHub shows.
            merge_head = BASE if during == "worker merges another commit" else merged[-1]
            return subprocess.CompletedProcess(cmd, 0, merge_head + "\n", "")
        return world.run(cmd, **kw)
    stop_after_push(world, monkeypatch, run)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    if during == "main moves":  # the resolution of the older main is never pushed
        assert [r[0] for r in rows] == ["update", "label", "unlabel", "skip", "update", "label", "push"], rows
        assert rows[2][1] == "pr#20 autopilot-fix-1" and rows[3][1] == f"main moved from {MAIN} to {later}"
        assert merged == [MAIN, later] and rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT},")
        assert ap.tags(pull) == {"autopilot-fix-1"}
    elif during == "GitHub shows main's tip":
        assert [r[0] for r in rows] == ["update", "label", "push"], rows
        assert merged == [MAIN] and rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT},")
    else:  # both rounds refuse it, and the PR waits for its owner
        assert [r[1] for r in rows if r[0] == "failure"] == ["merge parent changed"] * 2
        assert merged == [MAIN] * 2 and not world.has("git", "commit") and not world.has("git", "push")
        assert "needs-owner" in ap.tags(pull)


@pytest.mark.parametrize("when", ["while the worker runs", "before the push"])
@pytest.mark.parametrize("kind", ["changes", "ci"])
def test_fix_round_for_findings_or_failed_ci_pushes_its_work_while_main_moves(world, monkeypatch, kind, when):
    """Autopilot run 4, 2026-12-18: PR #120's fix round 2 worked for 16 minutes, and the coordinator merged PR #119
    just before the round pushed. The round discarded its work. Only a conflict fix merges main into the head. A round
    for review findings or failed CI pushes its fix onto the head it read, and the next poll updates the branch."""
    pull = world.prs[0]
    world.update_heads = [UPDATED_AGAIN]  # the update of the round's push
    if kind == "changes":
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
    else:
        world.checks = [check(conclusion="failure")]

    def move_main():
        if MAIN not in world.mains:
            world.mains.append(MAIN)  # GitHub keeps showing BASE as the PR's base
            pull["mergeStateStatus"] = "BEHIND"
            world.verdict = {"verdict": "approve", "findings": []}
    if when == "while the worker runs":
        world.after_fix = move_main

    def run(cmd, **kw):
        if when == "before the push" and cmd[:2] == ["git", "commit"]:
            move_main()
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert [r[1] for r in rows if r[0] == "push"][0].startswith(f"autopilot-fix-1 {COMMIT},"), rows
    assert not any(r[0] == "skip" for r in rows), rows
    assert [r[0] for r in rows].count("updated") == 1 and world.merged[UPDATED_AGAIN] == MAIN
    assert pull["state"] == "MERGED" and pull["headRefOid"] == UPDATED_AGAIN
    assert ap.tags(pull) == {"autopilot-fix-1"}


@pytest.mark.parametrize("round_", [1, 2])
@pytest.mark.parametrize("kind", ["changes", "ci"])
def test_main_moving_while_the_fix_label_checks_the_homes_stops_the_round(world, monkeypatch, kind, round_):
    """Review of PR #122: a round for review findings or failed CI read the PR and main's tip, and then its label
    checked the worker homes, which can take minutes. Another PR merged during those checks and made this PR conflict.
    The round took its label and pushed a fix that left the conflict, so after a last round the next poll asked for the
    owner. Until the round has its label, a move of main stops it, and the next round resolves the conflicts."""
    pull = world.prs[0]
    pull["labels"] = labels(*ap.FIX_LABELS[:round_ - 1])
    if kind == "changes":
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
    else:
        world.checks = [check(conclusion="failure")]
    preparing = []  # the fix round has its command, and the label's checks of the worker homes come next

    for name, engine in run_workers.ENGINES.items():
        def ready(*args, home_ready=engine.ready, **kw):
            if preparing and "deadline" in kw and MAIN not in world.mains:
                world.mains.append(MAIN)  # GitHub keeps showing BASE as the PR's base
                pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
            return home_ready(*args, **kw)
        monkeypatch.setitem(run_workers.ENGINES, name, dataclasses.replace(engine, ready=ready))

    def run(cmd, **kw):
        if cmd[:3] == ["uv", "cache", "dir"]:
            preparing.append(cmd)
        return world.run(cmd, **kw)
    stop_after_push(world, monkeypatch, run)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    stop = rows.index(["skip", f"main moved from {BASE} to {MAIN}"])
    assert rows[stop - 1][0] == "fix" and not any(r[0] == "label" for r in rows[:stop]), rows
    assert [r[0] for r in rows[stop:]] == ["skip", "update", "label", "push"], rows
    label = ap.FIX_LABELS[round_ - 1]
    assert rows[-1][1].startswith(f"{label} {COMMIT},") and ap.tags(pull) == set(ap.FIX_LABELS[:round_]), rows
    assert world.has("git", "merge", "--no-ff", "--no-commit", MAIN)
    fixes = [p for p in world.prompts if "Review the diff" not in p]
    assert len(fixes) == 1 and "Resolve the merge conflicts" in fixes[0]


@pytest.mark.parametrize("round_", [1, 2])
def test_fix_round_that_stops_as_stale_gives_its_label_back(world, round_):
    """Autopilot run 4, 2026-12-18: a fix round stopped as stale and kept its label, which the coordinator removed by
    hand. Here the author pushes while the worker fixes failed CI, so nothing of the round reaches the PR. The round
    costs the PR no fix round, even when it was the last one, and the PR needs no owner."""
    pull = world.prs[0]
    pull["labels"] = labels(*ap.FIX_LABELS[:round_ - 1])
    world.checks = [check(conclusion="failure")]

    def author_pushes():
        if pull["headRefOid"] == HEAD:
            world.advance_head(SECOND_COMMIT)  # its checks pass
    world.after_fix = author_pushes
    assert world.execute() == 0
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    label = ap.FIX_LABELS[round_ - 1]
    assert rows[:4] == [["fix", "failed checks on head"], ["label", f"pr#20 {label}"], ["unlabel", f"pr#20 {label}"],
                        ["skip", "PR headRefOid changed"]], rows
    assert not world.has("git", "push") and len(world.prompts) == 2 and SECOND_COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and ap.tags(pull) == set(ap.FIX_LABELS[:round_ - 1])


def origin_branch(world, cmd, answers=True):
    """Answer a read of the PR branch's tip from origin, which the world's PR head shows. Return None for another
    command."""
    if cmd[:2] != ["git", "ls-remote"] or cmd[-1] != f"refs/heads/{world.prs[0]['headRefName']}":
        return None
    world.calls.append(list(cmd))
    if not answers:
        raise subprocess.TimeoutExpired(cmd, 60)
    return subprocess.CompletedProcess(cmd, 0, f"{world.prs[0]['headRefOid']}\t{cmd[-1]}\n", "")


@pytest.mark.parametrize("meanwhile", ["the author pushes", "main moves"])
def test_last_fix_round_whose_push_fails_gives_its_label_back_only_if_the_pr_changed(world, monkeypatch, meanwhile):
    """Review of PR #122: the author pushed after the last fix round's final check of the PR, so Git refused the
    round's push. The escalation found the new head and stopped the job as stale, but kept autopilot-fix-2. The round
    gives its label back, and the next poll reviews the author's head. A move of main does not matter to a round for
    failed CI, so its failed push still asks for the owner."""
    pull = world.prs[0]
    pull["labels"] = labels(ap.FIX_LABELS[0])
    world.checks = [check(conclusion="failure")]

    def run(cmd, **kw):
        if cmd[:2] == ["git", "push"] and pull["headRefOid"] == HEAD:
            world.calls.append(list(cmd))
            if meanwhile == "the author pushes":
                world.advance_head(SECOND_COMMIT)  # its checks pass
            else:
                world.mains.append(MAIN)  # GitHub keeps showing BASE as the PR's base
                pull["mergeStateStatus"] = "BEHIND"
            raise subprocess.CalledProcessError(1, cmd, stderr="error: failed to push some refs")
        return origin_branch(world, cmd) or world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    world.execute()
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    label = ["label", f"pr#20 {ap.FIX_LABELS[-1]}"]
    if meanwhile == "the author pushes":
        assert rows[:4] == [["fix", "failed checks on head"], label, ["unlabel", label[1]],
                            ["skip", f"PR head moved from {HEAD} to {SECOND_COMMIT} before the round's push"]], rows
        assert len(world.prompts) == 2 and SECOND_COMMIT in world.prompts[1]
        assert pull["state"] == "MERGED" and ap.tags(pull) == {ap.FIX_LABELS[0]}
    else:
        assert [r[0] for r in rows[:5]] == ["fix", "label", "label", "label", "failure"], rows
        assert rows[1:4] == [label, ["label", "pr#20 needs-owner"], ["label", "issue#1 needs-owner"]], rows
        assert {r[0] for r in rows[5:]} <= {"skip"}, rows  # later polls leave the PR to its owner
        assert len(world.prompts) == 1 and pull["state"] == "OPEN"
        assert ap.tags(pull) == {*ap.FIX_LABELS, "needs-owner"} and "needs-owner" in ap.tags(world.issues[0])


@pytest.mark.parametrize("origin", ["answers", "does not answer"])
def test_last_fix_round_whose_push_ran_out_of_time_after_origin_took_it_keeps_its_label(world, monkeypatch, origin):
    """Review of PR #122: origin took the last fix round's commit, but Git ran out of time before it read origin's
    reply. The escalation took the published commit for another push, stopped the job as stale and gave the label back,
    so when the fix's check failed the next poll published a third fix. A round whose commit can be on the PR keeps its
    label. If origin does not answer either, the next poll finds the PR with or without the commit."""
    pull = world.prs[0]
    pull["labels"] = labels(ap.FIX_LABELS[0])
    world.checks = [check(conclusion="failure")]

    def run(cmd, **kw):
        if cmd[:2] == ["git", "push"] and pull["headRefOid"] == HEAD:
            world.run(cmd, **kw)
            world.checks = [check(head=COMMIT, conclusion="failure")]  # the fix does not pass its check
            raise subprocess.TimeoutExpired(cmd, 60)
        return origin_branch(world, cmd, answers=origin == "answers") or world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    world.execute()
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    label = ap.FIX_LABELS[-1]
    assert rows[:2] == [["fix", "failed checks on head"], ["label", f"pr#20 {label}"]], rows
    if origin == "answers":
        assert rows[2][0] == "push" and rows[2][1].startswith(f"{label} {COMMIT},"), rows
        assert "Git failed" in rows[2][1] and "timed out after 60 seconds" in rows[2][1], rows
    else:
        assert rows[2][0] == "failure", rows
    assert rows[3:6] == [["needs-owner", "two fix rounds used"], ["label", "pr#20 needs-owner"],
                         ["label", "issue#1 needs-owner"]], rows
    assert not any(r[0] == "unlabel" for r in rows), rows
    assert len([c for c in world.calls if c[:2] == ["git", "push"]]) == 1 and len(world.prompts) == 1
    assert pull["state"] == "OPEN" and pull["headRefOid"] == COMMIT
    assert ap.tags(pull) == {*ap.FIX_LABELS, "needs-owner"} and "needs-owner" in ap.tags(world.issues[0])


@pytest.mark.parametrize("last_verdict", ["approve", "changes"])
def test_review_after_two_successful_fixes(world, last_verdict):
    pull = world.prs[0]
    world.verdict = {"verdict": "changes", "findings": ["fix parser"]}
    def finish_fix():
        if "autopilot-fix-2" in ap.tags(pull):
            world.verdict = {"verdict": last_verdict, "findings": []}
    world.after_fix = finish_fix
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[2] in {"review", "push"}] == [
        "review", "push", "review", "push", "review"]
    assert len(world.prompts) == 5 and SECOND_COMMIT in world.prompts[-1]
    if last_verdict == "approve":
        assert pull["state"] == "MERGED" and ap.tags(pull) == set(ap.FIX_LABELS)
    else:
        assert pull["state"] == "OPEN" and "needs-owner" in ap.tags(pull)
        assert "needs-owner" in ap.tags(world.issues[0])


def test_second_failed_fix_escalates_instead_of_running_a_third_worker(world):
    world.checks = [check(conclusion="failure")]
    world.staged = b"outside\0"
    assert world.execute() == 0
    assert len(world.prompts) == 2 and not world.has("git", "push")
    assert all("needs-owner" in ap.tags(item) for item in (world.prs[0], world.issues[0]))


def test_owner_can_pause_an_issue_worker_before_publication(world):
    world.prs = []
    world.after_fix = lambda: world.issues[0]["labels"].extend(labels("needs-owner"))
    assert world.execute() == 0
    assert world.has("codex", "exec")
    assert not any(world.has("git", action) for action in ["commit", "push"])
    assert not world.has("gh", "pr", "create")


@pytest.mark.parametrize(("engine", "model"), [("codex", "test-next"), ("claude", "opus")])
def test_fix_round_names_its_model_in_the_log_the_push_row_and_the_commit(request, capsys, engine, model):
    w = request.getfixturevalue("world" if engine == "codex" else "claude_world")
    if engine == "codex":  # a model ships after the first build, and the fix round resolves it again
        write_models_cache(request.getfixturevalue("ready_worker_home"), [*TEST_MODELS, NEXT_MODEL])
    w.checks = [check(conclusion="failure")]
    printed = []
    w.after_fix = lambda: printed.append(capsys.readouterr().out)  # the item log while the engine runs
    assert w.execute() == 0
    printed.append(capsys.readouterr().out)
    fix = next(c for c in w.calls if (c[:2] == ["codex", "exec"] and "review" not in c) or (
        c[:2] == ["claude", "-p"] and "--json-schema" not in c))
    assert run_workers.passed_model(fix) == model
    # As for the first build, the log names the model before the engine starts, so a failed round names it too.
    assert f"Worker model: {model}\n" in printed[0]
    assert [line for line in "".join(printed).splitlines() if "Worker model:" in line] == [f"Worker model: {model}"]
    assert [r[3] for r in w.rows() if r[2] == "push"] == [f"autopilot-fix-1 {COMMIT}, Worker model: {model}"]
    commit = next(c for c in w.calls if c[:2] == ["git", "commit"])
    assert commit[commit.index("-m") + 1] == f"Address autopilot-fix-1 for PR #20\n\nWorker model: {model}"
    assert w.has("git", "push") and w.has("gh", "pr", "merge")


def test_claude_engine_launches_from_the_stack_and_holds_a_slot(claude_world):
    claude_world.prs = []
    assert claude_world.execute() == 0
    workers = [c for c in claude_world.calls if c[:2] == ["claude", "-p"] and "--json-schema" not in c]
    assert len(workers) == 1 and claude_world.has("gh", "pr", "create") and claude_world.has("gh", "pr", "merge")
    assert "Issue #1: Task 1" in claude_world.prompts[0] and claude_world.slots == [1]
    assert not any(c[:2] == ["codex", "exec"] and "review" not in c for c in claude_world.calls)


def test_claude_fix_round_uses_the_same_engine(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    assert claude_world.execute() == 0
    assert claude_world.has("claude", "-p") and not any(c[:2] == ["codex", "exec"] and "review" not in c for c in claude_world.calls)
    assert "Fix PR #20" in claude_world.prompts[0] and claude_world.slots == [1]
    assert "one Codex usage-limit reset per task" in claude_world.prompts[0]
    assert claude_world.has("git", "push") and claude_world.has("gh", "pr", "merge")


POTETO_MODE = {"claude": "/pstack:poteto-mode\n\n", "codex": "$pstack:poteto-mode\n\n"}


def world_with_issue_labels(request, engine, *names):
    """The world that builds with this engine, whose issue has these labels besides autopilot. Return the brief that
    its worker gets without the pstack label too."""
    w = request.getfixturevalue("world" if engine == "codex" else "claude_world")
    w.issues = [make_issue(1, tags=("autopilot", *names))]
    return w, run_workers.HEADER.format(n=1, title="Task 1", body=w.issues[0]["body"])


@pytest.mark.parametrize("pstack", [True, False], ids=["pstack", "no-label"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_pstack_label_starts_the_worker_in_poteto_mode_and_its_pr_says_so(request, monkeypatch, engine, pstack):
    w, brief = world_with_issue_labels(request, engine, *["pstack"] * pstack)
    w.prs = []
    bodies = []

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "create"]:
            bodies.append(cmd[cmd.index("--body") + 1] if "--body" in cmd else kw["input"])
        return w.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert w.execute() == 0
    assert w.prompts[0] == (POTETO_MODE[engine] if pstack else "") + brief
    label = run_workers.ENGINES[engine].label
    assert [line for body in bodies for line in body.splitlines() if line.startswith("Worker: ")] == [
        f"Worker: {label}, pstack poteto-mode." if pstack else f"Worker: {label}."]


@pytest.mark.parametrize("pstack", [True, False], ids=["pstack", "no-label"])
@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_pstack_label_starts_each_fix_round_in_poteto_mode(request, engine, pstack):
    w, brief = world_with_issue_labels(request, engine, *["pstack"] * pstack)
    w.verdict = {"verdict": "changes", "findings": ["fix parser"]}  # until both fix rounds are used
    assert w.execute() == 0
    start = (POTETO_MODE[engine] if pstack else "") + brief
    assert [p for p in w.prompts if "\nFix PR #20 at " in p] == [
        f'{start}\nFix PR #20 at {head}.\nReview requested changes:\n["fix parser"]\n' for head in (HEAD, COMMIT)]


def test_failed_claude_launch_is_a_failure(claude_world):
    claude_world.prs = []
    claude_world.worker_exit = 1
    claude_world.execute()
    assert not claude_world.has("gh", "pr", "create")
    rows = claude_world.rows()
    assert any(r[2] == "failure" and "claude exited 1" in r[3] for r in rows)
    assert not any(r[2] == "opened" for r in rows)


def test_failed_claude_fix_publishes_nothing(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    claude_world.worker_reply = {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""}
    claude_world.execute()
    assert claude_world.has("claude", "-p") and claude_world.staged == b"src/change\0"
    assert not claude_world.has("git", "commit") and not claude_world.has("git", "push")
    assert any(r[2] == "failure" and "no successful result" in r[3] for r in claude_world.rows())


def test_claude_fix_that_exits_nonzero_publishes_nothing(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    claude_world.worker_exit = 1  # with a successful result in its output
    claude_world.execute()
    assert claude_world.has("claude", "-p")
    assert not claude_world.has("git", "commit") and not claude_world.has("git", "push")
    assert any(r[2] == "failure" and "non-zero exit status 1" in r[3] for r in claude_world.rows())


REAL_RUN = subprocess.run  # before a world replaces it


def claude_worker(world, monkeypatch, start):
    """Run the world's Claude workers with start(cmd, **kw), after the world's own checks of the run."""
    def run(cmd, **kw):
        if cmd[:2] != ["claude", "-p"] or "--json-schema" in cmd:
            return world.run(cmd, **kw)
        done = world.run(cmd, **(kw | {"stdout": None}))
        return start(cmd, **kw) or done
    monkeypatch.setattr(subprocess, "run", run)


def claude_prints(world, monkeypatch, events):
    """Make the world's Claude workers print these stream-json events to the file that takes their output."""
    claude_worker(world, monkeypatch, lambda cmd, stdout, **kw: stdout.write(stream(events)) and None)


@pytest.mark.parametrize("events", [PILOT_RUN, SEPARATED_RUN], ids=["three-results", "unicode-separators"])
def test_claude_fix_round_publishes(claude_world, monkeypatch, events):
    claude_world.checks = [check(conclusion="failure")]
    claude_prints(claude_world, monkeypatch, events)
    assert claude_world.execute() == 0
    assert claude_world.has("git", "push") and claude_world.has("gh", "pr", "merge")


@pytest.mark.parametrize("failed", [0, 1, 2])
def test_claude_fix_round_with_any_failed_result_publishes_nothing(claude_world, monkeypatch, failed):
    claude_world.checks = [check(conclusion="failure")]
    results = [i for i, event in enumerate(PILOT_RUN) if event["type"] == "result"]
    events = list(PILOT_RUN)
    events[results[failed]] = events[results[failed]] | {"is_error": True, "subtype": "error_during_execution"}
    claude_prints(claude_world, monkeypatch, events)
    claude_world.execute()
    assert claude_world.has("claude", "-p") and claude_world.staged == b"src/change\0"
    assert not claude_world.has("git", "commit") and not claude_world.has("git", "push")
    assert any(r[2] == "failure" and "no successful result" in r[3] for r in claude_world.rows())


def test_claude_fix_round_parses_a_long_stream_one_line_at_a_time(claude_world, monkeypatch, tmp_path):
    """The verbose stream holds every tool output, so a fix round must not hold the whole of it in memory."""
    printed = tmp_path / "printed.jsonl"
    printed.write_text(stream(long_run(lines=128, size=64 * 1024)), encoding="utf-8")  # 8 MiB, 32 MiB as str
    copy = "import shutil, sys; shutil.copyfileobj(open(sys.argv[1], 'rb'), sys.stdout.buffer)"
    # A real process prints it, so the fix round gets it only through what it gives the process for stdout.
    claude_worker(claude_world, monkeypatch, lambda cmd, **kw: REAL_RUN(
        [sys.executable, "-I", "-c", copy, str(printed)], **kw))
    claude_world.checks = [check(conclusion="failure")]
    # One line is 64K characters: 256 KiB as a Python string, and again once decoded.
    assert peak_bytes(claude_world.execute) < 4 * 2 ** 20
    assert claude_world.has("git", "push") and claude_world.has("gh", "pr", "merge")


def test_fix_round_is_reserved_only_while_it_holds_a_slot(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    assert claude_world.execute() == 0
    assert claude_world.label_slots == [1] and claude_world.slots == [1]


def test_fix_round_that_never_gets_a_slot_keeps_its_attempt(claude_world, monkeypatch):
    claude_world.checks = [check(conclusion="failure")]
    held = hold_every_slot(claude_world.claude_home)

    def run_ends(seconds):
        raise TimeoutError("the run ended while this fix waited")
    monkeypatch.setattr(setup_claude_home, "sleep", run_ends)
    try:
        claude_world.execute()
    finally:
        for fd in held:
            os.close(fd)
    assert not claude_world.has("gh", "pr", "edit") and not claude_world.has("claude", "-p")
    assert not ap.tags(claude_world.prs[0])


@pytest.mark.parametrize("change", ["paused", "edited"])
def test_queued_launch_rechecks_the_issue_before_it_creates_a_worktree(claude_world, monkeypatch, change):
    claude_world.prs = []
    held = hold_every_slot(claude_world.claude_home)
    issue = claude_world.issues[0]

    def owner_acts_while_the_launch_waits(seconds):
        if change == "paused":
            issue["labels"].extend(labels("needs-owner"))
        else:
            issue["body"] = issue["body"].replace("src/**", "docs/**")
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", owner_acts_while_the_launch_waits)
    claude_world.execute()
    reason = {"paused": "paused or edited", "edited": "body changed while this launch waited for a run slot"}[change]
    assert any(r[2] == "skip" and reason in r[3] for r in claude_world.rows())
    if change == "paused":
        assert not claude_world.has("git", "worktree", "add") and not claude_world.prompts
    else:  # a later tick launches from the edited issue
        assert claude_world.prompts and all("docs/**" in p and "src/**" not in p for p in claude_world.prompts)


def test_queued_launch_rechecks_its_blockers_before_it_creates_a_worktree(claude_world, monkeypatch):
    """The queue scheduled the launch while its blocker was closed. The blocker reopens while the launch waits."""
    claude_world.prs = []
    blocker = make_issue(90, tags=()) | {"state": "CLOSED"}
    claude_world.issues = [make_issue(1, blocked="#90"), blocker]
    held = hold_every_slot(claude_world.claude_home)

    def blocker_reopens_while_the_launch_waits(seconds):
        blocker["state"] = "OPEN"
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", blocker_reopens_while_the_launch_waits)
    claude_world.execute()
    rows = claude_world.rows()
    assert [r[2] for r in rows if r[1] == "issue#1"][0] == "launch"
    assert any(r[2] == "skip" and r[3] == "blocked by 90" for r in rows)
    assert not claude_world.has("git", "worktree", "add") and not claude_world.prompts


@pytest.mark.parametrize("action", ["launch", "fix"])
def test_claude_worker_runs_in_a_temp_folder_of_its_own(claude_world, monkeypatch, action):
    if action == "launch":
        claude_world.prs = []
    else:
        claude_world.checks = [check(conclusion="failure")]
    folders = []

    def run(cmd, **kw):
        if cmd[:2] == ["claude", "-p"] and "--json-schema" not in cmd:
            env = kw["env"]
            folder = Path(env["CLAUDE_CODE_TMPDIR"])
            assert env["TMPDIR"] == str(folder) and folder.parent == Path(run_workers.RUN_TMP_ROOT).resolve()
            assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
            folders.append(folder)
        return claude_world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert claude_world.execute() == 0
    assert len(folders) == 1 and not folders[0].exists()


@pytest.mark.parametrize("where", ["run folder", "checkout"])
@pytest.mark.parametrize("action", ["launch", "fix"])
def test_claude_worker_never_runs_where_git_names_a_store_that_the_home_does_not_deny(claude_world, monkeypatch,
                                                                                     tmp_path, action, where):
    """The coordinator fetches in the checkout, and in a fix round also in the run's folder, from which it pushes."""
    if action == "launch":
        claude_world.prs = []
    else:
        claude_world.checks = [check(conclusion="failure")]
    store = tmp_path / "product credentials"
    repo = claude_world.repo.resolve()
    folders = undenied_store_outside_the_root(claude_world.claude_home, monkeypatch, store,
                                              where={repo} if where == "checkout" else None)

    def run(cmd, **kw):
        if cmd[:3] == ["git", "worktree", "remove"]:  # which the world does not emulate
            claude_world.calls.append(cmd)
            shutil.rmtree(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return claude_world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert claude_world.execute() == 1
    wt = folders[0]
    named = repo if where == "checkout" else wt
    assert folders == ([wt, repo] if where == "checkout" else [wt])
    stops = [r[3] for r in claude_world.rows() if r[2] == "stop"]
    assert stops and all(f"git in {named} names credential stores that the worker Claude home does not deny: "
                         f"['{store}']" in stop for stop in stops)
    assert not claude_world.prompts and claude_world.slots == []
    if action == "launch":
        assert wt.name == "1-task-1" and not wt.exists()
        assert claude_world.has("git", "worktree", "remove", "--force", str(wt))
        assert claude_world.has("git", "branch", "-D", "1-task-1")
    else:
        assert wt.name == "worktree" and wt.parent.name.startswith("item-")
        assert not any(label.startswith("autopilot-fix") for label in ap.tags(claude_world.prs[0]))
    assert held_slots(claude_world.claude_home) == 0


def test_fix_releases_its_slot_when_the_engine_exits(claude_world, monkeypatch):
    claude_world.checks = [check(conclusion="failure")]
    publishing = []

    def run(cmd, **kw):
        if cmd[:2] in (["git", "add"], ["git", "commit"], ["git", "push"]):
            publishing.append(held_slots(claude_world.claude_home))
        return claude_world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert claude_world.execute() == 0
    assert claude_world.slots == [1] and claude_world.has("git", "push") and publishing == [0, 0, 0]


@pytest.mark.parametrize("action", ["launch", "fix"])
def test_claude_run_frees_its_slot_before_it_removes_its_temp_folder(claude_world, monkeypatch, action):
    """Other hubs share the run slots, so they need not wait while a large temp folder goes."""
    if action == "launch":
        claude_world.prs = []
    else:
        claude_world.checks = [check(conclusion="failure")]
    seen = watch_temp_folders(claude_world.claude_home, monkeypatch)
    assert claude_world.execute() == 0 and claude_world.slots == [1]
    assert seen == [0]


# An autopilot job process inside a Claude run, until autopilot stops it. Its temp folder holds a read-only folder,
# as Go's module cache does.
JOB_IN_A_CLAUDE_RUN = '''import os, sys, time
sys.path.insert(0, sys.argv[1])
import run_workers
run_workers.RUN_TMP_ROOT = sys.argv[2]
with run_workers.claude_tmp() as env:
    modules = os.path.join(env["TMPDIR"], f"claude-{os.getuid()}", "modules")
    os.makedirs(modules)
    with open(os.path.join(modules, "synthetic.txt"), "w") as file:
        file.write("synthetic")
    os.chmod(modules, 0o500)
    print(env["TMPDIR"], flush=True)
    time.sleep(60)
'''


def test_deadline_removes_the_temp_folder_of_a_claude_run_that_it_stops(world):
    """At its --hours deadline autopilot kills each active job's process group with SIGKILL, so the job's own
    cleanup never runs."""
    folders, children = [], []

    def start(job, scratch):
        child = subprocess.Popen([sys.executable, "-c", JOB_IN_A_CLAUDE_RUN, str(WORKERS), run_workers.RUN_TMP_ROOT],
                                 stdout=subprocess.PIPE, text=True, start_new_session=True)
        children.append(child)
        folders.append(Path(child.stdout.readline().strip()))
        return child
    try:
        assert ap.main(["--repo", str(world.repo), "--hours", "0.001", "--interval", "1"], start_job=start) == 0
        [folder] = folders
        assert children[0].returncode == -signal.SIGKILL and folder.parent == Path(run_workers.RUN_TMP_ROOT).resolve()
        give_up = time.monotonic() + 10
        while folder.exists() and time.monotonic() < give_up:
            time.sleep(0.05)
        assert not folder.exists()
    finally:
        for child in children:
            child.kill()
            child.wait()
            child.stdout.close()
