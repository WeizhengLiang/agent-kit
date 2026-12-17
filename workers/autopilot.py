#!/usr/bin/env python3
"""Poll one repository's approved queue. Each item runs in its own short-lived process."""
from __future__ import annotations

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
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import merge_pr
from new_hub import FIX_LABELS, INVALID_REVIEW_LABELS, LIST_LIMIT, detail, owned_repo, worktree_root
import run_workers as launcher


ISSUE_FIELDS = "number,title,body,state,labels,url"
PR_FIELDS = ("number,state,url,labels,headRefOid,headRefName,baseRefName,baseRefOid,"
             "isCrossRepository,isDraft,closingIssuesReferences,mergeable,mergeStateStatus,statusCheckRollup")
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes"]},
        "findings": {"type": "array"},
    },
    "required": ["verdict", "findings"],
}
REVIEW_DIFF_MAX_BYTES = 200_000
REVIEW_DIFF_MAX_LINE = 10_000
ERRORS = (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError)


DEADLINE = ContextVar("autopilot_deadline", default=math.inf)


def require_homes(*engines):
    """Refuse to work unless the worker home of every engine in use is ready.

    Every check shares the run's deadline, so together they never keep the run past --hours.
    """
    for engine in dict.fromkeys(engines):
        launcher.ENGINES[engine].ready(deadline=DEADLINE.get())


def remaining():
    seconds = DEADLINE.get() - monotonic()
    if seconds <= 0:
        raise TimeoutError("time limit")
    return seconds


class Stale(RuntimeError):
    """Owner, scope or revision changed while an item was in flight."""


def run(cmd, **kw):
    kw.setdefault("text", True)
    kw.setdefault("check", True)
    kw["timeout"] = min(kw.get("timeout", 60), remaining())
    return subprocess.run(cmd, capture_output=True, **kw)


def gh(repo, *args):
    return json.loads(run(["gh", *args], cwd=repo).stdout)


def tags(item):
    return {label["name"] for label in item["labels"]}


def approved(issue):
    return issue["state"] == "OPEN" and "autopilot" in tags(issue) and "needs-owner" not in tags(issue)


def parse_review(raw, reviewer):
    def reject_constant(token):
        raise ValueError(f"{token} is not a JSON number")

    comments = []
    if reviewer == "claude":
        result = json.loads(raw, parse_constant=reject_constant)
        if not isinstance(result, dict) or result.get("is_error") or "structured_output" not in result:
            raise ValueError("Claude returned no successful structured output")
        review = result["structured_output"]
    else:
        # Codex renders overall_explanation and then appends its native findings under a heading
        # whose wording varies ("Review comment:", "Full review comments:"). No line of the JSON
        # verdict can end in "comments:", so the first such line starts the comments.
        body, *comments = re.split(r"(?im)^[^\n]*comments?:[ \t]*\r?\n", raw, maxsplit=1)
        block = re.fullmatch(r"```json[ \t]*\r?\n(.*?)\r?\n```", body.strip(), re.DOTALL)
        review = json.loads(block[1] if block else body, parse_constant=reject_constant)

    if not isinstance(review, dict):
        raise ValueError("review must be an object")
    types = {"string": str, "array": list}
    for key in VERDICT_SCHEMA["required"]:
        field = VERDICT_SCHEMA["properties"][key]
        value = review.get(key)
        if not isinstance(value, types[field["type"]]) or ("enum" in field and value not in field["enum"]):
            raise ValueError(f"invalid reviewer {key}")
    if comments:
        review["verdict"] = "changes"
        review["findings"].append(comments[0].strip())
    return review


