"""Exercise issue launches and fix rounds: scope, evidence, the two-round budget and engine run slots."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from contextvars import Context
from dataclasses import asdict
from itertools import product
from pathlib import Path
from time import monotonic

import pytest

import autopilot as ap
import review_eval
import run_workers
import setup_claude_home
from test_autopilot import (COMMIT, HEAD, MAIN, REPO, SECOND_COMMIT, UPDATED_AGAIN, URL, World, check, claude_world,
                            inline_job, labels, of_pr, publish, ready_claude_home, ready_worker_home, relaunch,
                            runner_hubs, stays, world)
from test_autopilot import issue as make_issue
from test_autopilot import pr as make_pr
from test_new_hub import write_inventory
from test_run_workers import PILOT_RUN, SEPARATED_RUN, hold_every_slot, stream
from test_setup_claude_home import (REAL_RUN, held_slots, local_claude_runs, undenied_store_outside_the_root,
                                    watch_temp_folders)
from test_setup_codex_home import NEXT_MODEL, TEST_MODELS, write_models_cache, write_test_stack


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


@pytest.mark.parametrize("during", ["main moves", "worker merges another commit"])
def test_conflict_fix_publishes_only_a_merge_of_its_clones_main(world, monkeypatch, during):
    """While the worker resolves the conflicts with the main that the clone holds, another PR merges, or the worker
    merges another commit. The round pushes its merge of the clone's main, and the next poll updates the branch. It
    refuses a result whose MERGE_HEAD is another commit."""
    pull = world.prs[0]
    world.move_main(state="DIRTY")
    later = "9" * 40
    def resolve():
        if during == "main moves":
            world.mains.append(later)
        else:
            world.merge_head = later
    world.after_fix = resolve
    stop_after_push(world, monkeypatch)
    world.execute("--hours", "0.01")
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    assert world.has("gh", "pr", "update-branch") and "Resolve the merge conflicts" in world.prompts[0]
    assert {c[-1] for c in world.calls if c[:2] == ["git", "merge"]} == {MAIN}
    if during == "main moves":
        assert [r[0] for r in rows] == ["update", "label", "push"], rows
        assert rows[-1][1].startswith(f"autopilot-fix-1 {COMMIT},") and ap.tags(pull) == {"autopilot-fix-1"}
    else:  # both rounds refuse it, and the PR waits for its owner
        assert [r[1] for r in rows if r[0] == "failure"] == ["merge parent changed"] * 2
        assert not world.has("git", "commit") and not world.has("git", "push")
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
            world.move_main()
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


@pytest.mark.parametrize("why", ["origin refuses it", "the author pushes first", "origin takes it, and Git fails"])
@pytest.mark.parametrize("kind", ["changes", "ci"])
def test_last_fix_round_whose_push_fails_keeps_its_label_and_hands_an_unchanged_head_to_the_owner(world, monkeypatch,
                                                                                                  kind, why):
    """Git can publish the last round's commit and still fail, as when it runs out of time before it reads origin's
    reply. So a failed push costs the round, whatever origin did. Review of PR #182: after a refused push for review
    findings, the next poll reviewed the unchanged head again, and an approval merged it without the fixes. So the round
    asks for the owner, as any failed last round does. A head that changed goes on: the next poll reviews it, or asks
    for the owner if its checks fail."""
    pull = world.prs[0]
    pull["labels"] = labels(ap.FIX_LABELS[0])
    if kind == "changes":
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
        world.after_fix = lambda: setattr(world, "verdict", {"verdict": "approve", "findings": []})
    else:
        world.checks = [check(conclusion="failure")]

    def run(cmd, **kw):
        if cmd[:2] != ["git", "push"]:
            return world.run(cmd, **kw)
        if why == "origin takes it, and Git fails":
            world.run(cmd, **kw)
            if kind == "ci":
                world.checks = [check(head=COMMIT, conclusion="failure")]  # the fix does not pass its check
            raise subprocess.TimeoutExpired(cmd, 60)
        world.calls.append(list(cmd))
        if why == "the author pushes first":
            world.advance_head(SECOND_COMMIT)  # its checks pass
        raise subprocess.CalledProcessError(1, cmd, stderr="error: failed to push some refs")
    monkeypatch.setattr(subprocess, "run", run)
    world.execute()
    rows = [r[2:4] for r in world.rows() if r[1] == "pr#20"]
    rows = rows[rows.index(["label", f"pr#20 {ap.FIX_LABELS[-1]}"]) + 1:]
    handoff = [["label", "pr#20 needs-owner"], ["label", "issue#1 needs-owner"]]
    if why == "origin refuses it":
        assert rows[:2] == handoff, rows
        rows = rows[2:]
    assert rows[0][0] == "failure" and "'git', 'push'" in rows[0][1] and not any(r[0] == "unlabel" for r in rows), rows
    assert sum(c[:2] == ["git", "push"] for c in world.calls) == 1
    runs = 1 + (kind == "changes")  # the fix round, after the review that asked for it
    if why == "origin refuses it" or (why == "origin takes it, and Git fails" and kind == "ci"):
        if why != "origin refuses it":
            assert rows[1:4] == [["needs-owner", "two fix rounds used"], *handoff], rows
        assert len(world.prompts) == runs and pull["state"] == "OPEN" and not world.has("gh", "pr", "merge")
        assert ap.tags(pull) == {*ap.FIX_LABELS, "needs-owner"} and "needs-owner" in ap.tags(world.issues[0])
    else:
        assert len(world.prompts) == runs + 1 and pull["headRefOid"] in world.prompts[-1]
        assert pull["headRefOid"] == (SECOND_COMMIT if why == "the author pushes first" else COMMIT)
        assert pull["state"] == "MERGED" and ap.tags(pull) == set(ap.FIX_LABELS)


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
            bodies.append(kw["input"])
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


def claude_prints(world, monkeypatch, events):
    """Make the world's Claude workers print these stream-json events to the file that takes their output, after the
    world's own checks of the run."""
    def run(cmd, **kw):
        if cmd[:2] != ["claude", "-p"] or "--json-schema" in cmd:
            return world.run(cmd, **kw)
        done = world.run(cmd, **(kw | {"stdout": None}))
        kw["stdout"].write(stream(events))
        return done
    monkeypatch.setattr(subprocess, "run", run)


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
    reason = {"paused": "paused or edited", "edited": "body changed after this launch read it"}[change]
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


