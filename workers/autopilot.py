#!/usr/bin/env python3
"""Poll one repository's approved queue. Each item runs in its own short-lived process.

A network outage of up to 60 minutes does not stop the run."""

import argparse
import fcntl
import functools
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

from autopilot_ci import ci_state
from autopilot_github import (DEADLINE, ERRORS, ISSUE_FIELDS, PR_FIELDS, WAITING, approved, audit, blockers, gh,
                              network_failure, refs, remaining, require_homes, run, tags)
import autopilot_job
from autopilot_job import Job
from autopilot_merge import MERGE_WAIT_S, succeeded, unsuccessful
import issue_check
from new_hub import (FIX_LABELS, INVALID_REVIEW_LABELS, LIST_LIMIT, current_hub, detail, owned_repo, read_hub,
                     worktree_root)
import run_workers as launcher

DEFAULT_REVIEWER = "codex"  # kit_map.py shows it too
OUTAGE_LIMIT_S = 60 * 60  # the longest network outage that does not stop the run. The usage text states it too.
HANDOFFS = ("needs-owner", "fork-owner")  # steps that hand a PR to its owner: they label it and change no paths


class LaunchBusy(Exception):
    """Another launch of run_workers.py holds the repository's launch lock."""


def worker(job, scratch):
    """Run one item. A launch that opens a PR names it in an "opened" file, which keeps the issue reserved."""
    record = job.record

    def noted(action, *details, **options):
        if action == "opened" and (created := re.search(r"/pull/(\d+)$", details[0])):
            (scratch / "opened").write_text(created[1], encoding="utf-8")
        record(action, *details, **options)

    job.record = noted
    return autopilot_job.worker(job, scratch)


