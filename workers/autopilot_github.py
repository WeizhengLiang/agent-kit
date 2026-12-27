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
TIMEOUT_S = 60  # of each command that names no time limit of its own
RETRY_DELAYS_S = (5, 15, 30, 60)  # before each repeat of a read that the network failed
# An autopilot run sets it to a function that logs the reason of each wait for the network. Without it, as in
# issue_check.py and review_eval.py, run() repeats nothing.
WAITING = ContextVar("autopilot_waiting", default=None)

# GitHub or origin answered, whatever else the error says: an HTTP status, a GraphQL error or a refused login.
ANSWERED = re.compile(
    r"\bHTTP (?:code |error |status )?\d{3}\b|returned error: \d{3}\b|status code:? \d{3}\b|response \d{3}\b"
    r"|GraphQL: |permission denied|access denied|authentication failed|bad credentials"
    r"|could not read (?:username|password)|gh auth login|host key verification failed|repository not found", re.I)
# What gh (Go), git (curl) and ssh print when no answer came.
NO_ANSWER = re.compile(
    r"timed out|(?:handshake|i/o|connection) timeout|(?:timeout|deadline) exceeded"
    r"|no such host|could not resolve (?:host|proxy)|nodename nor servname|name or service not known"
    r"|temporary failure in name resolution|server misbehaving"
    r"|error connecting to|failed to connect to|couldn't connect to server"
    r"|connection (?:was )?(?:reset|refused|aborted|closed|lost)|connection to \S+ closed|broken pipe"
    r"|network is (?:unreachable|down)|no route to host|can't assign requested address"
    r"|\bEOF\b|empty reply from server|ssl_error_syscall|unexpected disconnect|operation too slow", re.I)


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


def verb(cmd):
    """The tool that cmd runs and its command there, such as ("git", "fetch") or ("gh", "pr", "view")."""
    tool, *words = map(str, cmd)
    if tool == "git":  # options can come first, and -c and -C take a value
        while words and words[0].startswith("-"):
            del words[:2 if words[0] in {"-c", "-C"} else 1]
    return (tool, *words[:1 if tool == "git" else 2])


def repeatable(cmd):
    """Whether cmd only reads from GitHub or fetches from origin, so that a repeat changes nothing there. Any command
    that this does not know is a change."""
    tool, *words = verb(cmd)
    if tool == "git":
        return words in (["fetch"], ["ls-remote"], ["clone"])
    if tool != "gh":
        return False
    if words[0] == "api":  # gh sends a POST once it gets a field, unless the command names the method
        options = [str(word) for word in cmd if str(word).startswith("-")]
        if "--method" in options:
            return cmd[cmd.index("--method") + 1] == "GET" and (
                set(options) <= {"--method", "-f", "--paginate", "--slurp"})
        return set(options) <= {"--jq", "--paginate", "--slurp"}
    return words[1:] in (["list"], ["view"])


def network_failure(exc):
    """Whether a gh or git call got no answer from GitHub or origin. An answer that refuses the call, such as a refused
    login, a refused permission or any HTTP status, is no network failure."""
    while type(exc) is RuntimeError and exc.__cause__:  # an error that names what the failed call was for
        exc = exc.__cause__
    if isinstance(exc, subprocess.TimeoutExpired):
        # A small read that got its full time. A clone or a job log can be too large for the limit. The callers of
        # git ls-remote decide what its timeout means: origin_main() defers the item, and after a push whose result is
        # unknown it stays a failure.
        return exc.timeout >= TIMEOUT_S and repeatable(exc.cmd) and (
            verb(exc.cmd) == ("git", "fetch") or verb(exc.cmd)[0] == "gh" and verb(exc.cmd)[1] != "run")
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    remote = verb(exc.cmd)[0] == "gh" or verb(exc.cmd) == ("git", "push") or repeatable(exc.cmd)
    stderr = str(exc.stderr or "")
    return remote and not ANSWERED.search(stderr) and bool(NO_ANSWER.search(stderr))


def run(cmd, **kw):
    """Run a command within the run's deadline. In an autopilot run, a read or fetch that the network failed waits and
    runs again, unless the wait would pass the deadline. A change never does: GitHub can have made it although its
    answer got lost, so the next poll reads the present state first. Neither does a command that ran out of time, which
    already waited: the next poll repeats it."""
    kw.setdefault("text", True)
    kw.setdefault("check", True)
    limit, waiting = kw.get("timeout", TIMEOUT_S), WAITING.get()
    delays = iter(RETRY_DELAYS_S if waiting and repeatable(cmd) else ())
    while True:
        kw["timeout"] = min(limit, remaining())
        try:
            return subprocess.run(cmd, capture_output=True, **kw)
        except subprocess.CalledProcessError as exc:
            delay = next(delays, None)
            if delay is None or not network_failure(exc) or DEADLINE.get() - monotonic() <= delay:
                raise
            waiting(f"trying {' '.join(verb(cmd))} again in {delay} s: {exc.stderr}")
        sleep(delay)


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