IO_TIMEOUT = 'Post "https://api.github.com/graphql": dial tcp 140.82.121.6:443: i/o timeout'
NO_HOST = "fatal: unable to access 'https://github.com/octo/project.git/': Could not resolve host: github.com"


@pytest.fixture
def bad_network(world, monkeypatch):
    """The world's commands on a bad network. fail(prefix, errors, arrives) makes the next runs of a command fail with
    these errors, and arrives says whether GitHub still does what the failed run asked. waits are the launcher's, and
    ends are the latest times at which its pushes and new PRs can end. Each item starts without the coordinator's
    context, as in its own process: it knows only what the job's JSON holds."""
    faults, world.waits, world.ends, world.during_wait = [], [], [], lambda: None

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "list"] and "--head" in cmd:
            world.calls.append(list(cmd))
            found = [p for p in world.prs if p["state"] == "OPEN" and p["headRefName"] == cmd[cmd.index("--head") + 1]]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(found), "")
        if cmd[:2] == ["git", "push"] or cmd[:3] == ["gh", "pr", "create"]:
            world.ends.append(world.clock + kw["timeout"])
        prefix, errors, arrives = next((f for f in faults if cmd[:len(f[0])] == f[0] and f[1]), (None, [], True))
        if arrives:
            done = world.run(cmd, **kw)
            if cmd[:3] == ["gh", "pr", "create"]:
                world.prs[-1]["headRefName"] = cmd[cmd.index("--head") + 1]
        else:
            world.calls.append(list(cmd))
        if errors:
            raise subprocess.CalledProcessError(1, cmd, stderr=errors.pop(0))
        return done

    def sleep(seconds):
        world.waits.append(seconds)
        world.clock += seconds
        world.during_wait()

    def start(job, scratch):
        data = json.dumps(asdict(job))
        return Context().run(lambda: inline_job(ap.Job(**json.loads(data)), scratch))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(run_workers, "monotonic", lambda: world.clock)
    monkeypatch.setattr(run_workers, "sleep", sleep)
    world.fail = lambda prefix, errors, arrives=False: faults.append((prefix.split(), errors, arrives))
    world.execute = lambda *options: ap.main(["--repo", str(world.repo), "--interval", "1", *options], start_job=start)
    world.count = lambda prefix: sum(c[:len(prefix.split())] == prefix.split() for c in world.calls)
    return world


@pytest.mark.parametrize("arrives", [True, False], ids=["GitHub made the PR", "GitHub made no PR"])
def test_launch_whose_pr_answer_is_lost_records_one_pr(bad_network, arrives):
    w = bad_network
    w.prs = []
    w.fail("git push", [NO_HOST])
    w.fail("gh pr create", [IO_TIMEOUT], arrives)
    assert w.execute() == 0
    assert w.waits == [5, 5] and w.count("git push") == 2 and w.count("gh pr create") == 2 - arrives
    assert len(w.prs) == 1 and w.prs[0]["state"] == "MERGED"
    rows = [r[2:4] for r in w.rows() if r[1] == "issue#1"]
    assert [r for r in rows if r[0] in ("opened", "failure")] == [["opened", f"#1: {w.prs[0]['url']}"]], rows


@pytest.mark.parametrize(("lost", "seconds", "waits"), [(3, 28800, [5, 15, 30]), (0, 4, [])],
                         ids=["last try", "no time for a second try"])
def test_launch_finds_the_pr_of_a_lost_answer_when_no_new_try_follows(bad_network, lost, seconds, waits):
    w = bad_network
    w.prs = []
    w.fail("gh pr create", [IO_TIMEOUT] * lost)
    w.fail("gh pr create", [IO_TIMEOUT], arrives=True)
    assert w.execute("--hours", str(seconds / 3600)) == 0
    assert w.waits == waits and w.count("gh pr create") == lost + 1 and len(w.prs) == 1
    rows = [r[2:4] for r in w.rows() if r[1] == "issue#1"]
    assert [r for r in rows if r[0] in ("opened", "failure")] == [["opened", f"#1: {w.prs[0]['url']}"]], rows


@pytest.mark.parametrize("step", ["git push", "gh pr create"])
def test_owner_can_pause_a_launch_between_two_tries(bad_network, step):
    w = bad_network
    w.prs = []
    w.fail(step, [IO_TIMEOUT])
    w.during_wait = lambda: w.issues[0]["labels"].extend(labels("needs-owner"))
    w.execute()
    assert w.count(step) == 1 and not w.prs
    assert ["skip", "issue closed, paused or edited"] in [r[2:4] for r in w.rows()]


