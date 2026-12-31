#!/usr/bin/env python3
"""Poll one repository's approved queue. Each item runs in its own short-lived process."""

import argparse
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import ExitStack, suppress
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import (DEADLINE, ERRORS, ISSUE_FIELDS, PR_FIELDS, approved, audit, blockers, gh, refs,
                              remaining, require_homes, run, tags)
from autopilot_job import Job, worker
from autopilot_merge import MERGE_WAIT_S
from autopilot_review import sort_comments
import issue_check
from new_hub import (FIX_LABELS, INVALID_REVIEW_LABELS, KIT, LIST_LIMIT, current_hub, detail, needs_codex_home,
                     owned_repo, read_hub, worktree_root)
import run_workers as launcher

DEFAULT_REVIEWER = "codex"  # unless the machine builds with Claude only


def default_reviewer():
    """The reviewer of a run without --reviewer, which kit_map.py shows too. Only the answers that /agent-kit:setup
    saved can say that a machine builds with Claude only: a machine without them keeps DEFAULT_REVIEWER."""
    answers = KIT.parent / "setup.json"
    try:
        return "claude" if answers.is_file() and not needs_codex_home() else DEFAULT_REVIEWER
    except ERRORS as exc:
        raise ValueError(f"cannot read {answers}: {detail(exc)}") from exc


def reserved(n, body):
    """The paths that issue n's work can change: its Allowed paths, or every path if it names no readable ones."""
    try:
        paths = launcher._allowed_paths(body)
    except ValueError:
        paths = []
    return [(n, path) for path in paths or ["**"]]


def start_job(job, scratch):
    detail = scratch.parent / f"{Path(job.log).stem}-{job.item}-{scratch.name}.log"
    with detail.open("x", encoding="utf-8") as out:
        proc = subprocess.Popen([sys.executable, __file__, "--work-item", str(scratch)],
                                stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)
    try:
        with proc.stdin:
            json.dump(asdict(job), proc.stdin)
    except BaseException:
        stop_job(proc)
        raise
    job.record("started", job.action, detail)
    return proc


