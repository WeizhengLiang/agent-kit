"""Merge an approved PR with merge_pr. Keep the branch up to date while main moves, and merge a head other than
the reviewed one only if it adds main's content and nothing else."""
import subprocess
import traceback
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import Stale, remaining, require_homes, run
from new_hub import detail
import merge_pr


MERGE_WAIT_S = 900
CHECK_RUNS = 3  # each update for a move of main runs the checks again
SETTLE_S = 10  # GitHub can take seconds to show the head that an update made
MOVED = {"BEHIND", "DIRTY"}  # merge states of a head that main moved past, or into a conflict with
TIMEOUTS = (TimeoutError, subprocess.TimeoutExpired)


class MainMoved(Stale):
    """Main moved, and no up-to-date head could merge within the merge wait. The queue keeps the approval,
    so a later poll merges an update of the approved head without a second review."""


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


def comparison_timed_out(exc):
    """Report whether exc stopped a comparison of a PR head with the approved head for lack of time.

    The comparison reports the end of its time limit as a RuntimeError."""
    if not isinstance(exc, TIMEOUTS) and not isinstance(exc.__cause__, TIMEOUTS):
        return False
    compare = merge_pr.unreviewed_files.__code__
    return any(frame.f_code is compare for frame, _ in traceback.walk_tb(exc.__traceback__))


class MergeStep:
    def main_tip(self):
        """Read main's tip from origin. GitHub can show a move of main late in a PR's base and merge state."""
        return self.branch_tip("main")

    def branch_tip(self, branch):
        """Read branch's tip from origin, which a push updates before GitHub shows it."""
        tip = run(["git", "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}"], cwd=self.repo).stdout
        return tip.split()[0]

    def contains(self, wt, head, tip):
        """Report whether head has main's tip, fetching either commit that the clone lacks."""
        missing = [sha for sha in (head, tip)
                   if run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=wt, check=False).returncode]
        if missing:
            run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", *missing], cwd=wt)
        ancestry = run(["git", "merge-base", "--is-ancestor", tip, head], cwd=wt, check=False)
        if ancestry.returncode not in (0, 1):
            raise subprocess.CalledProcessError(ancestry.returncode, ancestry.args, ancestry.stdout, ancestry.stderr)
        return not ancestry.returncode

    def approval_covers(self, wt, head):
        """Report whether the kept approval covers head: head may add only main's content to it.

        Compare with main's tip. Against an older base that GitHub still shows, main's changes look unreviewed."""
        if head == self.approved:
            return True
        try:
            tip = self.main_tip()
            extra = list(map(merge_pr.shown, merge_pr.unreviewed_files(
                wt, self.approved, head, tip, lambda: min(60, remaining()))))
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            # Reading main's tip, or comparing with it, ran out of time. The next poll compares again.
            if isinstance(exc, subprocess.TimeoutExpired) or comparison_timed_out(exc):
                raise Stale(f"comparing {head} with approved {self.approved} ran out of time: "
                            f"{detail(exc)}") from exc
            extra = [str(exc)]  # for example, a force push removed the approved commit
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
                # Strict branch protection refuses a head that main moved past at any time since the update, which
                # on a fork can be before the review ended. GitHub can show that move late, even after it shows
                # main's new tip as the base, so ask Git whether the head has main's tip.
                _, after = self.live(check_revisions=False)
                if after["headRefOid"] != head or after["mergeStateStatus"] in MOVED or (
                        not self.contains(wt, head, self.main_tip())):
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
                moved = exc
            except merge_pr.Unreviewed as exc:
                # merge_pr compares with the base that GitHub shows. Check main's tip before a second review.
                _, current = self.live(check_revisions=False)
                head = current["headRefOid"]
                if not self.approval_covers(wt, head):
                    # A later poll reviews the new head once its required check passes.
                    self.approved, self.rereview = "", True
                    raise Stale(str(exc)) from exc
                # merge_pr refused before it read the checks. Leave a head whose required check ended without
                # success to the queue, which fixes a failed check and waits for the owner to rerun a skipped one.
                self.pr["headRefOid"] = head  # head_checks reads the job's head
                if ended := unsuccessful(self.head_checks(current), check):
                    raise Stale(f"{check} on {head} finished with {', '.join(ended)}") from exc
                self.record("moved", f"{exc}; against main's tip the approval covers {head}")
                moved = exc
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
            except (TimeoutError, subprocess.TimeoutExpired, RuntimeError) as exc:
                if comparison_timed_out(exc):  # the next poll compares again
                    raise Stale(f"comparing the PR head with approved {reviewed} ran out of time: "
                                f"{detail(exc)}") from exc
                if isinstance(exc, RuntimeError):
                    raise
                # A failure only if main stayed put and the head has main's tip. GitHub can show main's new tip as
                # the base of a head that lacks it, and keep that head BLOCKED or UNKNOWN rather than BEHIND, so ask
                # Git, as a refused merge does.
                _, current = self.live(check_revisions=False)
                head, base = current["headRefOid"], current["baseRefOid"]
                if (head, base) == start and current["mergeStateStatus"] not in MOVED and (
                        base == self.main_tip()) and self.contains(wt, head, base):
                    raise
                raise MainMoved(f"main moved; {check} on {head} and a clean merge state "
                                f"took longer than {wait:.0f} s") from exc
            if monotonic() + SETTLE_S >= deadline:
                raise MainMoved(f"main moved; no up-to-date head merged within {wait:.0f} s") from moved
            sleep(SETTLE_S)
            self.live(check_revisions=False)  # the owner can opt out or retarget the PR during the wait
        self.record("merge", f"approved {reviewed}, merged {merged[-1]}")
