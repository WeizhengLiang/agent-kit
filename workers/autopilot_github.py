"""The run deadline, commands, GitHub reads, issue parsing and the audit log that every autopilot step shares."""
import json
import math
import re
import subprocess
from contextlib import contextmanager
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
OUTAGE_LIMIT_S = 60 * 60  # the longest network outage that does not stop the run. autopilot.py's usage states it too.
# The Network of an autopilot run or of one of its items. Without it, as in issue_check.py and review_eval.py, run()
# repeats nothing.
NETWORK = ContextVar("autopilot_network", default=None)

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


@contextmanager
def within(seconds):
    """Bound the run's deadline, for run() and its waits, by the given time from now."""
    token = DEADLINE.set(min(DEADLINE.get(), monotonic() + seconds))
    try:
        yield
    finally:
        DEADLINE.reset(token)


class Stale(RuntimeError):
    """Owner, scope or revision changed while an item was in flight."""


class Outage(Exception):
    """The network failed a call for longer than the limit, so the run ends. It is none of ERRORS, which some callers
    of a read take for a missing answer."""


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


def remote(cmd):
    """Whether cmd calls GitHub or origin."""
    return verb(cmd)[0] == "gh" or verb(cmd) == ("git", "push") or repeatable(cmd)


def failed_call(exc):
    """The error of the gh or git call behind exc, which can name what the call was for."""
    while type(exc) is RuntimeError and exc.__cause__:
        exc = exc.__cause__
    return exc


def unanswered(exc):
    """Whether exc is the error of a gh or git call that got no answer from GitHub or origin. An answer that refuses the
    call, such as a refused login, a refused permission or any HTTP status, is an answer."""
    if not isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)) or not remote(exc.cmd):
        return False
    if isinstance(exc, subprocess.TimeoutExpired):  # less than the full time is the end of the run or the merge wait
        return exc.timeout >= TIMEOUT_S
    stderr = str(exc.stderr or "")
    return not ANSWERED.search(stderr) and bool(NO_ANSWER.search(stderr))


def network_failure(exc):
    """Whether the network, and not an answer or the code, ended a poll or an item with exc."""
    exc = failed_call(exc)
    if unanswered(exc) and verb(exc.cmd) == ("git", "ls-remote"):
        # A failed push or merge asks origin for the present state. If origin does not answer either, the change's own
        # error tells whether the network failed it.
        change = exc.__context__
        while isinstance(change, (subprocess.CalledProcessError, subprocess.TimeoutExpired)) and repeatable(change.cmd):
            change = change.__context__
        if isinstance(change, subprocess.CalledProcessError) and remote(change.cmd):
            return unanswered(change)
        if isinstance(change, subprocess.TimeoutExpired) and isinstance(exc, subprocess.TimeoutExpired):
            return not remote(change.cmd)  # nothing tells whether origin took the push, so that stays a failure
    return unanswered(exc)


def call_name(cmd):
    """The name under which Network follows cmd. A read is the same call only with the same arguments. A change names
    another commit or text each time, and a clone another folder, so each call of their kind is the same one."""
    whole = repeatable(cmd) and verb(cmd) != ("git", "clone")
    return " ".join(map(str, cmd if whole else verb(cmd)))


class Network:
    """What the gh and git calls of the queue, or of one item, show of the network.

    A call is out from its first network failure until the same call gets an answer. An answer to another call does not
    end that: GitHub can list the issues while each read of one issue fails. Two failures of a call that are further
    apart than the limit are two outages, as nothing shows that the first one went on in between.
    """

    def __init__(self, record, *, item=False, patient=False):
        """record logs why a read waits. An item repeats a read that ran out of time at once, where the queue leaves
        it to the next poll. A patient item repeats a read for as long as an outage may last."""
        self.record, self.item, self.patient = record, item, patient
        self.answered = {}  # call: the time of its last answer. Every process on the machine reads the same clock.
        self.failed = {}  # call: the times of its first and its last failure since then, and the last error

    def heard(self, cmd):
        """Note that cmd got an answer now."""
        self.answer(call_name(cmd), monotonic())

    def answer(self, call, at):
        self.answered[call] = at
        if call in self.failed and self.failed[call][1] <= at:
            del self.failed[call]

    def fail(self, call, first, last, error):
        known = self.failed.get(call)
        if known and first - known[1] <= OUTAGE_LIMIT_S:
            first, last = min(first, known[0]), max(last, known[1])
        self.failed[call] = first, last, error

    def note(self, exc):
        """Note a network failure. Return the name of the call."""
        exc, now = failed_call(exc), monotonic()
        call = call_name(exc.cmd)
        self.fail(call, now, now, launcher.detail(exc))
        return call

    def too_long(self, call):
        first, last, _ = self.failed[call]
        return last - first > OUTAGE_LIMIT_S

    def check(self, call):
        if self.too_long(call):
            raise Outage(f"network outage of more than {OUTAGE_LIMIT_S // 60} minutes: {self.failed[call][2]}")

    def unsettled(self):
        """Whether a call that the network failed within the limit still has no answer."""
        return any(monotonic() - last <= OUTAGE_LIMIT_S for _, last, _ in self.failed.values())

    def delay(self, exc, tries):
        """Note that the network failed a call. Return the seconds before its next try, or None if the caller gets the
        error. In the queue, raise Outage once the call has been out for too long."""
        call = self.note(exc)
        if not self.item:
            self.check(call)
        if not repeatable(exc.cmd):
            return None
        if isinstance(exc, subprocess.TimeoutExpired) and (
                # A clone that was stopped leaves its folder, and origin_main() defers the item.
                not self.item or verb(exc.cmd) in (("git", "clone"), ("git", "ls-remote"))):
            return None
        if tries < len(RETRY_DELAYS_S):
            return RETRY_DELAYS_S[tries]
        return RETRY_DELAYS_S[-1] if self.patient and not self.too_long(call) else None

    def report(self, lost):
        """What the queue takes in from an item. lost says whether the network ended the item."""
        return json.dumps({"lost": lost, "answered": self.answered, "failed": self.failed})

    def take(self, report):
        """Take in an item's report. Raise Outage if one of its calls has been out for too long."""
        for call, at in report["answered"].items():
            self.answer(call, at)
        for call, failure in report["failed"].items():
            self.fail(call, *failure)
        for call in report["failed"]:
            self.check(call)


def run(cmd, **kw):
    """Run a command within the run's deadline. In an autopilot run, a read or fetch that the network failed waits and
    runs again, unless the wait would pass the deadline. A change never does: GitHub can have made it although its
    answer got lost, so the next poll reads the present state first."""
    kw.setdefault("text", True)
    kw.setdefault("check", True)
    limit, network, tries = kw.get("timeout", TIMEOUT_S), NETWORK.get(), 0
    while True:
        kw["timeout"] = min(limit, remaining())
        try:
            result = subprocess.run(cmd, capture_output=True, **kw)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if not network or not unanswered(exc):
                raise
            delay = network.delay(exc, tries)
            if delay is None or DEADLINE.get() - monotonic() <= delay:
                raise
            network.record(f"trying {' '.join(verb(cmd))} again in {delay} s: {launcher.detail(exc)}")
        else:
            if network and remote(cmd) and not result.returncode:
                network.heard(cmd)
            return result
        sleep(delay)
        tries += 1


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