def reserved(n, body):
    """The paths that issue n's work can change: its Allowed paths, or every path if it names none or its body is
    None, for one that GitHub cannot show."""
    try:
        paths = [] if body is None else launcher._allowed_paths(body)
    except ValueError:
        paths = []
    return [(n, p) for p in paths or ["**"]]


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
        self.approvals = {}  # PR number: approved head, issue number and issue body at the review
        self.verdicts = {}  # PR number: the head and findings of a review whose item the network stopped, issue, body
        self.rereviews = set()  # PR numbers whose next review waits for the required check
        self.opened = {}  # issue number: PR number, for a launch's PR that GitHub has not linked to the issue yet
        self.failed_launches = set()
        self.failures = 0
        self.outage = None  # when the network failed first, until a tick in which GitHub and origin answered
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
                if result and job.action == "launch":
                    self.failed_launches.add(n)
                opened = Path(scratch.name) / "opened"
                if opened.is_file():
                    self.opened[n] = int(opened.read_text(encoding="utf-8"))
                approval, rereview = Path(scratch.name) / "approval", Path(scratch.name) / "rereview"
                # An item that ended before it reported leaves the PR's approval and re-review guard as they were. So
                # does one that ended while it wrote the rereview marker, which it writes last: only a whole "0" or
                # "1" reports. Until a merge step finds that the approval does not cover the head, the approval alone
                # keeps a review waiting for the required check.
                marker = rereview.read_text(encoding="utf-8") if rereview.is_file() else ""
                if job.pr and marker in {"0", "1"}:
                    if approval.is_file():
                        self.approvals[job.pr["number"]] = (approval.read_text(encoding="utf-8"),
                                                            job.issue["number"], job.issue["body"])
                    else:
                        self.approvals.pop(job.pr["number"], None)
                    verdict = Path(scratch.name) / "verdict"
                    if verdict.is_file():
                        self.verdicts[job.pr["number"]] = (json.loads(verdict.read_text(encoding="utf-8")),
                                                           job.issue["number"], job.issue["body"])
                    else:
                        self.verdicts.pop(job.pr["number"], None)
                    if marker == "1":
                        self.rereviews.add(job.pr["number"])
                    else:
                        self.rereviews.discard(job.pr["number"])
                lost = (Path(scratch.name) / "network").is_file()
                scratch.cleanup()
                del self.running[n]
                if lost and self.outage is None:  # the tick finds out whether the outage goes on
                    self.outage = monotonic()
                if not result:
                    self.failures = 0
                elif not lost:
                    self.failures += 1
                if self.failures >= 3:
                    break
        return finished

    def stop(self):
        for _, proc, scratch in self.running.values():
            stop_job(proc)
            scratch.cleanup()

    def launch_worktrees(self, remote, prs, loose):
        """Sort launch worktrees, as (branch, issue, HEAD, path), whose issue has no running item, failed launch or
        known open PR.

        A worker runs in its worktree until the launch pushes the branch with git push -u. That records the branch it
        pushed to, whatever branches the remote's fetch refspec maps. The record outlives a branch that cleanup
        deletes, so a launch in progress that claims the issue, or a worker process in its worktree, also shows a
        worker that runs. A launch keeps its claim until its last worker ends: an issue whose new PR it holds, or whose
        branch it committed on, already has no worker that runs. The PR from the branch then keeps the issue's paths
        until GitHub shows it closed, also before GitHub lists it or links it to the issue. A new launch can reuse the
        branch name of a closed PR, so a closed PR ends the reservation only if it published the worktree's HEAD.
        Return the issues whose worker runs, each with the bodies that launches in progress claim it with, and the
        others that keep their paths, each with its open PR, or None while GitHub shows no PR from the branch. Raise
        LaunchBusy while another launch holds the launch lock.
        """
        heads = {p["headRefName"]: p["number"] for p in prs if not p["isCrossRepository"]}
        merges = run(["git", "config", "--get-regexp", r"^branch\..*\.merge$"],
                     cwd=self.repo, check=False).stdout  # which exits 1 if no branch has one
        pushed = {b for b, ref in re.findall(r"(?m)^branch\.(.+)\.merge refs/heads/(.+)$", merges) if b == ref}
        launches = functools.cache(self.launches)
        processes = functools.cache(self.worker_folders)
        working, kept = {}, {}
        for branch, n, head, path in loose:
            if branch in heads:
                kept[n] = heads[branch]
                continue
            claimed, with_prs = launches()
            if (branch not in pushed or (n in claimed and n not in with_prs and not self.committed(branch, head))
                    or os.path.realpath(path) in processes()):
                working[n] = claimed.get(n, [])
            else:
                found = [p for p in gh(self.repo, "pr", "list", "--repo", remote, "--head", branch, "--state", "all",
                                       "--limit", LIST_LIMIT, "--json", "number,state,headRefOid,isCrossRepository")
                         if not p["isCrossRepository"]]
                if any(p["state"] == "OPEN" for p in found) or not any(
                        self.published(remote, head, p["headRefOid"]) for p in found):
                    kept[n] = kept.get(n) or next((p["number"] for p in found if p["state"] == "OPEN"), None)
        return working, kept

    def launches(self):
        """What launches of run_workers.py hold: the issues that launches in progress claim, each with the bodies their
        workers start from, and the issues whose new PRs they hold.

        A launch writes these under the launch lock, which it also holds while it reads and checks its issues on
        GitHub. Share the lock as launch_lock previews do, but raise LaunchBusy rather than wait past the run's
        deadline."""
        folder = launcher.launch_folder(Path(self.repo))
        with ExitStack() as stack:
            if os.path.lexists(folder / "lock"):  # there is none before the repository's first launch
                fd = os.open(folder / "lock", os.O_RDONLY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LaunchBusy(
                        "another launch in this repository holds the launch lock to check its issues") from None
            held = launcher.reservations(folder, None, clean=False)
        claimed, with_prs = {}, set()
        for n, _, body, pr in held:
            if pr is None:
                claimed.setdefault(n, []).append(body)
            else:
                with_prs.add(n)
        return claimed, with_prs

    def committed(self, branch, head):
        """Whether the launch committed on branch, which it does once the branch's worker ended: a worker leaves its
        changes uncommitted, at the commit that the launch created the branch on. git deletes a branch's reflog with
        the branch, so a new branch of the same name starts a new one. A branch without a reflog tells nothing."""
        created = run(["git", "reflog", "show", "--format=%H", f"refs/heads/{branch}", "--"],
                      cwd=self.repo, check=False).stdout.split()  # which exits 128 for a branch that is gone
        return bool(head and created) and created[-1] != head

    def worker_folders(self):
        """The folders, as real paths, in which ps shows a worker of run_workers.py. The run's deadline bounds ps,
        and git already listed this repository's worktrees to match them against."""
        listed = run(["ps", "-axww", "-o", "command="]).stdout
        matches = (next(filter(None, (p.search(line) for p in issue_check.WORKER_COMMANDS)), None)
                   for line in listed.splitlines())
        return {os.path.realpath(match[1]) for match in matches if match}

    def body(self, remote, n):
        """Issue n's current body, as issue_check.active_work reads one that the open issues omit, or None if GitHub
        cannot show it."""
        try:
            return gh(self.repo, "issue", "view", str(n), "--repo", remote, "--json", "body")["body"]
        except ERRORS:
            return None

    def published(self, remote, local, head):
        """Whether a PR head contains local, the HEAD of the launch's worktree, as cleanup_worktrees.py checks before
        it removes the worktree. Autopilot's fix rounds and branch updates advance the head past it, also outside this
        clone."""
        if local == head:
            return True
        if not local:
            return False
        ancestor = run(["git", "merge-base", "--is-ancestor", local, head], cwd=self.repo, check=False)
        if ancestor.returncode in (0, 1):
            return ancestor.returncode == 0
        try:
            compared = run(["gh", "api", f"repos/{remote}/compare/{local}...{head}", "--jq", ".status"],
                           cwd=self.repo).stdout
        except subprocess.CalledProcessError:
            # GitHub cannot compare a commit that it lacks, such as one that the launch did not push. The worktree
            # keeps its paths, also when GitHub's error passes: a later poll asks again.
            return False
        return compared.strip() in {"ahead", "identical"}

    def tick(self):
        if self.outage is not None:  # GitHub's API can answer while origin does not, and then each item would fail
            run(["git", "fetch", "-q", "origin", "main"], cwd=self.repo)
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
        linked = {n for p in prs for n in refs(p, url)}
        # GitHub can list a new PR, or link it to its issue, some time after the launch that opened it ends.
        # Until then the issue keeps its reservation, unless the issue or the PR closes.
        shown = {p["number"] for p in prs}
        self.opened = {n: number for n, number in self.opened.items() if n in issues and n not in linked and (
            number in shown or gh(self.repo, "pr", "view", str(number), "--repo", remote,
                                  "--json", "state")["state"] == "OPEN")}
        worktrees = run(["git", "worktree", "list", "--porcelain"], cwd=self.repo).stdout
        branches = [(b, int(n), head, path) for path, head, b, n in  # git lists a worktree's HEAD, then its branch
                    re.findall(r"(?m)^worktree (.+)\n(?:HEAD (\S+)\n)?branch refs/heads/((\d+)-.*)$", worktrees)]
        existing = {n for _, n, _, _ in branches}
        retained = existing & self.failed_launches
        bodies = {n: job.issue["body"] for n, (job, _, _) in self.running.items()}
        loose = [(b, n, head, path) for b, n, head, path in branches
                 if n in issues and n not in bodies.keys() | linked | retained | self.opened.keys()]
        try:
            working, kept = self.launch_worktrees(remote, prs, loose) if loose else ({}, {})
        except LaunchBusy as exc:  # what the launch claims can change until it releases the lock
            self.record("wait", f"{exc}; nothing starts until the next poll")
            return True
        # Workers take capacity: running jobs, and worktrees of launches whose worker runs.
        occupied = set(bodies) | working.keys()
        # An open PR keeps its issue's paths from launches whatever it does this tick, also before GitHub lists it.
        # A launch's worktree keeps them for any issue, as its worker did, until GitHub shows the PR from it closed.
        held = {n for n in linked | self.opened.keys() if n in issues and "autopilot" in tags(issues[n])} | kept.keys()
        unlinked = {**{n: number for n, number in kept.items() if number}, **self.opened}
        # The owner can edit an issue's Allowed paths, and close it, while a step of its open PR runs. The open issues
        # then omit it, so its current body comes from its own view, None if GitHub cannot show it.
        current = {n: issues[n]["body"] for n in held}
        current.update((n, issues[n]["body"] if n in issues else self.body(remote, n))
                       for n, (job, _, _) in self.running.items() if job.pr)

        def reservations(numbers):
            """The paths of the body that each issue's running job started from, or else of its current body and of
            those that launches in progress claim it with. An issue in current reserves its current body's paths too."""
            def scopes(n):
                if n not in bodies:
                    return [*working.get(n, ()), issues[n]["body"]]
                return [bodies[n], current[n]] if n in current else [bodies[n]]
            return list(dict.fromkeys(p for n in sorted(numbers) for body in scopes(n) for p in reserved(n, body)))

        # Open PRs whose issues' Allowed paths overlap, or that close the same issue, take their steps one at a time.
        # A step that runs goes first, then the PRs that can take a step this tick, lowest number first. A PR that
        # waits, is paused or skipped, or goes to the owner is not in line, so it keeps no other PR waiting.
        line = sorted(((job.pr["number"], reservations([n])) for n, (job, _, _) in self.running.items()
                       if job.pr and job.action not in HANDOFFS), key=lambda step: step[0])  # (PR, its paths)
        # A running handoff keeps its worker slot, and its issue's paths from launches only.
        paths = reservations(occupied - {n for n, (job, _, _) in self.running.items() if job.action in HANDOFFS})
        active = bool(self.running)
        start_point = ""

        def ahead(job):
            """Why job's PR waits for a PR in line, or "" if it does not."""
            n, body = job.issue["number"], job.issue["body"]
            try:
                launcher._check_paths(n, body, [])
            except ValueError:
                return ""  # the path check skips its issue until the owner gives it usable Allowed paths
            for number, taken in line:
                try:
                    launcher._check_paths(n, body, list(taken))  # which adds n's paths to the list
                except ValueError as exc:
                    return f"PR #{number} goes first: {exc}"
            return ""

        def schedule(job, reason):
            nonlocal active, start_point
            n = job.issue["number"]
            # A wait for a PR in line leaves the run active, as that PR is.
            changes = job.action not in HANDOFFS
            if job.pr and changes and (first := ahead(job)):
                job.record("wait", first)
                return
            if n in occupied or len(occupied) >= self.args.max_workers:
                active = True
                job.record("wait", "worker active or at capacity")
                return
            try:
                if changes:
                    others = [p for p in paths if p[0] != n]  # an item's own issue never blocks it
                    launcher._check_paths(n, job.issue["body"], others)
                    paths[:] = others
            except ValueError as exc:
                job.record("skip", str(exc))
                return
            job.record(job.action, reason)
            active = True
            occupied.add(n)
            if job.pr and changes:
                line.append((job.pr["number"], reserved(n, job.issue["body"])))
            if self.args.dry_run:
                return
            if job.action == "launch":
                if not start_point:
                    run(["git", "fetch", "-q", "origin", "main"], cwd=self.repo)
                    start_point = run(["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                                      cwd=self.repo).stdout.strip()
                job.start = start_point
            remaining()
            scratch = tempfile.TemporaryDirectory(dir=Path(self.log).parent, prefix="item-")
            try:
                proc = self.start(job, Path(scratch.name))
            except BaseException:
                scratch.cleanup()
                raise
            self.running[n] = job, proc, scratch

        stepping = {job.pr["number"] for job, _, _ in self.running.values() if job.pr}
        handoffs = []  # they take a worker slot only after the PRs' own steps
        for pr in sorted(prs, key=lambda p: p["number"]):
            numbers = refs(pr, url)
            fixes_exhausted = FIX_LABELS[-1] in tags(pr)
            reviews_exhausted = INVALID_REVIEW_LABELS[-1] in tags(pr)
            candidates = [issues[n] for n in numbers if n in issues and "autopilot" in tags(issues[n])]
            if not candidates:
                continue
            job = Job(self.repo, remote, url, self.args.reviewer, self.log, candidates[0], "", pr,
                      engine=self.args.engine, merge_wait=self.args.merge_wait, required_check=self.args.check,
                      rereview=pr["number"] in self.rereviews)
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
                continue  # its step runs, and keeps its place in line
            kept = self.approvals.get(pr["number"])
            if kept and kept[1:] != (job.issue["number"], job.issue["body"]):
                del self.approvals[pr["number"]]  # the review judged another scope
            elif kept:
                job.approved = kept[0]
            verdict = self.verdicts.get(pr["number"])
            if verdict and (verdict[0]["head"], *verdict[1:]) != (pr["headRefOid"], job.issue["number"],
                                                                  job.issue["body"]):
                del self.verdicts[pr["number"]]  # the review judged another head or scope
            elif verdict:
                job.verdict = verdict[0]
            # The merge step updates a branch that main moved past. It merges without a second review
            # if the update brought only main's content.
            resume = job.approved and not pr["isDraft"]
            behind = pr["mergeStateStatus"] == "BEHIND"
            if reviews_exhausted:
                job.action, reason = "needs-owner", "two invalid reviews"
            elif any(paused):
                job.action, reason = "needs-owner", "two fix rounds used"
            elif pr["mergeStateStatus"] == "DIRTY" or pr["mergeable"] == "CONFLICTING" or (
                    behind and (not resume or pr["isCrossRepository"])):
                job.action, reason = "update", "behind or conflicting with main"
            else:
                job.checks = job.head_checks(pr)
                job.action, reason = ci_state(job.checks)
                passed = succeeded(job.checks, job.required_check)
                # merge_pr refuses a required check that ended without success, such as a skipped one, until the
                # owner reruns it. An update of a branch that is behind runs it again. GitHub can show BEHIND for a
                # while after the head got main's tip, so ask GitHub's comparison of the branches, as gh pr
                # update-branch does. The owner's checkout can lack the head, or have a shallow history.
                if resume and behind and not passed:
                    try:
                        behind = gh(self.repo, "api", f"repos/{remote}/compare/main...{pr['headRefOid']}",
                                    "--jq", ".behind_by") != 0
                    except ERRORS as exc:  # a later poll asks again, and the other items go on
                        job.record("wait", f"reading whether {pr['headRefOid']} has main's tip failed: {detail(exc)}")
                        active = True
                        continue
                # A head that an approval does not cover is reviewed only once that check passed, even after the
                # merge step dropped the approval.
                if (resume or job.rereview) and not behind and job.action == "review" and not passed:
                    ended = unsuccessful(job.checks, job.required_check)
                    approval = f"kept approval of {job.approved}" if resume else "approval does not cover the head"
                    job.action, reason = "wait", f"{approval}; {job.required_check} " + (
                        f"finished with {', '.join(ended)}" if ended else "has not reported")
                elif job.verdict and job.action == "review" and not pr["isDraft"]:
                    job.action, reason = "fix", f"kept review of {job.verdict['head']} requests changes"
                elif resume and (behind or job.action == "review"):
                    job.action, reason = "merge", f"kept approval of {job.approved}; " + (
                        "behind main" if behind else reason)
                if job.action == "fix" and fixes_exhausted:
                    job.action, reason = "needs-owner", "two fix rounds used"
                if job.action == "wait" or (job.action == "review" and pr["isDraft"]):
                    job.record("wait", f"{reason}, merge state {pr['mergeStateStatus']}")
                    active = True
                    continue
            if pr["isCrossRepository"] and job.action in {"update", "fix"}:
                job.action, reason = "fork-owner", "fork branch belongs to another repository"
            if job.action in HANDOFFS:
                handoffs.append((job, reason))
            else:
                schedule(job, reason)
        for job, reason in handoffs:
            schedule(job, reason)

        paths[:] = reservations(occupied | held)  # also the PRs that are not in line or listed yet
        states = {str(n): i["state"] for n, i in issues.items()}
        for n, issue in sorted(issues.items()):
            if "autopilot" not in tags(issue):
                continue
            job = Job(self.repo, remote, url, self.args.reviewer, self.log, issue, "launch",
                      engine=self.args.engine)
            if not approved(issue) or n in linked:
                job.record("skip", "issue has needs-owner" if "needs-owner" in tags(issue) else "open closing PR")
                continue
            if n in retained:
                job.record("skip", "failed launch left a worktree for inspection")
                continue
            if n in unlinked:
                active = True
                job.record("wait", f"PR #{unlinked[n]} is open; GitHub does not list it as closing this issue yet")
                continue
            if n in occupied:
                active = True
                job.record("wait", "worker already running")
                continue
            if n in existing:  # its branch would collide with the one that the worktree keeps
                job.record("skip", "finished launch left a worktree")
                continue
            try:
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
                schedule(job, "open, approved and unblocked")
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
    parser.add_argument("--reviewer", choices=("codex", "claude"), default=DEFAULT_REVIEWER)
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
        stack.callback(WAITING.reset, WAITING.set(functools.partial(queue.record, "network")))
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
                    lost = network_failure(exc)
                    queue.record("network" if lost else "failure", f"{exc} {getattr(exc, 'stderr', '') or ''}")
                    active = True
                    if not lost:
                        queue.failures += 1
                    elif queue.outage is None:
                        queue.outage = monotonic()
                    elif monotonic() - queue.outage > OUTAGE_LIMIT_S:
                        queue.record("stop", f"network outage of more than {OUTAGE_LIMIT_S // 60} minutes: "
                                             f"{detail(exc)}")
                        return 1
                else:
                    queue.outage = None
                    if not finished and not queue.running:
                        queue.failures = 0
                empty = 0 if active else empty + 1
            if queue.failures >= 3:
                queue.record("stop", "three consecutive failures")
                return 1
            if args.dry_run:
                return int(bool(queue.failures or queue.outage is not None))
            if empty == 2:
                queue.record("stop", "two empty ticks")
                return 0
            sleep(min(args.interval, max(0, deadline - monotonic())))
        queue.record("stop", "time limit")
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