@pytest.mark.parametrize(("seconds", "waits"), [(4, []), (12, [5]), (30, [5, 15])])
@pytest.mark.parametrize("step", ["git push", "gh pr create", "fix"])
def test_no_new_try_passes_the_time_limit_of_the_run(bad_network, step, seconds, waits):
    w = bad_network
    if step == "fix":  # the last round, so no second round pushes in the time left
        w.prs[0]["labels"] = labels(ap.FIX_LABELS[0])
        w.checks = [check(conclusion="failure")]
    else:
        w.prs = []
    command = "git push" if step == "fix" else step
    w.fail(command, [IO_TIMEOUT] * 9)
    w.execute("--hours", str(seconds / 3600))
    assert w.waits == waits and w.count(command) == len(waits) + 1
    assert max(w.ends) <= seconds + 1e-6  # a try that hangs ends by then too
    assert any(r[2] == "failure" and "i/o timeout" in r[3] for r in w.rows())


@pytest.mark.parametrize("round_", [1, 2])
@pytest.mark.parametrize(("failed", "arrives", "waits", "count"), [
    (2, False, [5, 15], 3), (0, True, [5], 1), (3, True, [5, 15, 30], 4),
], ids=["origin got no push", "origin took the push", "origin took the last push"])
def test_push_of_a_fix_round_runs_again_after_a_network_failure(bad_network, failed, arrives, waits, count, round_):
    """After failed pushes that did not reach origin, one more reaches it. arrives says whether its answer is lost."""
    w = bad_network
    pull = w.prs[0]
    pull["labels"] = labels(*ap.FIX_LABELS[:round_ - 1])
    w.checks = [check(conclusion="failure")]
    w.fail("git push", [NO_HOST, "Connection reset by peer", NO_HOST][:failed])
    w.fail("git push", [NO_HOST] * arrives, arrives=True)
    assert w.execute() == 0
    pushes = [c for c in w.calls if c[:2] == ["git", "push"]]
    assert w.waits == waits and pushes == [["git", "push", "origin", f"{COMMIT}:refs/heads/topic-20"]] * count
    rows = [r[2:4] for r in w.rows() if r[1] == "pr#20"]
    assert [r[1].split(",")[0] for r in rows if r[0] == "push"] == [f"{ap.FIX_LABELS[round_ - 1]} {COMMIT}"]
    assert not any(r[0] == "failure" for r in rows) and pull["state"] == "MERGED"
    assert ap.tags(pull) == set(ap.FIX_LABELS[:round_])


def test_owner_can_pause_a_fix_round_between_two_pushes(bad_network):
    w = bad_network
    w.checks = [check(conclusion="failure")]
    w.fail("git push", [NO_HOST])
    w.during_wait = lambda: w.prs[0]["labels"].extend(labels("needs-owner"))
    w.execute()
    assert w.waits == [5] and w.count("git push") == 1 and w.prs[0]["headRefOid"] == HEAD
    assert ["skip", "PR has needs-owner"] in [r[2:4] for r in w.rows()]
    assert ap.tags(w.prs[0]) == {ap.FIX_LABELS[0], "needs-owner"}


class Killed(BaseException):
    """The end of the hours, which kills an item's process and its worker."""


def files(folder):
    """What the files in folder hold and whether they can run, without Git's own."""
    return {str(path.relative_to(folder)): (path.read_bytes(), os.access(path, os.X_OK))
            for path in folder.rglob("*") if path.is_file() and ".git" not in path.relative_to(folder).parts}


