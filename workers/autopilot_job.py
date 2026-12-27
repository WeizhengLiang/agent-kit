"""One queue item: its fields, revalidation, labels, and dispatch to its CI, review, merge and fix steps."""
from __future__ import annotations

import json
import math
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from autopilot_ci import CiSteps, ci_state
from autopilot_fix import FixSteps
from autopilot_github import (ERRORS, ISSUE_FIELDS, NETWORK, PR_FIELDS, Network, Stale, audit, change_before,
                              failed_call, gh, network_failure, refs, repeatable, require_homes, run, tags,
                              unanswered, within)
import autopilot_merge
from autopilot_merge import MERGE_WAIT_S, MergeStep, succeeded
from autopilot_review import ReviewStep
import merge_pr
import new_hub
from new_hub import FIX_LABELS, INVALID_REVIEW_LABELS, LIST_LIMIT, detail
import review_grade
import run_workers as launcher


def clone_main(repo, wt, engines, git=("git",), *, origin=None):
    """Clone origin's main into wt, with main checked out and no files yet, for a review and the engines' runs in it.

    A private clone gives the reviewer a local main at main's tip, independent of the owner's checkout and any worktree
    already using the reviewed branch. A later fetch reads the clone's settings while main is checked out, so an
    includeIf "onbranch:main" can name a store that the review's and the fix's checks, on the reviewed branch, do not
    see. So each engine checks the clone now. git is the command that runs Git: review_eval.py's turns hooks off.
    origin is origin's URL, which review_eval.py reads and checks once for all its clones. Without it, clone_main reads
    the URL in repo.
    """
    if origin is None:
        origin = run([*git, "remote", "get-url", "origin"], cwd=repo).stdout.strip()
    run([*git, "clone", "--quiet", "--no-checkout", "--reference-if-able", repo,
         "--single-branch", "--branch", "main", "--", origin, str(wt)], cwd=repo)
    for engine in dict.fromkeys(engines):
        launcher.ENGINES[engine].folder_ready(wt)


@contextmanager
def merge_waits_for_the_network():
    """Have a merge run its reads and fetches through run(), which waits for the network and notes its failures.

    merge_pr, its cleanup of the finished worktree and the merge step call subprocess.run themselves, once, and other
    tools share the first two. A caller's time limit, such as what is left of the merge wait, bounds the waits. The
    merge command still runs once, behind the merge step's guard. Its error, which it leaves to the item's output, is
    kept as well, so that a network failure can be told from a refusal."""
    def kept(cmd, *, check=False, text=False, timeout=None, **kw):
        if list(cmd[:3]) == ["gh", "pr", "merge"]:
            result = subprocess.run(cmd, check=check, text=True, timeout=timeout, stderr=subprocess.PIPE, **kw)
            NETWORK.get().heard(cmd)
            print(result.stderr, end="", file=sys.stderr, flush=True)
            return result
        if not repeatable(cmd):
            return subprocess.run(cmd, check=check, text=text, timeout=timeout, **kw)
        for output in ("capture_output", "stdout", "stderr"):  # run() captures both
            kw.pop(output, None)
        try:
            with within(math.inf if timeout is None else timeout):
                result = run(cmd, **kw)
        except subprocess.CalledProcessError as exc:
            if check:
                raise
            result = subprocess.CompletedProcess(exc.cmd, exc.returncode, exc.stdout, exc.stderr)
        if not text:
            result.stdout, result.stderr = ((output or "").encode() for output in (result.stdout, result.stderr))
        return result

    merge = merge_pr.merge_pr

    def merged(*args, **options):
        try:
            return merge(*args, **options)
        except merge_pr.RulesRefused as exc:
            if unanswered(exc.__cause__):  # the rules judged nothing, so the PR does not go to its owner
                raise exc.__cause__
            raise
    modules = (autopilot_merge, merge_pr, new_hub)  # new_hub runs the commands of cleanup_worktrees
    calls = SimpleNamespace(**{**vars(subprocess), "run": kept})
    try:
        merge_pr.merge_pr = merged
        for module in modules:
            module.subprocess = calls
        yield
    finally:
        merge_pr.merge_pr = merge
        for module in modules:
            module.subprocess = subprocess


