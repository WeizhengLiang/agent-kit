"""One queue item: its fields, revalidation, labels, and dispatch to its CI, review, merge and fix steps."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from autopilot_ci import CiSteps
from autopilot_fix import FixSteps
from autopilot_github import ERRORS, ISSUE_FIELDS, PR_FIELDS, Stale, audit, gh, refs, require_homes, run, tags
from autopilot_merge import MERGE_WAIT_S, MergeStep
from autopilot_review import ReviewStep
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
    main: str = ""  # main's tip in the job's clone
    kept: str = ""  # the file that the review row named, which the review fills with a valid verdict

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

    def live(self, *, escalating=False, check_revisions=True):
        n = self.issue["number"]
        issue = gh(self.repo, "issue", "view", str(n), "--repo", self.remote, "--json", ISSUE_FIELDS)
        if issue["state"] != "OPEN" or "autopilot" not in tags(issue) or (
                "needs-owner" in tags(issue) and not escalating) or issue["body"] != self.issue["body"]:
            raise Stale("issue closed, paused or edited")
        if self.pr:
            current = gh(self.repo, "pr", "view", str(self.pr["number"]), "--repo", self.remote,
                         "--json", PR_FIELDS)
            if current["isCrossRepository"]:
                raise Stale("PR comes from a fork")
            fields = ("state", "headRefName", "baseRefName", "isDraft", "closingIssuesReferences")
            if check_revisions:
                fields += ("headRefOid",)
            for key in fields:
                if current[key] != self.pr[key]:
                    raise Stale(f"PR {key} changed")
            if "needs-owner" in tags(current) and not escalating:
                raise Stale("PR has needs-owner")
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

    def checkout(self, wt):
        """Check out the PR head in a clone of main, whose main the job uses even if origin's moves later."""
        branch = self.pr["headRefName"]
        clone_main(self.repo, wt, (self.reviewer, self.engine))
        run(["git", "fetch", "--quiet", "origin", f"refs/pull/{self.pr['number']}/head"], cwd=wt)
        head, self.main = run(["git", "rev-parse", "FETCH_HEAD", "main"], cwd=wt).stdout.splitlines()
        if head != self.pr["headRefOid"]:
            raise Stale("branch moved before checkout")
        run(["git", "checkout", "--quiet", "-b", branch, head], cwd=wt)

    def escalate(self, rounds):
        issue, pr = self.live(escalating=True, check_revisions=rounds == FIX_LABELS)
        if rounds[-1] not in tags(pr):
            raise Stale(f"{rounds[-1]} label changed")
        if "needs-owner" not in tags(pr):
            self.label("pr", "needs-owner")
        if rounds == FIX_LABELS and "needs-owner" not in tags(issue):
            self.label("issue", "needs-owner")

    def record_attempt(self, rounds):
        # The label's checks of the worker homes can take minutes, so they run before the PR is read again.
        require_homes(self.engine, self.reviewer)
        # Invalid verdicts accrue to the PR even if a revision moved during review.
        _, current = self.live(check_revisions=rounds == FIX_LABELS)
        labels = tags(current)
        if rounds[-1] in labels:
            raise Stale(f"{rounds[-1]} already used")
        label = rounds[1] if rounds[0] in labels else rounds[0]
        self.label("pr", label, homes_ready=True)
        return label

    def update_branch(self):
        """Have GitHub merge main into the PR branch. Return "updated", "current" if the branch already contains main,
        or "" if they conflict."""
        updated = run(["gh", "pr", "update-branch", str(self.pr["number"]), "--repo", self.remote],
                      cwd=self.repo, check=False)
        if not updated.returncode:
            if "up-to-date" in updated.stdout:  # gh's note when the branch already contains main
                return "current"
            self.record("updated", "base merged by GitHub")
            return "updated"
        _, current = self.live()
        if current["mergeable"] != "CONFLICTING" and current["mergeStateStatus"] != "DIRTY" and (
                "conflict" not in updated.stderr.lower()):
            raise RuntimeError(updated.stderr)
        return ""

    def perform(self, scratch):
        if self.action == "needs-owner":
            self.escalate(INVALID_REVIEW_LABELS if INVALID_REVIEW_LABELS[-1] in tags(self.pr) else FIX_LABELS)
            return
        self.live()
        if self.action == "launch":
            self.launch()
            return
        details = ""
        if self.action == "update":
            if updated := self.update_branch():
                if updated == "current":
                    (scratch / "current").touch()  # the queue then decides by the head's checks
                return
            details = ("Resolve the merge conflicts with origin/main. Stage each resolution "
                       "with git add or git rm and leave the merge uncommitted.")
        if self.action == "fix":
            details += self.failure_logs()
        wt = scratch / "worktree"
        self.checkout(wt)
        (scratch / "gh").mkdir()
        if self.action == "merge":  # the queue kept an approval of this head or an earlier one
            self.merge(wt)
            return
        if self.action == "review":
            verdict = self.review(wt, scratch)
            if verdict["verdict"] == "approve":  # the merge step revalidates
                self.approved = self.pr["headRefOid"]
                self.merge(wt)
                return
            self.live()
            details = "Review requested changes:\n" + json.dumps(verdict["findings"], ensure_ascii=False)
            self.record("fix", details)
        self.fix(wt, scratch, details, conflict=self.action == "update")


def worker(job, scratch):
    try:
        job.perform(scratch)
    except launcher.HomeNotReady as exc:
        # The coordinator must stop even if the home is repaired before its next poll.
        (scratch / "home-refusal").write_text(str(exc), encoding="utf-8")
        job.record("stop", str(exc))
        return 1
    except Stale as exc:
        job.record("skip", str(exc))
    except ERRORS as exc:
        job.record("failure", f"{exc} {getattr(exc, 'stderr', '') or ''}")
        return 1
    finally:
        if job.pr:  # the queue keeps the approval, or "" for none, for the PR's next item
            (scratch / "approval").write_text(job.approved, encoding="utf-8")
    return 0