@pytest.fixture
def left(claude_world, monkeypatch):
    """The Claude world with real Git, a local origin and an offline GitHub. Each worker does the next of the works in
    its worktree and then ends with exit. pushes and creates hold the errors of the next pushes and new PRs. The run
    leaves a new PR alone, as it has needs-owner. during holds, for a Git command, what happens elsewhere while it runs,
    and after_poll does so between a poll and its item."""
    w, origin = claude_world, claude_world.repo.parent / "origin.git"
    w.prs, w.works, w.pushes, w.creates, w.bodies, w.exit, w.during = [], [], [], [], [], 0, {}
    w.folder, w.logs = (w.repo.parent / "project-wt" / name for name in ("1-task-1", "logs"))

    def git(*args, cwd=w.repo):
        return REAL_RUN(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(name, text):
        path = w.repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", f"Change {name}")
        git("push", "-q", "origin", "main")
        return git("rev-parse", "HEAD")

    git("init", "-q", "--bare", "-b", "main", str(origin))
    # The last three are settings of an owner that change what git diff prints. No patch may follow them.
    for key, value in {"user.name": "Kit Test", "user.email": "kit@example.invalid", "commit.gpgsign": "false",
                       f"url.{origin}.insteadOf": f"{URL}.git", "diff.noprefix": "true", "color.ui": "always",
                       "diff.external": "false"}.items():
        git("config", key, value)
    (w.repo / ".gitignore").write_text("*.cache\n")
    (w.repo / "src").mkdir()
    (w.repo / "src/gone.txt").write_text("gone\n")
    w.first = commit("src/old.txt", "old\n")
    hook = w.repo / ".git/hooks/pre-commit"  # which refuses the changes of half_done()
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntest ! -e src/data.bin\n")
    hook.chmod(0o755)

    def run(cmd, **kw):
        cmd = [*map(str, cmd)]
        if cmd[0] == "git" and "get-url" not in cmd:
            w.calls.append(cmd)
            if cmd[1] == "push" and w.pushes:
                raise subprocess.CalledProcessError(128, cmd, stderr=w.pushes.pop(0))
            done = REAL_RUN(cmd, **kw)
            w.during.pop(" ".join(cmd[1:3]), lambda: None)()
            return done
        if cmd[:3] != ["gh", "pr", "create"]:
            done = w.run(cmd, **kw)
            if cmd[:2] == ["claude", "-p"]:
                done.returncode = w.exit
            return done
        w.calls.append(cmd)
        w.bodies.append(kw["input"])
        if w.creates:
            raise subprocess.CalledProcessError(1, cmd, stderr=w.creates.pop(0))
        w.prs.append(make_pr(headRefName=cmd[cmd.index("--head") + 1], labels=labels("needs-owner")))
        return subprocess.CompletedProcess(cmd, 0, w.prs[-1]["url"], "")

    def start(job, scratch):  # the item's own process knows only what the job's JSON holds
        data = json.dumps(asdict(job))
        w.after_poll()
        return Context().run(lambda: inline_job(ap.Job(**json.loads(data)), scratch))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(run_workers, "monotonic", lambda: w.clock)
    monkeypatch.setattr(run_workers, "sleep", lambda seconds: (setattr(w, "clock", w.clock + seconds), w.during_wait()))
    w.execute = lambda *options: ap.main(["--repo", str(w.repo), "--interval", "1", *options], start_job=start)
    w.during_wait = w.after_poll = lambda: None
    w.after_fix = lambda: w.works.pop(0)()
    w.git, w.commit = git, commit
    w.patches = lambda: sorted(w.logs.glob("*.stopped-*"))
    w.issue_rows = lambda: [r[2:4] for r in w.rows() if r[1] == "issue#1" and r[2] != "started"]
    return w


def write(left, name, text="done\n"):
    def work():
        (left.folder / name).parent.mkdir(exist_ok=True)
        (left.folder / name).write_text(text)
    return work


def staged(left):
    return left.git("ls-files", "--stage", cwd=left.folder)


def half_done(left, end=None):
    """A worker that stops after each kind of change. files() of its worktree then goes to left.stopped, and what it
    staged goes to left.staged."""
    def work():
        wt = left.folder
        (wt / "src/old.txt").write_text("changed, and staged\n")
        (wt / "src/only staged.txt").write_bytes(b"new and staged,\r\nthen removed\rwithout a last newline")
        (wt / "src/only-staged.bin").write_bytes(bytes(range(256)) * 9)
        left.git("add", "src", cwd=wt)
        (wt / "src/old.txt").write_text("changed again")
        (wt / "src/only staged.txt").unlink()
        (wt / "src/only-staged.bin").unlink()
        (wt / "src/gone.txt").unlink()
        (wt / "outside é.txt").write_text("new, outside Allowed paths\r\n")
        (wt / "src/data.bin").write_bytes(bytes(range(256)))
        (wt / "src/empty").touch()
        (wt / "src/tool.sh").write_text("#!/bin/sh\n")
        (wt / "src/tool.sh").chmod(0o755)
        (wt / "src/result.cache").write_text("new, and .gitignore names it\n")
        (wt / ".venv").mkdir()
        (wt / ".venv/.gitignore").write_text("*\n")  # as uv makes it
        (wt / ".venv/pyvenv.cfg").write_text("version = 3\n")
        left.stopped, left.staged = files(wt), staged(left)
        if end:
            raise end
        left.exit = 1
    return work


def patched(left, tmp_path):
    """The files of the one saved patch, applied to the commit that the stopped worker started from. The patch also
    gives back what the worker staged, once the comment marks before those changes are gone."""
    [patch] = left.patches()
    lines = [line[2:] for line in patch.read_bytes().split(b"\n") if line.startswith(b"# ")]
    index = tmp_path / "index.patch"
    index.write_bytes(b"\n".join([*lines, b""]))

    def applied(name, saved, *options):
        copy = tmp_path / name
        left.git("clone", "-q", str(left.repo), str(copy))
        left.git("checkout", "-q", left.first, cwd=copy)
        left.git("apply", "--allow-empty", *options, str(saved), cwd=copy)
        return copy
    assert not lines or left.git("ls-files", "--stage", cwd=applied("index", index, "--index")) == left.staged
    return files(applied("folder", patch))


@pytest.mark.parametrize("step", ["push", "create"])
def test_commit_of_a_stopped_launch_gets_its_pr_without_a_worker(left, step):
    """#235, as for #221 on 2026-12-30: the worker finished, and the network failed for longer than the launch tries
    again. The next poll fails on the same network, and the one after it opens the PR with the launch's own text."""
    left.works = [write(left, "src/done.txt")]
    failures = [NO_HOST if step == "push" else IO_TIMEOUT] * 8
    setattr(left, "pushes" if step == "push" else "creates", failures)
    assert left.execute() == 0
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "failure", "launch", "opened", "skip", "skip"], rows
    assert rows[2] == rows[4] == publish(left.folder) and rows[5][1] == f"#1: {URL}/pull/20"
    assert len(left.prompts) == 1 and len(left.prs) == 1 and len(set(left.bodies)) == 1
    assert left.bodies[0].startswith("Closes #1.\n\nWorker: claude -p.\n\nWorker usage: 0.0 min, 1 turns, ")
    assert left.bodies[0].endswith("## Worker report\n\nfixed")
    assert left.git("ls-remote", "origin", "1-task-1").split()[0] == left.git("rev-parse", "1-task-1")
    assert left.git("diff", "--name-only", "main", "1-task-1") == "src/done.txt"
    assert not left.patches() and left.folder.is_dir() and not ap.tags(left.issues[0]) & {"needs-owner"}


