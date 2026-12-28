"""Exercise how head checks and commit statuses decide whether a PR waits, gets a fix or gets a review."""
import json
import subprocess
from types import SimpleNamespace

import pytest

import autopilot as ap
from autopilot_ci import CiDidNotRun
from new_hub import FIX_LABELS
from test_autopilot import (BASE, CHECKS_PENDING, HEAD, REPO, REQUIRED, URL, check, labels, ready_worker_home,
                            runner_hubs, two_ticks, world)

# The annotation on every job GitHub refused to start from 2026-12-08 23:31 UTC.
NOT_STARTED = ("The job was not started because recent account payments have failed or your spending limit "
               "needs to be increased. Please check the 'Billing & plans' section in your settings")
RAN = [{"name": "Run tests", "conclusion": "failure"}]


def test_stale_ci_alone_cannot_start_review(world, capsys):
    world.checks = [check(head=BASE)]
    assert world.dry() == 0
    assert "pr#20\twait" in capsys.readouterr().out
    assert not world.prompts


@pytest.mark.parametrize("step", ["review", "merge"])
@pytest.mark.parametrize(("checks", "result"), [
    ([check()], ""), ([check(), check(name=REQUIRED, status="in_progress", conclusion=None)], ""),
    ([check(name=REQUIRED), check(status="in_progress", conclusion=None)], ""),
    ([check(), check(name=REQUIRED, conclusion="skipped")], "; it finished with skipped"),
    ([check(name=REQUIRED), check(name=REQUIRED, conclusion="neutral")], "; it finished with neutral"),
], ids=["not-reported", "running", "other-check-running", "skipped", "one-run-neutral"])
def test_no_review_or_merge_starts_until_the_required_check_succeeded(world, step, checks, result):
    """#175: only a second review waited for the required check, so a first review could start without it. Two ticks.
    For the merge, the first tick's review approves the head, and then its checks run again."""
    started = []

    def start(job, scratch):
        started.append(job.action)
        (scratch / "approval").write_text(HEAD)  # what the review step reports to the queue
        world.checks = checks
        return SimpleNamespace(poll=lambda: 0)
    if step == "review":
        world.checks = checks
    two_ticks(world, start)
    assert started == ["review"] * (step == "merge")
    assert [r[2:4] for r in world.rows() if r[1] == "pr#20"][-1] == [
        "wait", f"{CHECKS_PENDING}{result}, merge state CLEAN"]


@pytest.mark.parametrize("main_moved", [False, True])
@pytest.mark.parametrize(("checks", "step", "reason"), [
    ([check(name=REQUIRED, conclusion="failure")], "fix", "failed checks on head"),
    ([check(name=REQUIRED), check(conclusion="failure")], "fix", "failed checks on head"),
    ([check(name=REQUIRED, conclusion="skipped")], "wait",
     f"{CHECKS_PENDING}; it finished with skipped, merge state BEHIND"),
    ([check(name=REQUIRED), check(status="in_progress", conclusion=None)], "wait",
     f"{CHECKS_PENDING}, merge state BEHIND"),
], ids=["required-failed", "other-failed", "skipped", "other-running"])
def test_approved_head_that_github_shows_behind_gets_an_update_only_if_main_moved(world, checks, step, reason,
                                                                                main_moved):
    """Two ticks. The first tick's review approves the head, and then its checks run again. GitHub shows it BEHIND,
    also if it has main's tip. An update would then change nothing, so the checks decide the step."""
    def start(job, scratch):
        (scratch / "approval").write_text(HEAD)  # what the review step reports to the queue
        world.prs[0]["mergeStateStatus"], world.checks = "BEHIND", checks
        if main_moved:
            world.move_main()
        return SimpleNamespace(poll=lambda: 0)
    two_ticks(world, start)
    assert [r[2:4] for r in world.rows() if r[1] == "pr#20"] == [["review", "head checks passed"], (
        ["update", "behind or conflicting with main"] if main_moved else [step, reason])]


@pytest.mark.parametrize(("state", "action"), [("PENDING", "wait"), ("FAILURE", "fix")])
def test_commit_status_can_veto_green_check_runs(world, capsys, state, action):
    world.prs[0]["statusCheckRollup"] = [{"__typename": "StatusContext", "context": "integration",
                                         "state": state, "targetUrl": "https://ci.example/job/1"}]
    assert world.dry() == 0
    assert f"pr#20\t{action}" in capsys.readouterr().out


