"""Merge an approved PR with merge_pr. Keep the branch up to date while main moves, and merge a head other than
the reviewed one only if it adds main's content and nothing else."""
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import Stale, run
import merge_pr


MERGE_WAIT_S = 900
CHECK_RUNS = 3  # each update for a move of main runs the checks again
SETTLE_S = 10  # GitHub can take seconds to show the head that an update made


class MainMoved(Stale):
    """Main moved, and no up-to-date head could merge within the merge wait. A later poll retries the PR."""


def run_seconds(check):
    try:
        return (datetime.fromisoformat(check["completed_at"]) -
                datetime.fromisoformat(check["started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):  # a commit status, or a run without times
        return 0


class MergeStep:
    def merge(self, check, wt):
        reviewed = self.pr["headRefOid"]
        # The branch updates below cover a move of main during the review. A push to the PR needs a new review.
        _, current = self.live(check_revisions=False)
        if current["headRefOid"] != reviewed:
            raise Stale("PR headRefOid changed")
        merged = []

        # merge_pr refuses a head that adds more than main's content to the reviewed head. Guard its
        # final command as well, so the head it merges is still the PR's head and all its checks pass.
        def checked_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "merge"]:
                head = cmd[cmd.index("--match-head-commit") + 1]
                _, current = self.live(check_revisions=False)
                if current["headRefOid"] != head:
                    raise merge_pr.Moved(f"PR head changed from {head} to {current['headRefOid']}")
                self.pr["headRefOid"] = head  # head_checks reads the job's head
                if ci_state(self.head_checks(current))[0] != "review":
                    raise Stale("head checks changed after review")
                merged.append(head)
            kw["cwd"] = self.repo
            return subprocess.run(cmd, **kw)

        # Check both revisions so adding a table enables the gate immediately
        # and deleting an existing table requires the owner's attention.
        # Otherwise check a table that an update brings from main.
        table = wt / "rules.toml"
        has_rules = any(run(["git", "ls-tree", "--name-only", sha, "--", "rules.toml"],
                            cwd=wt).stdout.strip() for sha in (reviewed, self.pr["baseRefOid"]))
        wait = max(self.merge_wait, CHECK_RUNS * max(map(run_seconds, self.checks), default=0))
        deadline = monotonic() + wait
        while True:
            # GitHub can report a clean state for a while after main moves. gh compares the branches itself.
            if not self.pr["isCrossRepository"] and not self.update_branch():
                raise Stale("branch conflicts with main")
            self.record("wait", f"up to {deadline - monotonic():.0f} s for {check} to pass on the PR head "
                                "and a clean merge state")
            try:
                merge_pr.merge_pr(self.remote, self.pr["number"], check, deadline - monotonic(),
                                  rules=table if has_rules else None, rules_if_present=None if has_rules else table,
                                  checkout=Path(self.repo), run_gh=checked_run, expect_head=reviewed)
                break
            except merge_pr.Moved as exc:
                self.record("moved", str(exc))
                if self.pr["isCrossRepository"]:
                    raise Stale(f"{exc}; only the fork's owner updates its branch") from exc
                if monotonic() + SETTLE_S >= deadline:
                    raise MainMoved(f"main moved; no up-to-date head merged within {wait:.0f} s") from exc
                sleep(SETTLE_S)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                _, current = self.live(check_revisions=False)
                if current["headRefOid"] == reviewed and current["mergeStateStatus"] != "BEHIND":
                    raise
                raise MainMoved(f"main moved; {check} on {current['headRefOid']} and a clean merge state "
                                f"took longer than {wait:.0f} s") from exc
            except (merge_pr.Unreviewed, merge_pr.CheckFailed) as exc:
                raise Stale(str(exc)) from exc  # the next poll reviews or fixes the new head
            except merge_pr.RulesRefused as exc:
                self.live(check_revisions=False)
                self.label("pr", "needs-owner")
                self.record("needs-owner", str(exc))
                return
        self.record("merge", f"approved {reviewed}, merged {merged[-1]}")
