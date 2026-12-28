"""Merge an approved PR with merge_pr. Keep the branch up to date while main moves, and merge a head other than
the reviewed one only if it adds main's content and nothing else."""
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import Stale, require_homes, run
from new_hub import detail
import merge_pr


MERGE_WAIT_S = 900
CHECK_RUNS = 3  # each update for a move of main runs the checks again
SETTLE_S = 10  # GitHub can take seconds to show the head that an update made
MOVED = {"BEHIND", "DIRTY"}  # merge states of a head that main moved past, or into a conflict with


def run_seconds(check):
    try:
        return (datetime.fromisoformat(check["completed_at"]) -
                datetime.fromisoformat(check["started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):  # a commit status, or a run without times
        return 0


def unsuccessful(checks, name):
    """List the conclusions other than success of check name's runs that ended. merge_pr refuses each of them."""
    return sorted({c["conclusion"] for c in checks if c["name"] == name and c["status"] == "completed"} - {"success"})


def succeeded(checks, name):
    """Report whether check name ran and each of its runs succeeded, as merge_pr requires."""
    runs = [c for c in checks if c["name"] == name]
    return bool(runs) and all(c["status"] == "completed" and c["conclusion"] == "success" for c in runs)


class MergeStep:
    def branch_tip(self, branch):
        """Read branch's tip from origin, which a push updates before GitHub shows it."""
        tip = run(["git", "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}"], cwd=self.repo).stdout
        return tip.split()[0]

    def merge(self, wt):
        reviewed, check = self.approved, self.required_check
        verified = self.pr["headRefOid"], self.main  # by the checkout
        # The branch updates below cover a move of main. A push since the queue read the PR needs a new review.
        _, current = self.live(check_revisions=False)
        if current["headRefOid"] != verified[0]:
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
            result = subprocess.run(cmd, **kw)
            merged.append(head)
            return result

        # Check both revisions so adding a table enables the gate immediately
        # and deleting an existing table requires the owner's attention.
        # Otherwise check a table that an update brings from main.
        table = wt / "rules.toml"
        has_rules = any(run(["git", "ls-tree", "--name-only", sha, "--", "rules.toml"],
                            cwd=wt).stdout.strip() for sha in verified)
        durations = [run_seconds(c) for c in self.checks if c["name"] == check]
        wait = max(self.merge_wait, CHECK_RUNS * max(durations, default=0))
        deadline = monotonic() + wait
        while True:
            start = current["headRefOid"], self.origin_main()
            # GitHub can report a clean state for a while after main moves. gh compares the branches itself.
            if not self.update_branch():
                raise Stale("branch conflicts with main")
            self.record("wait", f"up to {deadline - monotonic():.0f} s for {check} to pass on the PR head "
                                "and a clean merge state")
            try:
                merge_pr.merge_pr(self.remote, self.pr["number"], check, deadline - monotonic(),
                                  rules=table if has_rules else None, rules_if_present=None if has_rules else table,
                                  checkout=Path(self.repo), history=wt, run_gh=checked_run, expect_head=reviewed,
                                  expect_base="main")
                break
            except merge_pr.Unreviewed as exc:
                # A later poll reviews the new head once its required check passes.
                self.approved, self.rereview = "", True
                raise Stale(str(exc)) from exc
            except merge_pr.CheckFailed as exc:
                raise Stale(str(exc)) from exc  # the next poll fixes a failed check, or waits on a skipped one
            except merge_pr.RulesRefused as exc:
                # The label's checks of the worker homes can take minutes, so they run before the PR and main's tip
                # are read again.
                require_homes(self.engine, self.reviewer)
                _, current = self.live(check_revisions=False)
                if current["headRefOid"] != exc.head:  # the next poll reviews the replacement
                    raise Stale(f"{exc}; the PR head is now {current['headRefOid']}") from exc
                # Main's new tip can bring what the rules miss, such as an enforcer. GitHub can show the move late.
                if (tip := self.origin_main()) != self.main:
                    raise Stale(f"{exc}; main moved from {self.main} to {tip}, so the next poll updates the "
                                "branch") from exc
                self.label("pr", "needs-owner", homes_ready=True)
                self.record("needs-owner", str(exc))
                return
            except (merge_pr.Moved, TimeoutError, subprocess.SubprocessError) as exc:
                if isinstance(exc, subprocess.CalledProcessError) and exc.cmd[:3] != ["gh", "pr", "merge"]:
                    raise  # a failed read, which is neither the end of the wait nor a refused merge
                moved = exc
            _, current = self.live(check_revisions=False)
            changed = (current["headRefOid"], self.origin_main()) != start
            over = monotonic() + SETTLE_S >= deadline
            # Nothing moved since this pass began, so the step fails. GitHub can show BEHIND or DIRTY late, so such a
            # state gets another pass while the wait lasts.
            if not changed and (over or not isinstance(moved, merge_pr.Moved)):
                raise moved
            self.record("moved", detail(moved))
            if over:
                raise Stale(f"the PR head or main moved; no up-to-date head merged within {wait:.0f} s") from moved
            sleep(SETTLE_S)
            _, current = self.live(check_revisions=False)  # the owner can opt out or retarget the PR during the wait
        self.record("merge", f"approved {reviewed}, merged {merged[-1]}")