def failed_actions_job(world, monkeypatch, steps, runner, *pages, job=456):
    """Serve a failed GitHub Actions job with these steps, runner and annotation pages, and return its check."""
    replies = {f"repos/{REPO}/check-runs/{job}/annotations": [[{"message": m} for m in p] for p in pages or [[]]],
               f"repos/{REPO}/actions/jobs/{job}": {"id": job, "steps": steps, "runner_name": runner}}
    serve = subprocess.run

    def run(cmd, **kw):
        if cmd[:2] == ["gh", "api"] and cmd[2] in replies:
            assert cmd[2].endswith(f"/jobs/{job}") or {"--paginate", "--slurp"} <= set(cmd)
            world.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(replies[cmd[2]]), "")
        return serve(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    return dict(check(conclusion="failure"), id=job, details_url=f"{URL}/actions/runs/123/job/{job}",
                app={"slug": "github-actions"})


def stop_message(why, name="unit", job=456):
    return (f"CI did not run on pr#20: GitHub did not start job {name} ({URL}/actions/runs/123/job/{job}). "
            f"{why} Rerun the job once GitHub can start it, then restart autopilot.")


def assert_one_stop(world, message):
    rows = world.rows()
    assert rows[-1][1:4] == ["pr#20", "stop", message]
    assert sum(message in r[3] for r in rows) == 1
    assert not any(r[2] in {"failure", "fix", "needs-owner", "label"} for r in rows)
    assert not world.has("gh", "run", "view")


@pytest.mark.parametrize("used", [(), FIX_LABELS], ids=["fresh-pr", "fix-rounds-used"])
@pytest.mark.parametrize(("steps", "runner", "pages", "why"), [
    ([], None, [], "It completed with no steps and no runner."),
    (RAN, "GitHub Actions 2", [[NOT_STARTED]], f'GitHub says: "{NOT_STARTED}".'),
    (RAN, "GitHub Actions 2", [["Node.js 16 actions are deprecated."] * 30, [None, NOT_STARTED]],
     f'GitHub says: "{NOT_STARTED}".'),
], ids=["no-steps-no-runner", "annotation", "annotation-on-later-page"])
def test_job_github_never_started_stops_the_queue_at_once(world, monkeypatch, used, steps, runner, pages, why):
    world.prs[0]["labels"] = labels(*used)
    world.checks = [failed_actions_job(world, monkeypatch, steps, runner, *pages)]
    with pytest.raises(CiDidNotRun) as stop:
        world.execute()
    message = stop_message(why)
    # Python prints a SystemExit message to stderr and exits with status 1.
    assert stop.value.code == message
    assert world.clock == 0  # no retry tick
    assert_one_stop(world, message)
    assert ap.tags(world.prs[0]) == set(used) and ap.tags(world.issues[0]) == {"autopilot"}
    assert not world.prompts


def lookup_fails(world, monkeypatch, path):
    """Make GitHub fail to answer this API path, as a server error does."""
    serve = subprocess.run

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "api", path]:
            world.calls.append(list(cmd))
            raise subprocess.CalledProcessError(1, cmd, "", "gh: Server Error (HTTP 502)\n")
        return serve(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)


def test_first_job_github_never_started_stops_the_queue(world, monkeypatch):
    first = dict(failed_actions_job(world, monkeypatch, [], None, job=789), name="lint", conclusion="cancelled")
    world.checks = [first, failed_actions_job(world, monkeypatch, [], None, [NOT_STARTED])]
    with pytest.raises(CiDidNotRun):
        world.execute()
    assert_one_stop(world, stop_message("It completed with no steps and no runner.", "lint", 789))
    assert not world.has("gh", "api", f"repos/{REPO}/check-runs/456/annotations")


@pytest.mark.parametrize("path", ["check-runs/789/annotations", "actions/jobs/789"])
def test_failed_lookup_of_one_job_keeps_the_refusal_of_a_later_one(world, monkeypatch, path):
    unread = dict(failed_actions_job(world, monkeypatch, RAN, "GitHub Actions 2", ["Process completed."], job=789),
                  name="lint")
    refused = failed_actions_job(world, monkeypatch, [], None, [NOT_STARTED])
    lookup_fails(world, monkeypatch, f"repos/{REPO}/{path}")
    world.checks = [unread, refused]
    with pytest.raises(CiDidNotRun) as stop:
        world.execute()
    message = stop_message(f'GitHub says: "{NOT_STARTED}". Could not check job lint '
                           f'({URL}/actions/runs/123/job/789): "gh: Server Error (HTTP 502)".')
    assert stop.value.code == message
    assert world.clock == 0  # no retry tick
    assert_one_stop(world, message)


def test_failed_lookup_without_a_refusal_is_retried_as_an_ordinary_failure(world, monkeypatch):
    unread = dict(failed_actions_job(world, monkeypatch, RAN, "GitHub Actions 2", [], job=789), name="lint")
    ran = failed_actions_job(world, monkeypatch, RAN, "GitHub Actions 2", ["Process completed."])
    lookup_fails(world, monkeypatch, f"repos/{REPO}/actions/jobs/789")
    world.checks = [unread, ran]
    assert world.execute() == 1
    rows = world.rows()
    assert sum(r[2] == "failure" and "gh: Server Error (HTTP 502)" in r[3] for r in rows) == 3
    assert rows[-1][2:4] == ["stop", "three consecutive failures"]
    assert not any("CI did not run" in r[3] for r in rows)
    assert not world.prompts


def test_job_github_never_started_after_review_refuses_the_merge_then_stops_the_queue(world, monkeypatch):
    refused = dict(failed_actions_job(world, monkeypatch, [], None, [NOT_STARTED], job=789), name="lint")
    world.after_review = lambda: world.checks.append(refused)
    with pytest.raises(CiDidNotRun):
        world.execute()
    assert world.prs[0]["state"] == "OPEN"
    assert ["pr#20", "skip", "head checks changed after review"] in [r[1:4] for r in world.rows()]
    assert_one_stop(world, stop_message(f'GitHub says: "{NOT_STARTED}".', "lint", 789))


@pytest.mark.parametrize("notes", [
    ["Process completed with exit code 1."],
    [None, "Process completed with exit code 1."],
    ["AssertionError: expected 'The job was not started because billing failed'"],
], ids=["exit-code", "null-message", "quoted-refusal"])
def test_failed_actions_job_that_ran_still_gets_a_fix_round(world, monkeypatch, notes):
    world.checks = [failed_actions_job(world, monkeypatch, RAN, "GitHub Actions 2", notes)]
    world.execute()
    assert world.has("gh", "api", f"repos/{REPO}/actions/jobs/456")
    assert world.has("gh", "run", "view") and "assertion failed in parser" in world.prompts[0]
    assert "autopilot-fix-1" in ap.tags(world.prs[0])