@pytest.mark.parametrize("end", ["the hours", "the worker"])
def test_unfinished_changes_are_saved_and_the_issue_starts_again_from_the_current_main(left, tmp_path, end):
    left.works = [half_done(left, Killed() if end == "the hours" else None)]
    if end == "the hours":
        with pytest.raises(Killed):
            left.execute()
        main = left.commit("src/other.txt", "another PR\n")
    else:
        main = left.first

    def second():
        left.exit = 0
        assert files(left.folder) == files(left.repo)  # nothing of the first worker
        assert left.git("rev-parse", "HEAD", cwd=left.folder) == main
        write(left, "src/done.txt")()
    left.works.append(second)
    assert left.execute() == 0
    rows = left.issue_rows()
    [patch] = left.patches()
    assert re.fullmatch(r"1\.stopped-\d{8}T\d{6}Z\.patch", patch.name)
    assert [r for r in rows if r[0] != "failure"] == [
        ["launch", "open, approved and unblocked"], relaunch(left.folder),
        ["saved", f"the changes in {left.folder}, which is removed with its branch"],
        ["opened", f"#1: {URL}/pull/20"], *[["skip", "open closing PR"]] * 2]
    assert [r[4] for r in left.rows() if r[2] == "saved"] == [str(patch)]
    assert b"\n# +changed, and staged\n" in patch.read_bytes()
    assert patched(left, tmp_path) == left.stopped
    assert len(left.prompts) == 2 and left.git("diff", "--name-only", "main", "1-task-1") == "src/done.txt"


@pytest.mark.parametrize("change", ["staged-then-removed", "staged-then-undone", "unstaged-file", "staged-and-kept"])
def test_patch_holds_what_only_the_index_has(left, tmp_path, change):
    """Review of PR #237: Git's index can hold a change that the folder lacks. A patch without one has no comment."""
    def work():
        wt, name = left.folder, "src/new.txt" if change == "staged-then-removed" else "src/old.txt"
        (wt / name).write_text("staged\n")
        left.git(*(["rm", "-q", "-f", "--cached"] if change == "unstaged-file" else ["add"]), name, cwd=wt)
        if change == "staged-then-removed":
            (wt / name).unlink()
        elif change in ("staged-then-undone", "unstaged-file"):
            (wt / name).write_text("old\n")
        left.stopped, left.staged, left.exit = files(wt), staged(left), 1
    left.works = [work, lambda: None]
    assert left.execute() == 0
    assert patched(left, tmp_path) == left.stopped
    assert (b"# diff --git" in left.patches()[0].read_bytes()) == (change != "staged-and-kept")
    assert len(left.prompts) == 2


def test_unresolved_merge_which_no_patch_can_hold_stops_the_removal(left):
    """Git's index holds three versions of a file in a conflict, and the folder only one."""
    def work():
        blob = left.git("rev-parse", "HEAD:src/old.txt", cwd=left.folder)
        left.git("rm", "-q", "--cached", "src/old.txt", cwd=left.folder)
        REAL_RUN(["git", "update-index", "--index-info"], cwd=left.folder, check=True, text=True,
                 input="".join(f"100644 {blob} {stage}\tsrc/old.txt\n" for stage in (1, 2, 3)))
        left.staged, left.exit = staged(left), 1
    left.works = [work]
    assert left.execute() == 0
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "label", "failure", "skip", "skip"], rows
    assert "unmerged" in rows[4][1] and staged(left) == left.staged and not left.patches()
    assert left.git("rev-parse", "1-task-1") == left.first and len(left.prompts) == 1


@pytest.mark.parametrize("kind", ["commit", "changes"])
def test_recovery_runs_no_hook_that_the_stopped_worker_wrote(left, monkeypatch, tmp_path, kind):
    """Review of PR #237: a repository's settings can name hooks by a path in the worktree, where a worker writes. The
    settings that the owner's environment gives Git stay on."""
    leave(left, kind)
    ran, hooks = tmp_path / "ran", left.folder / ".githooks"
    hooks.mkdir()
    for event in (*review_eval.HOOK_EVENTS, "named"):
        (hooks / event).write_text(f'#!/bin/sh\necho "$0" >> "{ran}"\n')
        (hooks / event).chmod(0o755)
    origin = f"url.{left.repo.parent / 'origin.git'}.insteadOf"
    left.git("config", "--unset", origin)
    for name, value in {"COUNT": "1", "KEY_0": origin, "VALUE_0": f"{URL}.git"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    left.git("config", "core.hooksPath", ".githooks")
    left.git("config", "core.fsmonitor", ".githooks/fsmonitor-watchman")
    left.git("config", "hook.spy.command", "test ! -e .githooks/named || .githooks/named")
    for event in ("post-commit", "pre-push", "reference-transaction", "post-index-change"):
        left.git("config", "--add", "hook.spy.event", event)
    left.git("status", cwd=left.folder)
    assert ran.read_text()  # the hooks work
    ran.unlink()
    left.works = [write(left, "src/done.txt")]
    assert left.execute() == 0
    assert not ran.exists(), ran.read_text()
    assert len(left.prs) == 1 and len(left.patches()) == len(left.prompts) == (kind == "changes")
    assert left.git("ls-remote", "origin", "1-task-1").split()[0] == left.git("rev-parse", "1-task-1")


@pytest.mark.parametrize("kind", ["commit", "changes"])
def test_open_pr_of_the_branch_is_used_once_github_links_it_to_the_issue(left, monkeypatch, kind):
    """Review of PR #237: GitHub can list a PR before it shows which issue the PR closes. Two such polls ended the run.
    An older PR of the branch, which is closed, changes nothing."""
    leave(left, kind)
    link = make_pr()["closingIssuesReferences"]
    left.prs = [make_pr(19, headRefName="1-task-1", state="CLOSED"),
                make_pr(headRefName="1-task-1", closingIssuesReferences=[], labels=labels("needs-owner"))]
    before, polls = kept(left), []

    def sleep(seconds):
        polls.append(seconds)
        left.clock += seconds
        if len(polls) == 4:
            left.prs[1]["closingIssuesReferences"] = link
    monkeypatch.setattr(ap, "sleep", sleep)
    assert left.execute() == 0
    assert left.issue_rows() == [of_pr("open", 20, left.folder)] * 4 + [["skip", "open closing PR"]] * 2
    assert ["skip", "issue or PR has needs-owner"] in [r[2:4] for r in left.rows() if r[1] == "pr#20"]
    assert kept(left) == before and not left.prompts and not left.bodies


def test_worker_that_stopped_without_a_change_starts_again_once(left):
    left.works, left.exit = [lambda: None] * 2, 1
    assert left.execute() == 0
    [patch] = left.patches()
    assert patch.read_bytes() == b"" and len(left.prompts) == 2 and stays(left.folder) in left.issue_rows()


def test_second_stop_waits_for_the_owner_and_keeps_the_folder(left):
    """Also when the owner takes the label off again, in a later run."""
    left.works = [half_done(left), write(left, "src/second.txt", "second\n")]
    assert left.execute() == 0
    [patch] = left.patches()
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "saved", "failure", "needs-owner", "label",
                                    "skip"], rows
    assert rows[5] == stays(left.folder) and str(left.folder) in rows[-1][1]
    assert "needs-owner" in ap.tags(left.issues[0])
    left.issues[0]["labels"] = labels("autopilot")
    assert left.execute() == 0
    assert left.issue_rows().count(stays(left.folder)) == 2 and "needs-owner" in ap.tags(left.issues[0])
    assert len(left.prompts) == 2 and left.patches() == [patch]
    assert sum(c[:3] == ["git", "worktree", "remove"] for c in left.calls) == 1
    assert files(left.folder)["src/second.txt"][0] == b"second\n" and left.git("rev-parse", "1-task-1") == left.first