def review_diff(wt):
    diff = run(["git", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short",
                "--ignore-submodules=none", "main...HEAD", "--"], cwd=wt, text=False).stdout
    sections = []
    for raw in re.split(rb"(?m)^(?=diff --git )", diff):
        binary = re.search(rb"(?m)^Binary files .* differ$", raw)
        if not binary and len(raw) <= REVIEW_DIFF_MAX_BYTES:
            text = raw.decode(errors="replace")
            if max(map(len, text.split("\n"))) <= REVIEW_DIFF_MAX_LINE:
                sections.append(text)
                continue
        header = raw.partition(b"\n@@")[0].decode(errors="replace").rstrip("\n")
        old, new = re.search(r"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)", header).groups()
        deleted = not new.strip("0")
        blob = old if deleted else new
        lines, where = "N/A (binary)", "the file"
        if binary and not deleted:
            size = int(run(["git", "cat-file", "-s", blob], cwd=wt).stdout)
        else:
            data = run(["git", "cat-file", "blob", blob], cwd=wt, text=False).stdout
            size = len(data)
            if not binary:
                lines = f"{len(data.splitlines()):,}"
            if deleted:
                copy = wt / ".git" / "autopilot-review-deleted" / blob
                copy.parent.mkdir(exist_ok=True)
                copy.write_bytes(data)
                where = f"the deleted file at {copy}"
        sections.append(f"{header}\n(Diff body left out of this prompt. File size {size:,} bytes, "
                        f"line count {lines}. Read {where} if you need it.)\n")
    return "".join(sections)


def refs(pr, repo_url):
    # Closing references can name an issue in another repository with the same number.
    return [ref["number"] for ref in pr["closingIssuesReferences"]
            if ref["url"].casefold() == f"{repo_url}/issues/{ref['number']}".casefold()]


def blockers(body):
    heading = re.search(r"(?im)^### Blocked by[ \t]*\r?$", body)
    if heading:
        value = re.split(r"(?m)^#{1,6}\s", body[heading.end():], maxsplit=1)[0]
    else:
        value = "\n".join(re.findall(r"(?im)^Blocked by\s*:(.*)$", body))
    if value.strip().lower() in {"", "none", "_no response_"}:
        return []
    tokens = re.split(r"[\s,;]+", value.strip())
    result = []
    for token in tokens:
        if token.lower() in {"-", "and"}:
            continue
        if re.fullmatch(r"#?[1-9]\d*", token):
            result.append(token.lstrip("#"))
        elif re.fullmatch(r"https://[^/\s]+/[\w.-]+/[\w.-]+/issues/[1-9]\d*", token):
            result.append(token)
        else:
            raise ValueError(f"unrecognized Blocked by reference {token!r}")
    return result


def audit(log, item, action, reason, evidence):
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    row = "\t".join(" ".join(str(s).split()) for s in (stamp, item, action, reason, evidence))
    if log:
        with open(log, "a", encoding="utf-8") as out:
            out.write(row + "\n")
    else:
        print(row, flush=True)


