"""Exercise how head checks and commit statuses decide whether a PR waits, gets a fix or gets a review."""
import pytest

from test_autopilot import BASE, check, ready_worker_home, runner_hubs, world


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
