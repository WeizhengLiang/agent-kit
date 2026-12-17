"""Exercise how head checks and commit statuses decide whether a PR waits, gets a fix or gets a review."""
import json
import subprocess

import pytest

import autopilot as ap
from new_hub import FIX_LABELS
from test_autopilot import BASE, REPO, URL, check, labels, ready_worker_home, runner_hubs, world

# The annotation on every job GitHub refused to start from 2026-12-08 23:31 UTC.
NOT_STARTED = ("The job was not started because recent account payments have failed or your spending limit "
               "needs to be increased. Please check the 'Billing & plans' section in your settings")


def test_stale_ci_alone_cannot_start_review(world, capsys):
    world.checks = [check(head=BASE)]
    assert world.dry() == 0
    assert "pr#20\twait" in capsys.readouterr().out
    assert not world.prompts


@pytest.mark.parametrize(("state", "action"), [("PENDING", "wait"), ("FAILURE", "fix")])
def test_commit_status_can_veto_green_check_runs(world, capsys, state, action):
    world.prs[0]["statusCheckRollup"] = [{"__typename": "StatusContext", "context": "integration",
                                         "state": state, "targetUrl": "https://ci.example/job/1"}]
    assert world.dry() == 0
    assert f"pr#20\t{action}" in capsys.readouterr().out


def failed_actions_job(world, monkeypatch, steps, runner, annotations):
    """Make the head's only check a failed GitHub Actions job with these steps, runner and annotations."""
    world.checks = [dict(check(conclusion="failure"), app={"slug": "github-actions"})]
    replies = {f"repos/{REPO}/check-runs/456/annotations": [{"message": m} for m in annotations],
               f"repos/{REPO}/actions/jobs/456": {"id": 456, "steps": steps, "runner_name": runner}}

    def run(cmd, **kw):
        if cmd[:2] == ["gh", "api"] and cmd[2] in replies:
            world.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(replies[cmd[2]]), "")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("used", [(), FIX_LABELS], ids=["fresh-pr", "fix-rounds-used"])
@pytest.mark.parametrize(("steps", "runner", "annotations", "why"), [
    ([], None, [], "It completed with no steps and no runner."),
    ([{"name": "Set up job"}], "GitHub Actions 2", [NOT_STARTED], f'GitHub says: "{NOT_STARTED}".'),
], ids=["no-steps-no-runner", "annotation"])
def test_job_github_never_started_stops_the_queue_without_a_fix(world, monkeypatch, used, steps, runner,
                                                                 annotations, why):
    world.prs[0]["labels"] = labels(*used)
    failed_actions_job(world, monkeypatch, steps, runner, annotations)
    assert world.execute() == 1
    message = (f"CI did not run on pr#20: GitHub did not start job unit ({URL}/actions/runs/123/job/456). "
               f"{why} Rerun the job once GitHub can start it, then restart autopilot.")
    rows = world.rows()
    assert {r[3].strip() for r in rows if r[2] == "failure"} == {message}
    assert rows[-1][1:4] == ["queue", "stop", "three consecutive failures"]
    assert not any(r[2] in {"fix", "needs-owner", "label"} for r in rows)
    assert ap.tags(world.prs[0]) == set(used) and ap.tags(world.issues[0]) == {"autopilot"}
    assert not world.has("gh", "run", "view") and not world.prompts


def test_failed_actions_job_that_ran_still_gets_a_fix_round(world, monkeypatch):
    failed_actions_job(world, monkeypatch, [{"name": "Run tests", "conclusion": "failure"}], "GitHub Actions 2",
                       ["Process completed with exit code 1."])
    world.execute()
    assert world.has("gh", "api", f"repos/{REPO}/actions/jobs/456")
    assert world.has("gh", "run", "view") and "assertion failed in parser" in world.prompts[0]
    assert "autopilot-fix-1" in ap.tags(world.prs[0])