def stop_job(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


class Queue:
    def __init__(self, args, log, start):
        self.repo = str(args.repo.resolve())
        self.args, self.log, self.start = args, log, start
        self.running = {}
        self.approvals = {}  # PR number: approved head or "", issue number and issue body at the review
        self.failures = 0
        self.identity = None
        self.labels_ready = False

    def record(self, action, reason):
        audit(self.log, "queue", action, reason, self.log or self.repo)

    def collect(self):
        finished = False
        for n, (job, proc, scratch) in list(self.running.items()):
            result = proc.poll()
            if result is not None:
                finished = True
                refusal = Path(scratch.name) / "home-refusal"
                if result and refusal.is_file():
                    raise launcher.HomeNotReady(refusal.read_text(encoding="utf-8"))
                approval = Path(scratch.name) / "approval"
                if approval.is_file():  # an item that ended before it reported leaves the PR's approval as it was
                    self.approvals[job.pr["number"]] = (approval.read_text(encoding="utf-8"), job.issue["number"],
                                                        job.issue["body"])
                scratch.cleanup()
                del self.running[n]
                self.failures = self.failures + 1 if result else 0
                if self.failures >= 3:
                    break
        return finished

    def stop(self):
        for _, proc, scratch in self.running.values():
            stop_job(proc)
            scratch.cleanup()

    def tick(self):
        if not self.identity:
            identity = gh(self.repo, "repo", "view", self.args.remote, "--json", "nameWithOwner,url")
            if identity["nameWithOwner"].casefold() != self.args.remote.casefold():
                raise ValueError(f"GitHub repository differs from {self.args.remote}")
            self.identity = identity
        remote, url = self.identity["nameWithOwner"], self.identity["url"]
        if not self.labels_ready:
            existing = {l["name"] for l in gh(self.repo, "label", "list", "--repo", remote,
                                              "--limit", LIST_LIMIT, "--json", "name")}
            for name in ("autopilot", "needs-owner", *FIX_LABELS, *INVALID_REVIEW_LABELS):
                if name not in existing:
                    self.record("create-label", name)
                    if not self.args.dry_run:
                        run(["gh", "label", "create", name, "--repo", remote], cwd=self.repo)
            self.labels_ready = True

        def listed(kind, fields):
            return gh(self.repo, kind, "list", "--repo", remote, "--state", "open",
                      "--limit", LIST_LIMIT, "--json", fields)

        issues = {i["number"]: i for i in listed("issue", ISSUE_FIELDS)}
        prs = listed("pr", PR_FIELDS)
        linked = {n for p in prs if not p["isCrossRepository"] for n in refs(p, url)}
        forks = {n: p["number"] for p in prs if p["isCrossRepository"] for n in refs(p, url)}  # they reserve no paths
        worktrees = run(["git", "worktree", "list", "--porcelain"], cwd=self.repo).stdout
        folders = {int(n): (path, branch) for path, branch, n in  # git lists a worktree's HEAD, then its branch
                   re.findall(r"(?m)^worktree (.+)\n(?:HEAD \S+\n)?branch refs/heads/((\d+)-.*)", worktrees)
                   if Path(path).parent == worktree_root(Path(self.repo))}  # any other worktree is not a launch's
        busy = self.running.keys() | issue_check.running_issues(remote)  # the issues that take a worker slot
        # What a launch must not overlap: the paths of issues with a running step, an open PR or a launch worktree, also
        # of a closed one, which the open issues omit. One that GitHub cannot show has no body and reserves every path.
        # A running step also keeps the paths it started with if the owner closes or edits its issue meanwhile.
        scopes = {(n, issues[n]["body"] if n in issues else issue_check.issue_body(remote, n) or "")
                  for n in busy | linked | folders.keys()}
        scopes |= {(n, job.issue["body"]) for n, (job, _, _) in self.running.items()}
        taken = [path for n, body in sorted(scopes) for path in reserved(n, body)]
        active = bool(self.running)
        start_point = ""

        def schedule(job, reason):
            nonlocal active, start_point
            n, body = job.issue["number"], job.issue["body"]
            launch = job.action == "launch"
            full = n in busy or len(busy) >= self.args.max_workers
            active = active or full  # the run goes on until a slot is free
            try:
                if job.action != "needs-owner":  # a handoff to the owner changes no paths
                    # Each step needs usable Allowed paths. Only a launch of a worker checks for overlaps with other
                    # issues, also when no slot is free, so its row names the other issue.
                    launcher._check_paths(n, body, [t for t in taken if launch and not job.finished and t[0] != n])
            except ValueError as exc:
                job.record("skip", str(exc))
                return
            active = True
            if full:
                job.record("wait", "worker active or at capacity")
                return
            job.record(job.action, reason)
            busy.add(n)
            if launch:
                taken.extend(reserved(n, body))
            if self.args.dry_run:
                return
            if launch:
                if not start_point:
                    run(["git", "fetch", "-q", "origin", "main"], cwd=self.repo)
                    start_point = run(["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                                      cwd=self.repo).stdout.strip()
                job.start = start_point
            remaining()
            scratch = tempfile.TemporaryDirectory(dir=Path(self.log).parent, prefix="item-",
                                                  ignore_cleanup_errors=True)  # the Finder can write .DS_Store into it
            try:
                proc = self.start(job, Path(scratch.name))
            except BaseException:
                scratch.cleanup()
                raise
            self.running[n] = job, proc, scratch

        stepping = {job.pr["number"] for job, _, _ in self.running.values() if job.pr}
        handoffs = []  # they take a worker slot only after the PRs' own steps
        for pr in sorted(prs, key=lambda p: p["number"]):
            if pr["isCrossRepository"]:
                audit(self.log, f"pr#{pr['number']}", "skip", "PR comes from a fork; the owner reviews and merges it",
                      pr["url"])
                continue
            numbers = refs(pr, url)
            fixes_exhausted = FIX_LABELS[-1] in tags(pr)
            reviews_exhausted = INVALID_REVIEW_LABELS[-1] in tags(pr)
            candidates = [issues[n] for n in numbers if n in issues and "autopilot" in tags(issues[n])]
            if not candidates:
                continue
            job = Job(self.repo, remote, url, self.args.reviewer, self.log, candidates[0], "", pr,
                      engine=self.args.engine, merge_wait=self.args.merge_wait, required_check=self.args.check)
            paused = ["needs-owner" in tags(item) for item in (job.issue, pr)]
            if any(paused) and (not fixes_exhausted or reviews_exhausted or all(paused)):
                job.record("skip", "issue or PR has needs-owner")
                continue
            if len(pr["closingIssuesReferences"]) != 1:
                job.record("skip", "PR closes multiple issues with separate scopes")
                continue
            if pr["baseRefName"] != "main" or pr["headRefName"] == "main" or pr["headRefName"].startswith("-"):
                job.record("skip", f"unsupported branch {pr['headRefName']} into {pr['baseRefName']}")
                continue
            if pr["number"] in stepping:
                continue  # its step runs
            kept = self.approvals.get(pr["number"])
            if kept and kept[1:] != (job.issue["number"], job.issue["body"]):
                del self.approvals[pr["number"]]  # the review judged another scope
            elif kept:
                job.approved = kept[0]
            # The merge step updates a branch that main moved past. It merges without a second review
            # if the update brought only main's content.
            resume = job.approved and not pr["isDraft"]
            behind = pr["mergeStateStatus"] == "BEHIND"
            if reviews_exhausted:
                job.action, reason = "needs-owner", "two invalid reviews"
            elif any(paused):
                job.action, reason = "needs-owner", "two fix rounds used"
            elif pr["mergeStateStatus"] == "DIRTY" or pr["mergeable"] == "CONFLICTING" or (behind and not resume):
                job.action, reason = "update", "behind or conflicting with main"
            else:
                job.checks = job.head_checks(pr)
                job.action, reason = ci_state(job.checks, job.required_check)
                # An update of an approved head that is behind runs its checks again. GitHub can show BEHIND for a
                # while after the head got main's tip, so ask GitHub's comparison of the branches, as gh pr
                # update-branch does. The owner's checkout can lack the head, or have a shallow history.
                if behind and job.action != "review":
                    try:
                        behind = gh(self.repo, "api", f"repos/{remote}/compare/main...{pr['headRefOid']}",
                                    "--jq", ".behind_by") != 0
                    except ERRORS as exc:  # a later poll asks again, and the other items go on
                        job.record("wait", f"reading whether {pr['headRefOid']} has main's tip failed: {detail(exc)}")
                        active = True
                        continue
                if resume and job.action == "review":
                    job.action, reason = "merge", f"kept approval of {job.approved}; " + (
                        "behind main" if behind else reason)
                elif behind:
                    job.action, reason = "update", "behind or conflicting with main"
                elif job.action == "fix" and fixes_exhausted:
                    job.action, reason = "needs-owner", "two fix rounds used"
                if job.action == "wait" or (job.action == "review" and pr["isDraft"]):
                    job.record("wait", f"{reason}, merge state {pr['mergeStateStatus']}")
                    active = True
                    continue
            if job.action == "needs-owner":
                handoffs.append((job, reason))
            else:
                schedule(job, reason)
        for job, reason in handoffs:
            schedule(job, reason)

        states = {str(n): i["state"] for n, i in issues.items()}
        for n, issue in sorted(issues.items()):
            if "autopilot" not in tags(issue):
                continue
            job = Job(self.repo, remote, url, self.args.reviewer, self.log, issue, "launch",
                      engine=self.args.engine)
            skips, reason = [] if approved(issue) else ["issue has needs-owner"], "open, approved and unblocked"
            if n in forks:
                skips.append(f"open closing PR #{forks[n]} from a fork")
            elif n in linked:
                skips = skips or ["open closing PR"]
            elif n in folders and skips:
                skips.append(f"a launch worktree is left in {folders[n][0]}" + ": worker already running" * (n in busy))
            elif n in folders and n not in busy:
                job.action, reason = job.left(*folders[n])
                skips, active = [reason] * (job.action != "launch"), active or job.action == "wait"
            if skips:
                job.record("skip" if job.action == "launch" else job.action, "; ".join(skips))
                if job.action == "needs-owner" and not self.args.dry_run:
                    with suppress(launcher.IssueChanged), launcher.claim(n, Path(self.repo)):  # else its launch goes on
                        job.label("issue", "needs-owner", homes_ready=True)
                continue
            if n in busy:
                active = True
                job.record("wait", "worker already running")
                continue
            try:
                issue_check.check_used_by(remote, issue["body"])
                dependencies = blockers(issue["body"])
            except ValueError as exc:
                job.record("skip", str(exc))
                continue
            for dep in dependencies:
                if dep not in states:
                    states[dep] = gh(self.repo, "issue", "view", dep, "--repo", remote, "--json", "state")["state"]
                if states[dep] != "CLOSED":
                    job.record("skip", f"blocked by {dep}")
                    break
            else:
                schedule(job, reason)
        return active


def log_for_run(directory):
    day = datetime.now(timezone.utc).date()
    for i in range(sys.maxsize):
        path = directory / f"autopilot-{day}{'-' + str(i) if i else ''}.tsv"
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            continue
        return str(path)


def main(argv=None, *, start_job=start_job):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--hours", type=float, default=8, help="maximum run time in hours (default: 8)")
    parser.add_argument("--max-workers", type=int, default=3, help="maximum concurrent workers (default: 3)")
    parser.add_argument("--reviewer", choices=("codex", "claude"),
                        help=f"default: {DEFAULT_REVIEWER}, or claude when setup saved Claude as the only engine")
    parser.add_argument("--engine", choices=sorted(launcher.ENGINES),
                        help="engine for launches and fix rounds (default: the stack's build row)")
    parser.add_argument("--interval", type=float, default=180, help="seconds between ticks (default: 180)")
    parser.add_argument("--merge-wait", type=float, default=MERGE_WAIT_S, metavar="SECONDS",
                        help="seconds an approved PR may wait for hub.toml's required check to pass on a head "
                             "that is up to date with main and a clean merge state. Raised to three runs of "
                             f"that check (default: {MERGE_WAIT_S:.0f})")
    parser.add_argument("--dry-run", action="store_true", help="print one planning tick")
    args = parser.parse_args(argv)
    if not all(math.isfinite(x) and x > 0 for x in (args.hours, args.interval, args.max_workers, args.merge_wait)):
        parser.error("hours, interval, max-workers and merge-wait must be positive and finite")
    try:
        args.remote, repo = owned_repo(args.repo)
        args.check = read_hub(current_hub() / "hub.toml")["repos"][args.remote]
        directory = worktree_root(repo) / "logs"
        args.engine = args.engine or launcher.default_engine()
        args.reviewer = args.reviewer or default_reviewer()
    except ERRORS as exc:
        print(detail(exc), file=sys.stderr)
        return 1
    deadline = monotonic() + 3600 * args.hours
    with ExitStack() as stack:
        stack.callback(DEADLINE.reset, DEADLINE.set(deadline))
        log = ""
        if not args.dry_run:
            directory.mkdir(exist_ok=True, parents=True)
            fd = os.open(directory, os.O_RDONLY)
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("autopilot already running for this repository", file=sys.stderr)
                return 1
            log = log_for_run(directory)
        queue = Queue(args, log, start_job)
        stack.callback(queue.stop)
        empty = 0
        while monotonic() < deadline:
            try:
                finished = queue.collect()
                if not args.dry_run:
                    require_homes(args.engine, args.reviewer)
            except launcher.HomeNotReady as exc:
                if monotonic() >= deadline:
                    break
                queue.record("stop", str(exc))
                print(exc, file=sys.stderr)
                return 1
            if queue.failures < 3:
                try:
                    active = queue.tick()
                except ERRORS as exc:
                    queue.record("failure", f"{exc} {getattr(exc, 'stderr', '') or ''}")
                    queue.failures += 1
                    active = True
                else:
                    if not finished and not queue.running:
                        queue.failures = 0
                empty = 0 if active else empty + 1
            if queue.failures >= 3:
                queue.record("stop", "three consecutive failures")
                return 1
            if args.dry_run:
                return int(bool(queue.failures))
            if empty == 2:
                break
            sleep(min(args.interval, max(0, deadline - monotonic())))
        if log:
            queue.stop()  # no item goes on past the time limit during the call, which has a limit of its own
            DEADLINE.set(math.inf)
            try:
                sort_comments(directory, repo, args.reviewer)
            except ERRORS as exc:  # the next run sorts the same comments. Codex's errors end with the reason.
                queue.record("lessons", f"sorting the review comments into topics failed: {detail(exc)[-500:]}")
        queue.record("stop", "two empty ticks" if empty == 2 else "time limit")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--work-item":
        job = Job(**json.load(sys.stdin))
        try:
            remote, _ = owned_repo(Path(job.repo))
            if remote.casefold() != job.remote.casefold():
                raise ValueError("work item targets another repository")
        except ERRORS as exc:
            sys.exit(detail(exc))
        sys.exit(worker(job, Path(sys.argv[2])))
    sys.exit(main())
