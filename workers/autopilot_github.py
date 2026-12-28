"""The run deadline, commands, GitHub reads, issue parsing and the audit log that every autopilot step shares."""
import json
import math
import re
import subprocess
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic, sleep

import run_workers as launcher


ISSUE_FIELDS = "number,title,body,state,labels,url"
PR_FIELDS = ("number,state,url,labels,headRefOid,headRefName,baseRefName,baseRefOid,"
             "isCrossRepository,isDraft,closingIssuesReferences,mergeable,mergeStateStatus,statusCheckRollup")
ERRORS = (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError)


DEADLINE = ContextVar("autopilot_deadline", default=math.inf)
# Until when run() repeats a read. Only autopilot sets it, to its run's deadline: other scripts' reads never repeat.
RETRY_UNTIL = ContextVar("autopilot_retry_until", default=-math.inf)
RETRY_WAITS_S = (5, 15, 30)  # before each repeat of a read that the network failed
READS = {("gh", "issue", "view"), ("gh", "issue", "list"), ("gh", "pr", "view"), ("gh", "pr", "list"),
         ("gh", "label", "list"), ("git", "fetch"), ("git", "ls-remote"), ("git", "clone")}
# GitHub answered: an HTTP status or a refused login.
ANSWERED = re.compile(r"\b(HTTP(/[\d.]+)?|returned error:|status code:?) \d{3}\b|gh auth login|bad credentials"
                      r"|authentication failed|permission denied|could not read (username|password)", re.I)
# What gh, git's curl and ssh print for a timeout, a failed name lookup and a reset connection.
NETWORK = re.compile(r"(?i)(handshake|connection|i/o) timeout|timeout (was reached|awaiting response)|connection reset"
                     r"|(connection|operation|resolving).* timed out|operation too slow|SSL_ERROR_SYSCALL|no such host"
                     r"|could not resolve host|failure in name resolution|(failed to connect|error connecting) to")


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


def network_failure(exc):
    """Whether exc, or the error that it wraps, is a gh or git command whose error output names a network failure."""
    failed = exc if isinstance(exc, subprocess.CalledProcessError) else exc.__cause__
    if not isinstance(failed, subprocess.CalledProcessError):
        return False
    cmd, stderr = failed.cmd, str(failed.stderr)
    remote = cmd[0] == "gh" or cmd[0] == "git" and {"fetch", "ls-remote", "clone", "push"} & set(cmd)
    return bool(remote and NETWORK.search(stderr) and not ANSWERED.search(stderr))


def run(cmd, **kw):
    """Run a command within the run's deadline. Before RETRY_UNTIL, repeat one of READS that the network failed."""
    kw.setdefault("text", True)
    kw.setdefault("check", True)
    limit = kw.pop("timeout", 60)
    waits = RETRY_WAITS_S if {tuple(cmd[:2]), tuple(cmd[:3])} & READS else ()
    for wait in (*waits, math.inf):  # RETRY_UNTIL never allows the last one
        try:
            return subprocess.run(cmd, capture_output=True, timeout=min(limit, remaining()), **kw)
        except subprocess.CalledProcessError as exc:
            if not network_failure(exc) or wait >= RETRY_UNTIL.get() - monotonic():
                raise
        sleep(wait)


def gh(repo, *args):
    return json.loads(run(["gh", *args], cwd=repo).stdout)


def tags(item):
    return {label["name"] for label in item["labels"]}


def approved(issue):
    return issue["state"] == "OPEN" and "autopilot" in tags(issue) and "needs-owner" not in tags(issue)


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