@dataclass
class Job(CiSteps, ReviewStep, MergeStep, FixSteps):
    repo: str
    remote: str
    repo_url: str
    reviewer: str
    log: str
    issue: dict
    action: str
    pr: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    start: str = ""
    engine: str = ""  # the queue always sets it
    merge_wait: float = MERGE_WAIT_S
    required_check: str = ""  # hub.toml's; the queue sets it for PRs
    approved: str = ""  # the approved head. Its approval covers a later head that adds only main's content.
    rereview: bool = False  # an approval did not cover the head, so its review waits for the required check to pass
    main: str = ""  # main's tip, read from origin before the job prepared its checkout. It must stay there.
    pinned: str = ""  # the only head that a merge publishes while GitHub shows an older base than main
    kept: str = ""  # the file that the review row named, which the review fills with a valid verdict
    # The head and the findings of a review that requests changes. The queue sets it if the network stopped an earlier
    # item after that review.
    verdict: dict = field(default_factory=dict)

    @property
    def item(self):
        return f"pr#{self.pr['number']}" if self.pr else f"issue#{self.issue['number']}"

    def record(self, action, reason, evidence=None):
        unkept = None
        if action == "review" and self.pr and self.log and not evidence:
            # Each review of this head gets a file of its own, so the row's evidence stays its verdict. The checkout
            # stops the job if the head moved. Without the file, the review still goes on.
            try:
                self.kept = str(review_grade.reserve(
                    Path(self.log).parent, self.pr["number"], self.pr["headRefOid"]))
                evidence = self.named(self.kept)
            except (OSError, ValueError) as exc:
                self.kept, unkept = "", exc
        audit(self.log, self.item, action, reason, evidence or (self.pr or self.issue)["url"])
        if unkept:
            self.unkept("reserving a file for the verdict", unkept, Path(self.log).parent / review_grade.REVIEWS)

    def named(self, path):
        """The name that a row gives a path in the logs folder. audit() collapses each run of whitespace in a field, so
        a path that it would change is named relative to the logs folder, which holds the audit log."""
        text = str(path)
        if " ".join(text.split()) == text:
            return text
        return str(Path(path).relative_to(Path(self.log).parent))

    def unkept(self, step, exc, evidence):
        self.record("failure", f"{step} failed, so review_grade.py cannot grade this review: {detail(exc)}",
                    self.named(evidence))

    def live(self, *, escalating=False, check_revisions=True, check_main=True, first=False):
        n = self.issue["number"]
        issue = gh(self.repo, "issue", "view", str(n), "--repo", self.remote, "--json", ISSUE_FIELDS)
        if issue["state"] != "OPEN" or "autopilot" not in tags(issue) or (
                "needs-owner" in tags(issue) and not escalating) or issue["body"] != self.issue["body"]:
            raise Stale("issue closed, paused or edited")
        if self.pr:
            current = gh(self.repo, "pr", "view", str(self.pr["number"]), "--repo", self.remote,
                         "--json", PR_FIELDS)
            fields = ("state", "headRefName", "baseRefName", "isCrossRepository",
                      "isDraft", "closingIssuesReferences")
            if check_revisions:
                # Once the job read main's tip, origin tells whether main moved. GitHub can show an old base for
                # hours, and then show main's tip although main stayed put. The job's first check still compares the
                # base with the queue's read, as GitHub can show a move of main from before the job read its tip.
                fields += ("headRefOid", "baseRefOid") if first or not self.main else ("headRefOid",)
            for key in fields:
                if current[key] != self.pr[key]:
                    raise Stale(f"PR {key} changed")
            if self.pinned and current["headRefOid"] != self.pinned:
                raise Stale(f"PR head moved from {self.pinned} to {current['headRefOid']} while GitHub shows an "
                            "older base than main; the next poll compares it with main's tip")
            if check_revisions and check_main and self.main and (tip := self.origin_main()) != self.main:
                raise Stale(f"main moved from {self.main} to {tip}")
            if "needs-owner" in tags(current) and not escalating:
                raise Stale("PR has needs-owner")
            if self.rereview and self.action == "review" and check_revisions:
                # A head that an approval did not cover is reviewed only once its required check passed. The checks
                # can start again before the review, which calls live() once it has a reviewer slot.
                checks = self.head_checks(current)
                if ci_state(checks)[0] != "review" or not succeeded(checks, self.required_check):
                    raise Stale(f"the next poll reviews {current['headRefOid']} once its checks pass, "
                                f"{self.required_check} included")
                self.checks = checks
            return issue, current
        prs = gh(self.repo, "pr", "list", "--repo", self.remote, "--state", "open",
                 "--limit", LIST_LIMIT, "--json", "closingIssuesReferences")
        if any(n in refs(p, self.repo_url) for p in prs):
            raise Stale("an open PR already closes this issue")

    def label(self, kind, name, *, homes_ready=False):
        if not homes_ready:  # a caller that revalidates after these checks, which can take minutes, runs them first
            require_homes(self.engine, self.reviewer)
        item = self.pr if kind == "pr" else self.issue
        run(["gh", kind, "edit", str(item["number"]), "--repo", self.remote, "--add-label", name],
            cwd=self.repo)
        self.record("label", f"{kind}#{item['number']} {name}")

    def unlabel(self, name):
        """Take a label off the PR. Unlike adding one, this spends nothing, so it needs no ready home."""
        n = self.pr["number"]
        run(["gh", "pr", "edit", str(n), "--repo", self.remote, "--remove-label", name], cwd=self.repo)
        self.record("unlabel", f"pr#{n} {name}")

    def origin_main(self):
        """Read main's tip from origin. If that runs out of time, the next poll reads it again."""
        try:
            return self.main_tip()
        except subprocess.TimeoutExpired as exc:
            raise Stale(f"reading main's tip ran out of time: {detail(exc)}") from exc

    def checkout(self, wt):
        """Check out the PR head in a clone of main. Main must still be at the tip that the job read before it
        prepared the checkout: a move of main, such as one that makes the PR conflict, can change the action."""
        branch = self.pr["headRefName"]
        clone_main(self.repo, wt, (self.reviewer, self.engine))
        run(["git", "fetch", "--quiet", "origin", f"refs/pull/{self.pr['number']}/head"], cwd=wt)
        head, main = run(["git", "rev-parse", "FETCH_HEAD", "main"], cwd=wt).stdout.splitlines()
        if head != self.pr["headRefOid"]:
            raise Stale("branch moved before checkout")
        if main != self.main:
            raise Stale(f"main moved from {self.main} to {main} before checkout")
        # GitHub can show an old base for hours after main moved, as for a conflicting PR. Ask origin.
        if (tip := self.origin_main()) != main:
            raise Stale(f"main moved from {main} to {tip} during checkout")
        run(["git", "checkout", "--quiet", "-b", branch, head], cwd=wt)

    def approval_covers(self, wt, head):
        """Fetch what the comparison needs before it starts. It takes any failure of its own fetch for a head that the
        approval does not cover, so a network failure there would drop the approval and pay for another review. A fetch
        that origin refuses, for example as a force push removed the approved commit, still means such a head."""
        if head != self.approved:
            missing = [sha for sha in (self.approved, head, self.origin_main())
                       if run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=wt, check=False).returncode]
            try:
                if missing:
                    run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", *missing], cwd=wt)
            except subprocess.CalledProcessError as exc:
                if network_failure(exc):
                    raise
                self.record("unreviewed", f"approval of {self.approved} does not cover {head}: cannot compare reviewed "
                                          f"head {self.approved} with {head}: {detail(exc)}")
                return False
        return super().approval_covers(wt, head)

    def merge(self, wt):
        """Merge the PR head, which is the approved head or one that perform() found the approval covers."""
        shown, head, approved = self.pr["baseRefOid"], self.pr["headRefOid"], self.approved
        # The merge step's rules gate also reads the table at the PR's base. GitHub can show a base from before main
        # added a table that the PR deletes, and that deletion would merge without the owner. So the gate reads the
        # main that the checkout verified.
        self.pr["baseRefOid"] = self.main
        if shown != self.main:
            # merge_pr compares a head other than the one it expects with the base that GitHub shows. Against an older
            # base, main's changes look unreviewed, and a head that drops one of them can look reviewed. So merge_pr
            # expects the head that this job checked against main's tip, and live() stops the job if the head moves.
            self.pinned = head
            if head != approved:
                self.record("covered", f"approval of {approved} covers {head} against main's tip {self.main}; "
                                       f"GitHub shows the older base {shown}")
                self.approved = head
        try:
            super().merge(wt)
        finally:
            self.pinned = ""
            # The queue keeps the review's approval, unless the merge step dropped it. Coverage is not transitive:
            # a covered head can match main in a file that the review changed, and so cover main's revert of it.
            if self.approved:
                self.approved = approved

    def escalate(self, rounds, *, check_main=True):
        issue, pr = self.live(escalating=True, check_revisions=rounds == FIX_LABELS, check_main=check_main)
        if rounds[-1] not in tags(pr):
            raise Stale(f"{rounds[-1]} label changed")
        if "needs-owner" not in tags(pr):
            self.label("pr", "needs-owner")
        if rounds == FIX_LABELS and "needs-owner" not in tags(issue):
            self.label("issue", "needs-owner")

    def record_attempt(self, rounds):
        # The label's checks of the worker homes can take minutes, so they run before the PR and main's tip are read
        # again. A move of main until the fix round has its label stops the round, as it can make the PR conflict.
        require_homes(self.engine, self.reviewer)
        # Invalid verdicts accrue to the PR even if a revision moved during review.
        _, current = self.live(check_revisions=rounds == FIX_LABELS)
        labels = tags(current)
        if rounds[-1] in labels:
            raise Stale(f"{rounds[-1]} already used")
        label = rounds[1] if rounds[0] in labels else rounds[0]
        self.label("pr", label, homes_ready=True)
        return label

    def pause_fork(self):
        self.label("pr", "needs-owner")
        self.record("needs-owner", "fork branch changes belong to its owner")

    def update_branch(self):
        """Have GitHub merge main into the PR branch. Return False if they conflict."""
        updated = run(["gh", "pr", "update-branch", str(self.pr["number"]), "--repo", self.remote],
                      cwd=self.repo, check=False)
        if not updated.returncode:
            if "up-to-date" not in updated.stdout:  # gh's note when the branch already contains main
                self.record("updated", "base merged by GitHub")
            return True
        _, current = self.live()
        if current["mergeable"] != "CONFLICTING" and current["mergeStateStatus"] != "DIRTY" and (
                "conflict" not in updated.stderr.lower()):
            raise RuntimeError(updated.stderr) from subprocess.CalledProcessError(
                updated.returncode, updated.args, updated.stdout, updated.stderr)
        return False

    def requested_changes(self):
        return "Review requested changes:\n" + json.dumps(self.verdict["findings"], ensure_ascii=False)

    def perform(self, scratch):
        if self.action == "needs-owner":
            self.escalate(INVALID_REVIEW_LABELS if INVALID_REVIEW_LABELS[-1] in tags(self.pr) else FIX_LABELS)
            return
        if self.action in {"update", "fix", "review", "merge"}:
            # Read main's tip before the first check of the PR, which reads it again. A move of main, such as one that
            # makes the PR conflict, can change the action that the queue chose, so it stops the job until a fix round
            # takes its label.
            self.main = self.origin_main()
        self.live(first=True)
        if self.action == "launch":
            self.launch()
            return
        if self.pr["isCrossRepository"] and self.action in {"fork-owner", "update", "fix"}:
            self.pause_fork()
            return
        details = ""
        if self.action == "update":
            if self.update_branch():
                return
            details = ("Resolve the merge conflicts with origin/main. Stage each resolution "
                       "with git add or git rm and leave the merge uncommitted.")
            if self.verdict:  # the network stopped an earlier item after its review of this head
                details += "\n" + self.requested_changes()
        if self.action == "fix":
            details += self.failure_logs()
            if self.verdict:
                details += self.requested_changes()
        wt = scratch / "worktree"
        self.checkout(wt)
        (scratch / "gh").mkdir()
        if self.action == "merge":  # the queue kept an approval of an earlier head
            if self.approval_covers(wt, self.pr["headRefOid"]):
                self.merge(wt)
                return
            # Without the approval, the queue updates the branch and waits for its required check before a review.
            # live() reads the checks again: they can start again during the checkout and comparison.
            self.approved, self.rereview, self.action = "", True, "review"
            _, current = self.live()
            if current["mergeStateStatus"] == "BEHIND":
                raise Stale("the next poll updates the head and reviews the update once its checks pass")
            self.record("review", "the kept approval does not cover the head")  # the queue's row named a merge
        if self.action == "review":
            verdict = self.review(wt, scratch)
            self.rereview = False
            if verdict["verdict"] == "approve":  # the merge step revalidates, allowing for main moving
                self.approved = self.pr["headRefOid"]
                self.merge(wt)
                return
            self.verdict = {"head": self.pr["headRefOid"], "findings": verdict["findings"]}
            self.live()
            if self.pr["isCrossRepository"]:
                self.pause_fork()
                return
            details = self.requested_changes()
            self.record("fix", details)
        self.fix(wt, scratch, details, conflict=self.action == "update")


