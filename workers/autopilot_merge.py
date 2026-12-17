"""Merge an approved PR with merge_pr. Keep the branch up to date while main moves, and merge a head other than
the reviewed one only if it adds main's content and nothing else."""
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import Stale, remaining, run
from new_hub import detail
import merge_pr


MERGE_WAIT_S = 900
CHECK_RUNS = 3  # each update for a move of main runs the checks again
SETTLE_S = 10  # GitHub can take seconds to show the head that an update made
MOVED = {"BEHIND", "DIRTY"}  # merge states of a head that main moved past, or into a conflict with


class MainMoved(Stale):
    """Main moved, and no up-to-date head could merge within the merge wait. The queue keeps the approval,
    so a later poll merges an update of the approved head without a second review."""


def run_seconds(check):
    try:
        return (datetime.fromisoformat(check["completed_at"]) -
                datetime.fromisoformat(check["started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):  # a commit status, or a run without times
        return 0


class MergeStep:
    def approval_covers(self, wt):
        """Report whether the kept approval covers the PR head: the head may add only main's content to it."""
        head = self.pr["headRefOid"]
        if head == self.approved:
            return True
        try:
            extra = list(map(merge_pr.shown, merge_pr.unreviewed_files(
                wt, self.approved, head, self.pr["baseRefOid"], lambda: min(60, remaining()))))
        except RuntimeError as exc:  # for example, a force push removed the approved commit
            extra = [str(exc)]
        if extra:
            self.record("unreviewed", f"approval of {self.approved} does not cover {head}: {', '.join(extra)}")
        return not extra

    def merge(self, wt):
        reviewed, check = self.approved, self.required_check
        start = self.pr["headRefOid"], self.pr["baseRefOid"]
        # The branch updates below cover a move of main. A push since the queue read the PR needs a new review.
        _, current = self.live(check_revisions=False)
        if current["headRefOid"] != start[0]:
            raise Stale("PR headRefOid changed")
        merged = []

        # merge_pr refuses a head that adds more than main's content to the reviewed head. Guard its final
        # command as well, so the head it merges is still the PR's head, up to date, and all its checks pass.
        def checked_run(cmd, **kw):
            kw["cwd"] = self.repo
            if cmd[:3] != ["gh", "pr", "merge"]:
                return subprocess.run(cmd, **kw)
            head = cmd[cmd.index("--match-head-commit") + 1]
            _, before = self.live(check_revisions=False)
            if before["headRefOid"] != head:
                raise merge_pr.Moved(f"PR head changed from {head} to {before['headRefOid']}")
            if before["mergeStateStatus"] in MOVED:
                raise merge_pr.Moved(f"main moved after {head} was clean: {before['mergeStateStatus']}")
            self.pr["headRefOid"] = head  # head_checks reads the job's head
            if ci_state(self.head_checks(before))[0] != "review":
                raise Stale("head checks changed after review")
            try:
                result = subprocess.run(cmd, **kw)
            except subprocess.CalledProcessError as exc:
                # Strict branch protection refuses a head that main moves past during the command.
                _, after = self.live(check_revisions=False)
                if (after["headRefOid"], after["baseRefOid"]) != (head, before["baseRefOid"]) or (
                        after["mergeStateStatus"] in MOVED):
                    raise merge_pr.Moved(f"main moved while GitHub merged {head}: {detail(exc)}") from exc
                raise
            merged.append(head)
            return result

        # Check both revisions so adding a table enables the gate immediately
        # and deleting an existing table requires the owner's attention.
        # Otherwise check a table that an update brings from main.
        table = wt / "rules.toml"
        has_rules = any(run(["git", "ls-tree", "--name-only", sha, "--", "rules.toml"],
                            cwd=wt).stdout.strip() for sha in (reviewed, start[1]))
        durations = [run_seconds(c) for c in self.checks if c["name"] == check]
        wait = max(self.merge_wait, CHECK_RUNS * max(durations, default=0))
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
                self.live(check_revisions=False)  # the owner can opt out or retarget the PR during the wait
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                _, current = self.live(check_revisions=False)
                if (current["headRefOid"], current["baseRefOid"]) == start and (
                        current["mergeStateStatus"] not in MOVED):
                    raise
                raise MainMoved(f"main moved; {check} on {current['headRefOid']} and a clean merge state "
                                f"took longer than {wait:.0f} s") from exc
            except merge_pr.Unreviewed as exc:
                self.approved = ""
                raise Stale(str(exc)) from exc  # the next poll reviews the new head
            except merge_pr.CheckFailed as exc:
                raise Stale(str(exc)) from exc  # the next poll fixes the new head
            except merge_pr.RulesRefused as exc:
                _, current = self.live(check_revisions=False)
                if current["headRefOid"] != exc.head:  # the next poll reviews the replacement
                    raise Stale(f"{exc}; the PR head is now {current['headRefOid']}") from exc
                self.label("pr", "needs-owner")
                self.record("needs-owner", str(exc))
                return
        self.record("merge", f"approved {reviewed}, merged {merged[-1]}")