def test_disk_that_is_full_removes_nothing_and_the_owner_can_start_it_again(left, monkeypatch, tmp_path):
    left.works = [half_done(left)]
    write_bytes = Path.write_bytes

    def full(path, data):
        write_bytes(path, data[:100] if ".stopped-" in path.name else data)
        if ".stopped-" in path.name:
            raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(Path, "write_bytes", full)
        assert left.execute() == 0
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "label", "failure", "skip", "skip"], rows
    assert "No space left on device" in rows[4][1] and str(left.folder) in rows[5][1]
    assert files(left.folder) == left.stopped and left.git("rev-parse", "1-task-1") == left.first
    assert staged(left) == left.staged and left.git("show", ":src/old.txt", cwd=left.folder) == "changed, and staged"
    assert not left.has("git", "worktree", "remove") and not left.has("git", "branch", "-q", "-D")
    left.issues[0]["labels"] = labels("autopilot")

    def second():
        left.exit = 0
        write(left, "src/done.txt")()
    left.works = [second]
    assert left.execute() == 0
    assert len(left.prs) == 1 and patched(left, tmp_path) == left.stopped


@pytest.mark.parametrize("commits", [True, False], ids=["with-a-commit", "without-a-commit"])
def test_repository_in_the_folder_which_no_patch_can_hold_stops_the_removal(left, commits):
    """A patch names only the commit of a repository that the worker made in its folder, and none of its files."""
    def work():
        nested = left.folder / "src/nested"
        left.git("init", "-q", str(nested))
        (nested / "kept.txt").write_text("kept\n")
        if commits:
            left.git("add", "-A", cwd=nested)
            left.git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-q", "-m", "x", cwd=nested)
        write(left, "src/old.txt", "staged\n")()
        left.git("add", "src/old.txt", cwd=left.folder)
        left.exit, left.staged = 1, staged(left)
    left.works = [work]
    assert left.execute() == 0
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "label", "failure", "skip", "skip"], rows
    assert ("submodules" if commits else "src/nested") in rows[4][1]
    assert (left.folder / "src/nested/kept.txt").read_text() == "kept\n" and len(left.prompts) == 1
    assert left.git("branch", "--list", "1-task-1")
    assert commits or staged(left) == left.staged  # the save failed


def test_commit_outside_the_allowed_paths_is_not_pushed(left):
    """The owner changes the Allowed paths after the launch's commit. Such a folder does not end the whole run."""
    left.works, left.pushes = [write(left, "src/done.txt")], [NO_HOST]
    left.during_wait = lambda: left.issues[0].update(body=make_issue(paths="docs/**")["body"])
    assert left.execute() == 0
    rows = left.issue_rows()
    assert ["label", "issue#1 needs-owner"] in rows, rows
    assert any(r[0] == "failure" and "'src/done.txt' is outside Allowed paths: docs/**" in r[1] for r in rows), rows
    assert not left.prs and not left.git("ls-remote", "origin", "1-task-1") and left.folder.is_dir()


@pytest.mark.parametrize("step", ["pushes", "creates"])
def test_refused_commit_waits_for_the_owner_whatever_its_title_says(left, step):
    """Only the answer of Git or GitHub shows a network failure. gh gets the title, which its error can repeat."""
    left.issues[0]["title"] = "Retry after a connection reset"
    left.folder = left.folder.with_name("1-retry-after-a-connection-reset")
    left.works = [write(left, "src/done.txt")]
    setattr(left, step, ["remote: Permission to octo/project.git denied"] * 2)
    assert left.execute() == 0
    rows = left.issue_rows()
    assert [r[0] for r in rows] == ["launch", "failure", "launch", "label", "failure", "skip", "skip"], rows
    assert rows[2] == publish(left.folder) and "denied" in rows[4][1] and len(left.prompts) == 1
    left.issues[0]["labels"] = labels("autopilot")  # the owner repaired the access
    assert left.execute() == 0 and len(left.prs) == 1 and len(left.prompts) == 1