@dataclass
class Job:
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

    @property
    def item(self):
        return f"pr#{self.pr['number']}" if self.pr else f"issue#{self.issue['number']}"

    def record(self, action, reason, evidence=None):
        audit(self.log, self.item, action, reason, evidence or (self.pr or self.issue)["url"])

    def live(self, *, escalating=False, check_revisions=True):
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
                fields += ("headRefOid", "baseRefOid")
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

    def label(self, kind, name):
        require_homes(self.engine, self.reviewer)
        item = self.pr if kind == "pr" else self.issue
        run(["gh", kind, "edit", str(item["number"]), "--repo", self.remote, "--add-label", name],
            cwd=self.repo)
        self.record("label", f"{kind}#{item['number']} {name}")

    def launch(self):
        def guarded(cmd, **kw):
            # The launcher adds the worktree after it gets a run slot, and the owner can pause or edit
            # the issue during that wait.
            if cmd[:2] in (["git", "commit"], ["git", "push"]) or cmd[:3] in (
                    ["gh", "pr", "create"], ["git", "worktree", "add"]):
                self.live()
            if cmd[0] == "gh":
                cmd = [*cmd, "--repo", self.remote]
            return run(cmd, **kw)

        report = launcher.work(self.issue["number"], Path(self.repo), False, False, guarded,
                               start_point=self.start, engine=self.engine, issue=self.issue)
        evidence = Path(self.repo).parent / (Path(self.repo).name + "-wt") / "logs"
        if f": {self.engine} " in report:  # the engine failed or made no changes
            raise RuntimeError(report)
        self.record("opened", report, evidence / f"{self.issue['number']}.log")

    def head_checks(self, pr):
        head = self.pr["headRefOid"]
        pages = gh(self.repo, "api", f"repos/{self.remote}/commits/{head}/check-runs",
                   "--paginate", "--slurp")
        checks = [c for page in pages for c in page["check_runs"] if c["head_sha"] == head]
        # A legacy commit status can still veto otherwise green Actions checks.
        for status in pr["statusCheckRollup"] or []:
            if status["__typename"] == "StatusContext" and status["state"] != "SUCCESS":
                done = status["state"] in {"FAILURE", "ERROR"}
                checks.append({"name": status["context"], "details_url": status["targetUrl"],
                               "status": "completed" if done else "in_progress",
                               "conclusion": "failure" if done else None})
        return checks

    def merge(self, check, wt):
        head = self.pr["headRefOid"]

        # merge_pr discovers its own initial head. Guard its final command as well so a
        # push between review and that initial read can never inherit the approval.
        def checked_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "merge"]:
                if cmd[cmd.index("--match-head-commit") + 1] != head:
                    raise Stale("merge helper selected a different head")
                _, current = self.live()
                if ci_state(self.head_checks(current))[0] != "review":
                    raise Stale("head checks changed after review")
            kw["cwd"] = self.repo
            return subprocess.run(cmd, **kw)

        # Check both revisions so adding a table enables the gate immediately
        # and deleting an existing table requires the owner's attention.
        has_rules = any(run(["git", "ls-tree", "--name-only", sha, "--", "rules.toml"],
                            cwd=wt).stdout.strip() for sha in (head, self.pr["baseRefOid"]))
        try:
            merge_pr.merge_pr(self.remote, self.pr["number"], check, 60,
                              rules=wt / "rules.toml" if has_rules else None, checkout=Path(self.repo), run_gh=checked_run)
        except merge_pr.RulesRefused as exc:
            self.live()
            self.label("pr", "needs-owner")
            self.record("needs-owner", str(exc))
            return
        self.record("merge", f"approved {head}")

    def checkout(self, wt):
        branch = self.pr["headRefName"]
        # A private clone gives the reviewer a local main at the fetched base, independent
        # of the owner's checkout and any worktree already using the PR branch.
        origin = run(["git", "remote", "get-url", "origin"], cwd=self.repo).stdout.strip()
        run(["git", "clone", "--quiet", "--no-checkout", "--reference-if-able", self.repo,
             "--single-branch", "--branch", "main", "--", origin, str(wt)], cwd=self.repo)
        run(["git", "fetch", "--quiet", "origin", f"refs/pull/{self.pr['number']}/head"], cwd=wt)
        head, base = run(["git", "rev-parse", "FETCH_HEAD", "main"], cwd=wt).stdout.splitlines()
        if (head, base) != (self.pr["headRefOid"], self.pr["baseRefOid"]):
            raise Stale("branch moved before checkout")
        run(["git", "checkout", "--quiet", "-b", branch, head], cwd=wt)

    def review(self, wt, scratch):
        head = self.pr["headRefOid"]
        schema = json.dumps(VERDICT_SCHEMA)
        prompt = (f"Review the diff from main to {head} against the Done check in this issue. "
                  f"Return a verdict matching this JSON schema: {schema}. "
                  "Request changes for unmet requirements.\n\n"
                  f"Issue #{self.issue['number']}: {self.issue['title']}\n{self.issue['body']}")
        if self.reviewer == "claude":
            diff = review_diff(wt)
            # The PR's checkout must not supply settings or hooks, so load only the worker home's.
            cmd = ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
                   "--setting-sources", "user", "--tools", "Read,Grep,Glob", "--output-format", "json",
                   "--json-schema", schema]
            input_args = {"input": f"{prompt}\n\nDiff:\n{diff}"}
        else:
            # The pinned Codex CLI makes --base and a positional prompt mutually exclusive.
            instruction = wt / ".git" / "autopilot-review-instructions.txt"
            instruction.write_text(prompt + "\nIn the native Codex review format, put the verdict JSON "
                                   "alone in overall_explanation.", encoding="utf-8")
            result = scratch / "verdict.json"
            cmd = ["codex", "exec", "-s", "read-only", "review", "--base", "main", "--ephemeral",
                   "-c", "developer_instructions=" + json.dumps(f"Follow the review instructions in {instruction}"),
                   "-o", str(result)]
            input_args = {"stdin": subprocess.DEVNULL}
        with launcher.ENGINES[self.reviewer].slot() as fds:
            # The home and the PR can change while the review waits for a slot.
            env = launcher.worker_env(scratch / "gh", self.reviewer)
            _, current = self.live()
            if INVALID_REVIEW_LABELS[-1] in tags(current):
                raise Stale("two invalid reviews already recorded")
            try:
                completed = run(cmd, cwd=wt, env=env, timeout=launcher.TIMEOUT_S, pass_fds=fds, **input_args)
                raw = completed.stdout if self.reviewer == "claude" else result.read_text(encoding="utf-8")
                print(raw, flush=True)
                return parse_review(raw, self.reviewer)
            except (OSError, subprocess.SubprocessError, ValueError):
                if self.record_attempt(INVALID_REVIEW_LABELS) == INVALID_REVIEW_LABELS[-1]:
                    self.escalate(INVALID_REVIEW_LABELS)
                raise

    def escalate(self, rounds):
        issue, pr = self.live(escalating=True, check_revisions=rounds == FIX_LABELS)
        if rounds[-1] not in tags(pr):
            raise Stale(f"{rounds[-1]} label changed")
        if "needs-owner" not in tags(pr):
            self.label("pr", "needs-owner")
        if rounds == FIX_LABELS and "needs-owner" not in tags(issue):
            self.label("issue", "needs-owner")

    def record_attempt(self, rounds):
        # Invalid verdicts accrue to the PR even if a revision moved during review.
        _, current = self.live(check_revisions=rounds == FIX_LABELS)
        labels = tags(current)
        if rounds[-1] in labels:
            raise Stale(f"{rounds[-1]} already used")
        label = rounds[1] if rounds[0] in labels else rounds[0]
        self.label("pr", label)
        return label

    @contextmanager
    def fix_round(self):
        # Revalidate the PR and reserve the fix right before the engine starts, even if it then crashes.
        label = self.record_attempt(FIX_LABELS)
        try:
            yield label
        except Exception:
            if label == FIX_LABELS[-1]:
                self.escalate(FIX_LABELS)
            raise

    def fix(self, wt, scratch, details, conflict=False):
        if FIX_LABELS[-1] in tags(self.pr):
            self.escalate(FIX_LABELS)
            return
        allowed = launcher._allowed_paths(self.issue["body"])
        baseline = head = self.pr["headRefOid"]
        if conflict:
            merged = run(["git", "merge", "--no-ff", "--no-commit", "origin/main"], cwd=wt, check=False)
            if merged.returncode:
                conflicts = launcher._changed_paths(wt, run, "--diff-filter=U")
                if not conflicts:
                    raise RuntimeError(merged.stderr)
                launcher._check_changed_paths(conflicts, allowed)
                # ort's pre-resolution tree includes clean incoming changes outside scope.
                baseline = run(["git", "rev-parse", "AUTO_MERGE^{tree}"], cwd=wt).stdout.strip()
            else:
                baseline = run(["git", "write-tree"], cwd=wt).stdout.strip()

        engine = launcher.ENGINES[self.engine]
        prompt = launcher.brief(self.issue["number"], self.issue["title"], self.issue["body"], False, self.engine)
        prompt += f"\nFix PR #{self.pr['number']} at {head}.\n{details}\n"
        cmd = engine.command(wt, scratch / "fix.md", run(["uv", "cache", "dir"]).stdout.strip())
        # Take the run slot first, so a run that ends while this fix waits costs no fix attempt.
        # Free it when the engine exits: publication needs no engine, and other hubs share the slots.
        with ExitStack() as slot:
            fds = slot.enter_context(engine.slot())
            env = launcher.worker_env(scratch / "gh", self.engine)  # the home can change during the wait
            with self.fix_round() as label:
                try:
                    done = run(cmd, cwd=wt, env=env, input=prompt, timeout=launcher.TIMEOUT_S, pass_fds=fds)
                finally:
                    slot.close()
                if engine.json:
                    launcher.claude_report(done.stdout)
                self.live()
                branch = self.pr["headRefName"]
                if run(["git", "branch", "--show-current"], cwd=wt).stdout.strip() != branch or (
                        run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip() != head):
                    raise ValueError("worker changed branch or committed")
                if conflict:
                    if run(["git", "rev-parse", "MERGE_HEAD"], cwd=wt).stdout.strip() != self.pr["baseRefOid"]:
                        raise ValueError("merge parent changed")
                    if launcher._changed_paths(wt, run, "--diff-filter=U"):
                        raise ValueError("worker left unresolved conflicts in the index")
                run(["git", "add", "-A"], cwd=wt)
                staged = launcher._changed_paths(wt, run, "--cached", baseline)
                launcher._check_changed_paths(staged, allowed)
                if not staged and not conflict:
                    raise ValueError("fix worker made no changes")
                run(["git", "commit", "-q", "-m", f"Address {label} for PR #{self.pr['number']}"], cwd=wt)
                commit = run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                launcher._check_changed_paths(launcher._changed_paths(wt, run, baseline, commit), allowed)
                self.live()
                run(["git", "push", "origin", f"{commit}:refs/heads/{branch}"], cwd=wt)
                self.pr["headRefOid"] = commit
                self.record("push", f"{label} {commit}")

    def pause_fork(self):
        self.label("pr", "needs-owner")
        self.record("needs-owner", "fork branch changes belong to its owner")

    def perform(self, scratch):
        if self.action == "needs-owner":
            self.escalate(INVALID_REVIEW_LABELS if INVALID_REVIEW_LABELS[-1] in tags(self.pr) else FIX_LABELS)
            return
        self.live()
        if self.action == "launch":
            self.launch()
            return
        if self.pr["isCrossRepository"] and self.action in {"fork-owner", "update", "fix"}:
            self.pause_fork()
            return
        details = ""
        if self.action == "update":
            updated = run(["gh", "pr", "update-branch", str(self.pr["number"]), "--repo", self.remote],
                          cwd=self.repo, check=False)
            if not updated.returncode:
                self.record("updated", "base merged by GitHub")
                return
            _, current = self.live()
            if current["mergeable"] != "CONFLICTING" and current["mergeStateStatus"] != "DIRTY" and (
                    "conflict" not in updated.stderr.lower()):
                raise RuntimeError(updated.stderr)
            details = ("Resolve the merge conflicts with origin/main. Stage each resolution "
                       "with git add or git rm and leave the merge uncommitted.")
        if self.action == "fix":
            for check in failed(self.checks):
                path = urlsplit(check.get("details_url") or "").path
                job = re.search(r"/actions/runs/(\d+)/job/(\d+)/?$", path)
                if not job:
                    raise ValueError(f"no Actions job log for {check['name']}: {check['details_url']}")
                cmd = ["gh", "run", "view", job[1], "--repo", self.remote, "--job", job[2]]
                log = run([*cmd, "--log-failed"], cwd=self.repo).stdout
                if not log.strip():
                    log = run([*cmd, "--log"], cwd=self.repo).stdout
                if not log.strip():
                    raise ValueError(f"empty log for {check['name']}")
                details += f"{check['name']} ({check['details_url']}):\n{log}\n"
        wt = scratch / "worktree"
        self.checkout(wt)
        (scratch / "gh").mkdir()
        if self.action == "review":
            verdict = self.review(wt, scratch)
            self.live()
            if verdict["verdict"] == "approve":
                self.merge(next(c["name"] for c in self.checks if c["conclusion"] == "success"), wt)
                return
            if self.pr["isCrossRepository"]:
                self.pause_fork()
                return
            details = "Review requested changes:\n" + json.dumps(verdict["findings"], ensure_ascii=False)
            self.record("fix", details)
        self.fix(wt, scratch, details, conflict=self.action == "update")


