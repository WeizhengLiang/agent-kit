"""Exercise issue launches and fix rounds: scope, evidence, the two-round budget and engine run slots."""
import json
import os
import shutil
import stat
import subprocess
import sys
from contextvars import Context
from dataclasses import asdict
from pathlib import Path
from time import monotonic

import pytest

import autopilot as ap
import run_workers
import setup_claude_home
from test_autopilot import (COMMIT, HEAD, MAIN, REPO, SECOND_COMMIT, UPDATED_AGAIN, URL, World, check, claude_world,
                            inline_job, labels, ready_claude_home, ready_worker_home, runner_hubs, world)
from test_autopilot import issue as make_issue
from test_new_hub import write_inventory
from test_run_workers import PILOT_RUN, SEPARATED_RUN, hold_every_slot, stream
from test_setup_claude_home import (held_slots, local_claude_runs, undenied_store_outside_the_root,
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
