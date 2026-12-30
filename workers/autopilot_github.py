"""The run deadline, commands, GitHub reads, issue parsing and the audit log that every autopilot step shares."""
import json
import math
import re
import subprocess
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic

import run_workers as launcher


ISSUE_FIELDS = "number,title,body,state,labels,url"
PR_FIELDS = ("number,state,url,labels,headRefOid,headRefName,baseRefName,"
             "isCrossRepository,isDraft,closingIssuesReferences,mergeable,mergeStateStatus,statusCheckRollup")
ERRORS = (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError)
READS = {("gh", "issue", "view"), ("gh", "issue", "list"), ("gh", "pr", "view"), ("gh", "pr", "list"),
         ("gh", "label", "list"), ("gh", "repo", "view"), ("git", "fetch"), ("git", "ls-remote"), ("git", "clone")}
# The gh api options that set a method, a field or an input. A value can be attached, and -i can come first: -iXPOST.
API_WRITE = re.compile(r"-i*[XfF]|--(method|field|raw-field|input)(=|$)")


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


def is_read(cmd):
    if cmd[:2] == ["gh", "api"]:
        return not any(API_WRITE.match(arg) for arg in cmd[2:])
    return tuple(cmd[:2]) in READS or tuple(cmd[:3]) in READS


def run(cmd, **kw):
    """Run cmd by the run's deadline. A read runs again after a short network failure."""
    kw.setdefault("text", True)
    kw.setdefault("check", True)
    limit = kw.pop("timeout", 60)

    def step(**group):
        return subprocess.run(cmd, capture_output=True, timeout=min(limit, remaining()), **kw, **group)
    if cmd[:2] != ["git", "push"]:
        return launcher.retry(step, DEADLINE.get()) if is_read(cmd) else step()
    # Git's transport outlives a killed Git. So a push runs in the process group of a guard, which kills the group when
    # its stdin closes: after the push, at the time limit, or when the coordinator kills this process.
    with subprocess.Popen(["/bin/sh", "-c", "read _; kill -9 0"], stdin=subprocess.PIPE, process_group=0) as guard:
        return step(process_group=guard.pid)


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