def failed(checks):
    return [c for c in checks if c["status"] == "completed" and
            c["conclusion"] not in {"success", "neutral", "skipped"}]


def ci_state(checks):
    if failed(checks):
        return "fix", "failed checks on head"
    if (any(c["conclusion"] == "success" for c in checks)
            and all(c["status"] == "completed" for c in checks)):
        return "review", "head checks passed"
    return "wait", "waiting for completed head checks and a successful check run"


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
    return 0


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
        self.failed_launches = set()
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
                if result and job.action == "launch":
                    self.failed_launches.add(n)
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
        linked = {n for p in prs for n in refs(p, url)}
        worktrees = run(["git", "worktree", "list", "--porcelain"], cwd=self.repo).stdout
        existing = {int(n) for n in re.findall(r"(?m)^branch refs/heads/(\d+)-", worktrees)}
        retained = existing & self.failed_launches
        occupied = set(self.running) | ((existing & issues.keys()) - linked - retained)
        paths = []
        for n in occupied:
            body = self.running[n][0].issue["body"] if n in self.running else issues[n]["body"]
            try:
                reserved = launcher._allowed_paths(body)
            except ValueError:
                reserved = []
            paths.extend((n, p) for p in reserved or ["**"])
        active = bool(self.running)
        start_point = ""

        def schedule(job, reason):
            nonlocal active, start_point
            n = job.issue["number"]
            if n in occupied or len(occupied) >= self.args.max_workers:
                active = True
                job.record("wait", "worker active or at capacity")
                return
            try:
                if job.action != "needs-owner":
                    launcher._check_paths(n, job.issue["body"], paths)
            except ValueError as exc:
                job.record("skip", str(exc))
                return
            job.record(job.action, reason)
            active = True
            occupied.add(n)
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

        for pr in sorted(prs, key=lambda p: p["number"]):
            numbers = refs(pr, url)
            fixes_exhausted = FIX_LABELS[-1] in tags(pr)
            reviews_exhausted = INVALID_REVIEW_LABELS[-1] in tags(pr)
            candidates = [issues[n] for n in numbers if n in issues and "autopilot" in tags(issues[n])]
            if not candidates:
                continue
            job = Job(self.repo, remote, url, self.args.reviewer, self.log, candidates[0], "", pr,
                      engine=self.args.engine)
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
            if job.issue["number"] in self.running:
                continue
            if reviews_exhausted:
                job.action, reason = "needs-owner", "two invalid reviews"
            elif any(paused):
                job.action, reason = "needs-owner", "two fix rounds used"
            elif pr["mergeStateStatus"] in {"BEHIND", "DIRTY"} or pr["mergeable"] == "CONFLICTING":
                job.action, reason = "update", "behind or conflicting with main"
            else:
                job.checks = job.head_checks(pr)
                job.action, reason = ci_state(job.checks)
                if job.action == "fix" and fixes_exhausted:
                    job.action, reason = "needs-owner", "two fix rounds used"
                if job.action == "wait" or (job.action == "review" and pr["isDraft"]):
                    job.record("wait", f"{reason}, merge state {pr['mergeStateStatus']}")
                    active = True
                    continue
            if pr["isCrossRepository"] and job.action in {"update", "fix"}:
                job.action, reason = "fork-owner", "fork branch belongs to another repository"
            schedule(job, reason)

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
            if n in occupied:
                active = True
                job.record("wait", "worker already running")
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
    parser.add_argument("--reviewer", choices=("codex", "claude"), default="codex")
    parser.add_argument("--engine", choices=sorted(launcher.ENGINES),
                        help="engine for launches and fix rounds (default: the stack's build row)")
    parser.add_argument("--interval", type=float, default=180, help="seconds between ticks (default: 180)")
    parser.add_argument("--dry-run", action="store_true", help="print one planning tick")
    args = parser.parse_args(argv)
    if not all(math.isfinite(x) and x > 0 for x in (args.hours, args.interval, args.max_workers)):
        parser.error("hours, interval and max-workers must be positive and finite")
    try:
        args.remote, repo = owned_repo(args.repo)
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
