"""Exercise the merge step: product rules at merge, and a head or owner change after review."""
import json
import subprocess

import pytest

import autopilot as ap
import merge_pr
from test_autopilot import BASE, COMMIT, HEAD, check, inline_job, labels, ready_worker_home, runner_hubs, world


@pytest.mark.parametrize("revision", [HEAD, BASE], ids=["added-at-head", "deleted-at-head"])
def test_rules_refusal_pauses_pr_for_owner(world, monkeypatch, revision):
    world.rules_revisions.add(revision)

    def refuse(rules, head, remaining):
        assert head == HEAD and rules.name == "rules.toml"
        assert (rules.parent / ".git").is_dir()
        raise merge_pr.RulesRefused("missing enforcer")

    monkeypatch.setattr(merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0])
    assert len(world.prompts) == 1 and not world.has("gh", "pr", "merge")
    assert any("missing enforcer" in r[3] for r in world.rows())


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
    def moved(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "view"] and cmd[-1] == "headRefOid":
            world.prs[0]["headRefOid"] = COMMIT
        if cmd[1:2] == ["api"] and COMMIT in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"check_runs": [check(head=COMMIT)]}]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", moved)
    ap.main(["--repo", str(world.repo), "--hours", "0.0002"], start_job=inline_job)
    assert world.prs[0]["headRefOid"] == COMMIT and not world.has("gh", "pr", "merge")
    assert any("different head" in r[3] for r in world.rows())


def test_approved_fork_can_merge_into_owned_repo(world):
    world.prs[0]["isCrossRepository"] = True
    assert world.execute() == 0
    assert world.has("gh", "pr", "merge") and not world.has("git", "push")