def state(left):
    """Everything that a step could change: each file beside the checkout, the branches here and on origin, and the
    labels."""
    return (files(left.repo.parent), left.git("for-each-ref"), left.git("ls-remote", "origin"),
            left.git("worktree", "list", "--porcelain"), json.dumps([left.issues, left.prs]))


def leave(left, kind):
    """Leave what a stopped launch of issue #1 leaves: its commit, unfinished changes, or those of a second stop."""
    left.git("worktree", "add", "-q", "-b", "1-task-1", str(left.folder), "main")
    left.logs.mkdir(exist_ok=True)
    write(left, "src/done.txt")()
    if kind == "commit":
        left.git("add", "-A", cwd=left.folder)
        left.git("commit", "-q", "-m", "Task 1 (#1)\n\nWorker: codex exec.", cwd=left.folder)
        (left.logs / "1.usage.txt").write_text("Worker usage: 7.0 min.")
    elif kind == "second stop":
        (left.logs / "1.stopped-20261230T101500Z.patch").touch()


@pytest.mark.parametrize(("kind", "row"), [("commit", publish), ("changes", relaunch), ("second stop", stays)])
def test_dry_run_shows_how_a_left_launch_goes_on_and_changes_nothing(left, capsys, kind, row):
    leave(left, kind)
    before = state(left)
    assert left.dry() == 0
    rows = [line.split("\t")[1:4] for line in capsys.readouterr().out.splitlines()]
    assert [r for r in rows if r[0] != "queue"] == [["issue#1", *row(left.folder)]]
    assert state(left) == before and not left.prompts


@pytest.mark.parametrize("usage", ["Worker usage: 7.0 min.", "(no usage)"], ids=["usage", "older-launcher"])
def test_left_commit_of_another_engine_keeps_its_text_and_a_missing_file_says_so(left, usage):
    """The commit names the engine of the stopped launch, whatever engine this run builds with. The launcher before #235
    saved no usage line."""
    leave(left, "commit")
    if usage == "(no usage)":
        (left.logs / "1.usage.txt").unlink()
    assert left.execute() == 0
    assert left.bodies == [f"Closes #1.\n\nWorker: codex exec.\n\n{usage}\n\n## Worker report\n\n(no report)"]
    assert len(left.prs) == 1 and not left.prompts


@pytest.mark.parametrize("why", ["closed PR", "merged PR", "running worker", "paused issue", "unknown commit"])
@pytest.mark.parametrize("kind", ["commit", "changes", "second stop"])
def test_autopilot_leaves_the_folder_of_other_work_alone(left, kind, why):
    """A second worker that still runs has not stopped again, so its issue gets no needs-owner."""
    leave(left, kind)
    patches = left.patches()
    if "PR" in why:
        left.prs = [make_pr(headRefName="1-task-1", state=why.split()[0].upper())]
    elif why == "running worker":
        left.processes = f"claude -p --name {left.folder}\n"
    elif why == "paused issue":
        left.issues[0]["labels"] = labels("autopilot", "needs-owner")
    else:
        left.git("commit", "-q", "--allow-empty", "-m", "Work of a person", cwd=left.folder)
    before = files(left.folder), left.git("for-each-ref"), left.git("ls-remote", "origin")
    assert left.execute("--hours", "0.001") == 0
    assert (files(left.folder), left.git("for-each-ref"), left.git("ls-remote", "origin")) == before
    assert not left.prompts and left.patches() == patches and not left.bodies
    assert ("needs-owner" in ap.tags(left.issues[0])) == (why in ("paused issue", "unknown commit"))
    assert all(r[0] in ("skip", "wait", "needs-owner", "label") for r in left.issue_rows())


def kept(left):
    """What autopilot must leave as it is while a launch of issue #1 goes on."""
    return files(left.folder), staged(left), left.git("for-each-ref"), left.git("ls-remote", "origin"), left.patches()


@pytest.mark.parametrize(("kind", "meanwhile"), [
    *product(["commit", "changes"], ["engine starts", "launcher works", "PR opens"]), ("second stop", "launcher works")])
def test_launch_that_goes_on_after_the_poll_keeps_its_folder(left, kind, meanwhile):
    """Review of PR #237: the poll finds the folder and no engine. Before its item starts, the engine of the launch
    starts, or GitHub shows the launch's PR. The launch can also work without an engine all the time."""
    leave(left, kind)
    left.git("add", "-A", cwd=left.folder)
    if meanwhile == "engine starts":
        left.after_poll = lambda: setattr(left, "processes", f"claude -p --name {left.folder}\n")
    elif meanwhile == "PR opens":  # GitHub does not link it to the issue yet
        left.after_poll = lambda: left.prs or left.prs.append(
            make_pr(headRefName="1-task-1", closingIssuesReferences=[]))
    before = kept(left)
    with run_workers.claim(1, left.repo) if meanwhile == "launcher works" else nullcontext():
        assert left.execute("--hours", "0.001") == 0
    assert kept(left) == before and not left.prompts and not left.bodies
    rows = left.issue_rows()
    if kind == "second stop":
        assert set(map(tuple, rows)) == {tuple(stays(left.folder))}  # and no label
    else:
        why = {"engine starts": "worker already running", "launcher works": "another launch of issue #1 has not ended",
               "PR opens": of_pr("open", 20, left.folder)[1]}[meanwhile]
        assert rows[1] == ["skip", why] and {r[0] for r in rows} <= {"launch", "skip", "wait"}, rows