def worker(job, scratch):
    # The verdict for the PR's next item: the one from an earlier item, or this item's own if the network stops it. The
    # queue drops it once the head or the issue changes. A failure drops it at once, so the head is reviewed again.
    verdict, lost = job.verdict, False
    # A launch that gives up leaves a worktree, which keeps the queue from launching its issue again. So it waits.
    network = Network(partial(job.record, "network"), item=True, patient=job.action == "launch")
    token = NETWORK.set(network)
    try:
        with merge_waits_for_the_network():
            job.perform(scratch)
    except launcher.HomeNotReady as exc:
        # The coordinator must stop even if the home is repaired before its next poll.
        (scratch / "home-refusal").write_text(str(exc), encoding="utf-8")
        job.record("stop", str(exc))
        return 1
    except Stale as exc:
        lost = isinstance(exc.__cause__, subprocess.TimeoutExpired)  # origin did not answer in time
        if unanswered(exc.__cause__):
            network.note(exc.__cause__)
        verdict = job.verdict if lost else verdict
        job.record("skip", str(exc))
    except ERRORS as exc:
        lost, call = network_failure(exc), failed_call(exc)
        # Origin can refuse a push and then not answer. That is a failure, but the review still holds for its head.
        verdict = job.verdict if unanswered(call) else {}
        if unanswered(call):
            network.note(call)  # run() sees neither the merge command nor an error that its caller reads itself
        reason = f"{exc} {getattr(exc, 'stderr', '') or ''}"
        if lost and isinstance(change_before(call), subprocess.TimeoutExpired):
            # Git can have published the commit, so the owner sees a failure. The queue does not count it.
            job.record("failure", f"network: nothing tells whether origin has the pushed commit: {reason}")
        else:
            job.record("network" if lost else "failure", reason)
        return 1
    finally:
        NETWORK.reset(token)
        # The queue counts no failure for an item that the network ended, and stops once an outage lasts too long. It
        # can read the report of an item that was killed, so the report appears as a whole.
        partial_report = scratch / "network.part"
        partial_report.write_text(network.report(lost), encoding="utf-8")
        partial_report.replace(scratch / "network")
        if job.approved:  # the queue keeps it for the PR's next item
            (scratch / "approval").write_text(job.approved, encoding="utf-8")
        if verdict:
            (scratch / "verdict").write_text(json.dumps(verdict), encoding="utf-8")
        # Last, as the queue reads the PR's state only from an item that wrote it. "1" if the PR's next review waits
        # for its required check.
        if job.pr:
            (scratch / "rereview").write_text(str(int(job.rereview)), encoding="utf-8")
    return 0