def test_commit_that_a_launcher_makes_after_the_poll_is_not_saved_as_unfinished(left):
    """The launcher then ends, for example because its push fails."""
    leave(left, "changes")

    def commit():
        if not left.prs:
            left.git("add", "-A", cwd=left.folder)
            left.git("commit", "-q", "-m", "Task 1 (#1)\n\nWorker: codex exec.", cwd=left.folder)
    left.after_poll = commit
    assert left.execute() == 0
    assert len(left.prs) == 1 and not left.patches() and not left.prompts and left.folder.is_dir()


@pytest.mark.parametrize("command", ["worktree add", "add -A", "commit -q", "push -q"])
@pytest.mark.parametrize("stopped_before", [False, True])
def test_poll_during_a_standalone_launch_leaves_its_folder_alone(left, capsys, command, stopped_before):
    """Review of PR #237: run_workers.py makes the folder before its engine starts, and works on after the engine ends.
    Autopilot polls at each of these commands, when ps lists no engine."""
    polls = []

    def poll():
        before = kept(left)
        assert left.execute("--hours", "0.0005") == 0
        polls.append(kept(left) == before)
    left.logs.mkdir(parents=True)
    if stopped_before:
        (left.logs / "1.stopped-20261230T101500Z.patch").touch()
    left.works, left.during = [write(left, "src/done.txt")], {command: poll}
    assert run_workers.main(["--repo", str(left.repo), "1"]) == 0, capsys.readouterr().out
    assert polls == [True] and len(left.prs) == len(left.prompts) == 1
    assert not ap.tags(left.issues[0]) & {"needs-owner"}
    assert left.git("ls-remote", "origin", "1-task-1").split()[0] == left.git("rev-parse", "1-task-1")


def test_folder_outside_the_worktree_folder_stays_while_its_issue_starts(left):
    outside = left.repo.parent / "own/1-mine"
    left.git("worktree", "add", "-q", "-b", "1-mine", str(outside), "main")
    (outside / "src/mine.txt").write_text("mine\n")
    before = files(outside)
    left.works = [write(left, "src/done.txt")]
    assert left.execute() == 0
    assert files(outside) == before and len(left.prs) == 1 and not left.patches()


# The commands of a launch whose pushes all end with a network failure.
LAUNCH_TOOLS = """
import json, os, sys
from pathlib import Path
root, tool, args = Path(os.environ["FIXTURE"]), Path(sys.argv[0]).name, sys.argv[1:]
with (root / "commands").open("a") as log:
    log.write(" ".join([tool, *args[:2]]) + "\\n")
if tool == "git":
    if args[0] == "push":
        sys.exit("fatal: unable to access 'https://github.com/octo/project.git/': i/o timeout")
    elif "get-url" in args:
        print("https://github.com/octo/project.git")
    elif args[:2] == ["worktree", "add"]:
        Path(args[-2]).mkdir(parents=True)
    elif args[0] == "branch":
        print("1-task-1")
    elif args[0] == "rev-parse":
        print("a" * 40 + "\\n" + "a" * 40)
    elif args[0] == "diff":
        print("src/change", end="\\0")
elif tool == "gh":
    print("[]" if args[1] == "list" else (root / "issue").read_text())
elif tool == "uv":
    print(root)
elif args[:2] == ["plugin", "list"]:
    print('{"installed":[{"pluginId":"pstack@cursor-plugins","version":"1.2.3","enabled":true}]}')
"""


def test_item_process_starts_no_new_try_past_the_time_limit_of_the_run(tmp_path, monkeypatch):
    """Codex review of PR #228: an item's own interpreter did not know the run's deadline. While the coordinator still
    deleted another item's folder, the item pushed again two seconds past the deadline. Here no coordinator stops the
    real item process, and a wait takes longer than the time left."""
    repo, workers, tools = tmp_path / "project", tmp_path / "production/agent-kit/workers", tmp_path / "bin"
    (repo / ".git").mkdir(parents=True)
    logs = tmp_path / "project-wt/logs"
    scratch = logs / "item-test"
    for folder in (workers, tools, scratch):
        folder.mkdir(parents=True)
    write_test_stack(tmp_path)
    shutil.copyfile(tmp_path / "stack.toml", workers.parent / "stack.toml")
    write_inventory(tmp_path, workers.parent, REPO)
    (workers.parents[1] / "hubs.toml").write_text("hubs = " + json.dumps([str(tmp_path)]))
    for source in Path(ap.__file__).parent.glob("*.py"):
        if not source.name.startswith("test_"):
            text = source.read_text().replace("RETRY_WAITS = (5, 15, 30)", "RETRY_WAITS = (120, 120, 120)")
            (workers / source.name).write_text(text)
    assert "(120, 120, 120)" in (workers / "run_workers.py").read_text()
    (tmp_path / "issue").write_text(json.dumps(make_issue()))
    (tools / "command").write_text(f"#!{sys.executable}\n{LAUNCH_TOOLS}")
    (tools / "command").chmod(0o755)
    for name in ("git", "gh", "uv", "codex"):
        (tools / name).symlink_to(tools / "command")
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("FIXTURE", str(tmp_path))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(ap, "__file__", str(workers / "autopilot.py"))  # which start_job runs
    log = logs / "autopilot-2026-12-30.tsv"
    token = ap.DEADLINE.set(monotonic() + 60)
    try:
        proc = ap.start_job(ap.Job(str(repo), REPO, URL, "codex", str(log), make_issue(), "launch", start=HEAD,
                                   engine="codex"), scratch)
    finally:
        ap.DEADLINE.reset(token)
    try:
        assert proc.wait(timeout=60) == 1
    finally:
        ap.stop_job(proc)
    rows = [line.split("\t")[2:4] for line in log.read_text().splitlines()]
    assert [r[0] for r in rows] == ["started", "failure"] and "i/o timeout" in rows[1][1], rows
    assert (tmp_path / "commands").read_text().count("git push") == 1
