"""Run several workers in parallel, one per GitHub issue.

Usage: python workers/run_workers.py --repo DIR ISSUE [ISSUE ...] [--engine claude|codex] [--pstack ISSUE]
       [--dry-run] [--allow-overlap] [--fast]

Use the issue form's Allowed paths field or an "Allowed paths:" line in older issues.
Separate globs with commas or spaces. Backticks can quote a path containing either.
Use *, ?, and bracket classes within a name, and ** for recursive directory matching.

Before it starts any worker, the launcher reads the repo's active work: issues with a running worker (as
workers/issue_check.py finds them), an open PR that closes them, or another launch of the repo that holds them.
It refuses the whole launch, dry runs too, and names each refused issue: one whose Blocked by field names an issue
that is still open, one that is active itself, and one whose Allowed paths overlap those of an active issue, open or
closed, or of another issue in the launch. An active issue reserves the paths of its current body and of the body
its launch started from. One that cannot be read or names no readable Allowed paths reserves every path.
--allow-overlap skips only the Allowed paths checks. A launch reads its issues, checks them and claims them under one
lock per repo, and keeps its claim until it ends, so of two launches started at once only one can pass the check for
an overlapping issue. A PR that a launch opens holds its issue, with the body its worker started from, after the
launch ends and until the PR closes. A dry run only reads these reservations: it creates and removes no file.
A blocker whose state cannot be read refuses its issue, and the launch still names every other refusal.

The runner fetches origin/<base> (default main) once before starting workers. Each worker gets a fresh
worktree on branch <n>-<slug> at that commit and one engine run. The stack's build row names the default
engine. Claude Code runs `claude -p` in the worker Claude home (sandboxed Bash, network on, user settings
only, a temp folder of its own), with at most claude_max_workers runs at once across all hubs. A Claude launch
takes its run slot before it creates the worktree. After the fetch and that wait, and right before it creates the
worktree, each launch stops if its issue's state or body changed, or if the active work and blockers, checked again,
now refuse it.
Codex runs `codex exec` under the worker home's agent-kit-worker permission profile (writes to the worktree and
the uv cache, network on, no reads of credential stores) with the model that the launch resolves: the newest
listed model in the worker home's model cache when the build row says "latest".
Codex runs on the normal tier, or in fast mode with --fast, which Claude launches refuse.
The worker leaves its changes uncommitted. Then this script commits them, pushes the branch and opens a PR
that closes the issue. The owner merges.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory, mkstemp
from time import monotonic
from types import MappingProxyType

if __package__:
    from .new_hub import ERRORS, detail, owned_repo, worktree_root
    from . import setup_claude_home as claude_home, setup_codex_home as codex_home
    # autopilot_github, whose blockers() the launch checks use, imports this module by its script name.
    sys.modules.setdefault("run_workers", sys.modules[__name__])
else:
    from new_hub import ERRORS, detail, owned_repo, worktree_root
    import setup_claude_home as claude_home
    import setup_codex_home as codex_home

HomeNotReady = codex_home.HomeNotReady
HEADER = """Read any documents the issue names. Edit only its allowed paths.
Do not seek GitHub access, commit, push, merge or open pull requests.
Write tests first where practical. Run the project's tests and lint if available.
Briefly report changes, commands, results and open questions.

The owner explicitly requests and allows one Codex usage-limit reset per task, when Codex reports that 1% or less
of the weekly limit is left. Use it only in that case, never more than once per task. Report its use in your
report for the PR, with the remaining percentage that Codex reported.

Issue #{n}: {title}

{body}
"""
TIMEOUT_S = 3 * 60 * 60
PR_BODY_MAX = 65_536  # GitHub refuses a PR body of more characters
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
# Instruction files Claude Code loads from every folder above its working directory.
INHERITED_GUIDES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/rules/**")
NO_CLAUDE_FAST = ("--fast needs --engine codex. Claude fast mode is billed as extra usage credits, "
                  "so Claude workers never use it.")
# Claude Code keeps its temp folder at $CLAUDE_CODE_TMPDIR/claude-<uid>, and its sandboxed commands may write there.
# By default that is /tmp/claude-<uid>, which every Claude run of the user shares. Claude Code also gives its
# sandboxed commands that folder as TMPDIR when the path of the run's claude-<uid> folder is too long for Unix sockets.
# Claude Code 2.1.349 gave them /tmp/claude-<uid> for /private/tmp/agent-kit-run-<8 characters>/claude-<uid>, 46 bytes.
# So each run's folder has a short name directly in /tmp, 35 bytes with claude-501.
RUN_TMP_ROOT = "/tmp"
# A process in a session of its own makes a run's temp folder in argv[1] and prints its path. It removes the folder
# when its stdin ends: when every process that holds the pipe's other end closes it or ends, even by SIGKILL. Those
# are the process that started it and the Claude run that it passes the pipe to. At its deadline, autopilot kills each
# job's whole process group, Claude run included, and the helper is not in it.
TMP_KEEPER = """import sys, tempfile
with tempfile.TemporaryDirectory(prefix="ak-", dir=sys.argv[1], ignore_cleanup_errors=True) as folder:
    print(folder, flush=True)
    sys.stdin.buffer.read()
"""

Run = Callable[..., subprocess.CompletedProcess]
# What a failed command, a file that cannot be read, or output of an unexpected form raises.
FAILURES = (subprocess.SubprocessError, OSError, KeyError, ValueError)


def slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-")


def codex_cmd(worktree: Path, result: Path, uv_cache: str, fast: bool = False) -> list[str]:
    """No -s: Codex would then ignore the worker profile and use its older sandbox, which reads every file."""
    return [
        "codex", "exec",
        # The worker home's profile writes the worktree and the uv cache, reaches the network and cannot read
        # the credential stores. A -c value outranks a trusted checkout's .codex/config.toml, but its sandbox_mode
        # would still make Codex ignore the profile, so the engine's folder_ready refuses such a checkout.
        "-c", f"default_permissions={json.dumps(codex_home.PROFILE)}",
        # Workers run on the normal tier unless the launch passes --fast, because fast mode spends the plan's
        # allowance faster.
        "-c", f'service_tier="{"fast" if fast else "default"}"',
        # Each launch resolves the model, so a "latest" build model follows the home's model cache.
        "-c", f"model={json.dumps(codex_home.run_model())}",
        "--add-dir", uv_cache,
        "-C", str(worktree),
        "-o", str(result),
        "-",
    ]


def claude_cmd(worktree: Path, result: Path, uv_cache: str, fast: bool = False) -> list[str]:
    """The worker home's settings hold the sandbox and permissions. The checkout supplies no settings."""
    if fast:
        raise ValueError(NO_CLAUDE_FAST)
    row = codex_home.engine_row(codex_home.load_stack(), "claude-code")
    hub_guides = [f"{folder}/{name}" for folder in worktree.parents if folder != folder.parent
                  for name in INHERITED_GUIDES]
    # The uv cache is only a write grant. An added directory would also load the CLAUDE.md files in it,
    # so one build could leave instructions for the next.
    settings = {"claudeMdExcludes": hub_guides, "sandbox": {"filesystem": {"allowWrite": [uv_cache]}}}
    return [
        "claude", "-p",
        "--strict-mcp-config",
        "--no-session-persistence",
        # A run ends with several results when a background subagent or a scheduled reminder wakes it after
        # a reply. json prints only the last result. stream-json, which needs --verbose, prints them all.
        "--output-format", "stream-json", "--verbose",
        "--model", row["model"],
        "--effort", row["effort"],
        # Project and local settings could turn the sandbox off or add hooks, so load only the home's.
        "--setting-sources", "user",
        "--settings", json.dumps(settings),
        # With CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD, this loads the repository's own CLAUDE.md,
        # which user-only setting sources would skip.
        "--add-dir", str(worktree),
        # workers/issue_check.py finds a running build by this worktree path.
        "--name", str(worktree),
    ]


def claude_environ(home: Path) -> dict[str, str]:
    return dict(claude_home.run_environ(home), CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD="1")


@contextmanager
def claude_scratch() -> Iterator[tuple[tuple[int, ...], dict[str, str]]]:
    """Make a temp folder for one Claude run. Yield the descriptor that keeps it and the variables that give it to the
    run, and remove it once this context and the run that got the descriptor have both ended.

    Only the user can open the folder. Another run's sandbox lets it write only its own folder. TMP_KEEPER holds
    the folder, so it also goes when this process or the run ends without cleanup, and it stays while the run goes on
    after this process ends. A folder that cannot be removed in full stays, and does not fail a finished run.
    Claude Code makes its own folder, claude-<uid>, in the run's folder, and the sandbox lets the run's commands write
    there. Those commands see CLAUDE_TMPDIR set to their TMPDIR, and the open-source sandbox runtime takes TMPDIR from
    CLAUDE_TMPDIR, so CLAUDE_TMPDIR names claude-<uid> too.
    """
    keeper = subprocess.Popen([sys.executable, "-I", "-c", TMP_KEEPER, RUN_TMP_ROOT], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, cwd="/", start_new_session=True)
    try:
        with keeper.stdout:
            folder = keeper.stdout.readline().strip()
        if not folder:
            raise OSError(f"cannot make a temp folder in {RUN_TMP_ROOT}")
        folder = os.path.realpath(folder)
        variables = {"TMPDIR": folder, "CLAUDE_CODE_TMPDIR": folder,
                     "CLAUDE_TMPDIR": os.path.join(folder, f"claude-{os.getuid()}")}
        yield (keeper.stdin.fileno(),), variables
    finally:
        keeper.stdin.close()
        keeper.wait()


@contextmanager
def claude_tmp() -> Iterator[dict[str, str]]:
    """Yield only the variables of claude_scratch(), for a process that holds the folder itself and starts no run."""
    with claude_scratch() as (_, variables):
        yield variables


@dataclass(frozen=True)
class Engine:
    tool: str  # the stack.toml tool of its build row
    label: str  # how commit messages and PR bodies name the run
    environ: Callable[[Path], dict[str, str]]  # the process environment for a run in this worker home
    pstack: str  # starts a brief in poteto-mode
    ready: Callable[..., Path]  # returns the worker home or raises HomeNotReady
    slot: Callable[[], AbstractContextManager[tuple[int, ...]]]  # descriptors that hold a run slot
    queued: bool  # a launch can wait for its slot, so work() with no recheck reads the issue again after the wait
    # (descriptors that keep it, variables) of a run's own temp folder
    scratch: Callable[[], AbstractContextManager[tuple[tuple[int, ...], dict[str, str]]]]
    # (run folder, checkout): raises HomeNotReady when the run must not start there. For Claude, git in either names a
    # credential store that the home lets the run read: the coordinator fetches in the checkout. For Codex, the home
    # of the run slot that the caller holds lets Codex load a .codex/config.toml that keeps the run from the permission
    # profiles.
    folder_ready: Callable[..., None]
    command: Callable[..., list[str]]  # (worktree, result, uv cache, fast=False) -> argv
    json: bool  # prints stream-json events on stdout


# The worker homes of the run slots that this thread holds, by engine: each the home that its slot checked, which its
# run's environment names. stack.toml can name another home by the time a caller checks the run's folder.
SLOT_HOMES: ContextVar[Mapping[str, Path]] = ContextVar("slot_homes", default=MappingProxyType({}))


def codex_folder_ready(folder: Path, *checkouts: Path) -> None:
    """Check folder for a Codex run in the home of the Codex run slot that this thread holds, else in the stack's."""
    codex_home.require_profiles_apply(folder, *checkouts, home=SLOT_HOMES.get().get("codex"))


ENGINES = {
    "claude": Engine("claude-code", "claude -p", claude_environ, "/pstack:poteto-mode\n\n",
                     claude_home.require_ready_home, claude_home.slot, True, claude_scratch,
                     claude_home.require_denied_stores, claude_cmd, json=True),
    "codex": Engine("codex", "codex exec", codex_home.environ, "$pstack:poteto-mode\n\n",
                    codex_home.require_ready_home, lambda: nullcontext(()), False, lambda: nullcontext(((), {})),
                    codex_folder_ready, codex_cmd, json=False),
}


def default_engine() -> str:
    tool = codex_home.pinned_row(codex_home.load_stack(), job="build").get("tool")
    names = [name for name, engine in ENGINES.items() if engine.tool == tool]
    if not names:
        raise ValueError(f"the build row's tool {tool!r} is not a worker engine")
    return names[0]


def passed_model(cmd: list[str]) -> str:
    """The model a worker command passes, with Claude's --model or Codex's -c model=."""
    for flag, value in zip(cmd, cmd[1:]):
        if flag == "--model":
            return value
        if flag == "-c" and value.startswith("model="):
            return json.loads(value.removeprefix("model="))
    raise ValueError("the worker command passes no model")


def brief(n: int, title: str, body: str, pstack: bool, engine: str) -> str:
    text = HEADER.format(n=n, title=title, body=body.strip())
    return ENGINES[engine].pstack + text if pstack else text


def claude_report(path: Path) -> list[dict]:
    """Return the results among the stream-json lines that `claude -p` printed to path, in order.

    The other events can hold whole tool outputs, so read one line at a time and keep only the results.
    A line ends only at "\\n": a JSON string can hold U+2028, U+0085 and other characters where
    str.splitlines() also ends one.

    Raise ValueError unless there is a result and every result succeeded. Claude can exit 0 with is_error
    set, for example after its turn limit, so the exit status alone does not show success.
    """
    results = []
    with path.open(encoding="utf-8", newline="\n") as lines:
        for line in lines:
            if not line.isspace():
                event = json.loads(line)
                if isinstance(event, dict) and event.get("type") == "result":
                    results.append(event)
    if not results or any(r.get("is_error") or not isinstance(r.get("result"), str) for r in results):
        raise ValueError("claude returned no successful result")
    return results


def worker_report(texts: list[str], picks: Iterable[int]) -> str:
    """The report texts at picks. Several results get headings that number them among all results."""
    if len(texts) == 1:
        return texts[0]
    return "\n\n".join(f"### Result {i + 1} of {len(texts)}\n\n{texts[i].strip()}" for i in picks)


def pr_body(head: str, texts: list[str], saved: str) -> str:
    """head and then the worker report, within GitHub's PR body limit.

    Show every result if they fit. Otherwise show the longest result and the last one, cut at the limit if
    they still do not fit, and add a note that `saved` holds the whole report.
    """
    report = worker_report(texts, range(len(texts)))
    if len(head + report) <= PR_BODY_MAX:
        return head + report
    longest = max(range(len(texts)), key=lambda i: len(texts[i].strip()))
    report = worker_report(texts, sorted({longest, len(texts) - 1}))
    note = f"\n\n(Shortened to fit GitHub's PR body limit. The launcher's {saved} holds the whole report.)"
    return head + report[:PR_BODY_MAX - len(head + note)] + note


def claude_result(raw: Path, result: Path, seconds: float) -> tuple[list[str], str]:
    """Save every result text of Claude's run, in order, as the worker report.

    Return the result texts and the PR's usage line. Each result's duration_ms, num_turns and usage cover
    only its own part of the run. modelUsage, total_cost_usd and subagent_stats cover the whole session,
    so the line takes those from the last result, adds up the turns, and takes the run's wall time.
    """
    try:
        results = claude_report(raw)
    except ValueError as exc:
        raise ValueError(f"{exc}, see {raw}") from exc
    texts = [r["result"] for r in results]
    result.write_text(worker_report(texts, range(len(texts))), encoding="utf-8")
    last = results[-1]
    models = list((last.get("modelUsage") or {}).values())
    cached = sum(m.get("cacheReadInputTokens", 0) for m in models)
    read = cached + sum(m.get("inputTokens", 0) + m.get("cacheCreationInputTokens", 0) for m in models)
    written = sum(m.get("outputTokens", 0) for m in models)
    turns = f"{sum(r.get('num_turns', 0) for r in results)} turns"
    if len(results) > 1:
        turns += f" in {len(results)} results"
    agents = (last.get("subagent_stats") or {}).get("spawned", 0)
    usage = (f"Worker usage: {seconds / 60:.1f} min, {turns}, {read:,} input tokens ({cached:,} cache reads), "
             f"{written:,} output tokens, ${last.get('total_cost_usd', 0):.2f} estimated cost, {agents} subagents.")
    return texts, usage


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("text", True)
    return subprocess.run(cmd, capture_output=True, **kw)


def worker_env(gh_config: str | Path, engine: str, home: Path | None = None) -> dict[str, str]:
    """The environment of a run in home, by default the worker home after its check, with no GitHub login."""
    spec = ENGINES[engine]
    env = spec.environ(spec.ready() if home is None else home)
    env["GH_CONFIG_DIR"] = str(gh_config)
    for key in TOKEN_VARS:
        env.pop(key, None)
    return env


@contextmanager
def run_slot(gh_config: str | Path, engine: str) -> Iterator[tuple[tuple[int, ...], dict[str, str]]]:
    """Wait for a run slot. Yield the descriptors to pass to the run and the run's environment, with a temp folder of
    the run's own. The descriptors keep the slot and the folder while the run goes on after this process ends.

    The home can change during the wait, so the slot checks it after the wait. A folder check during the slot reads
    that home (SLOT_HOMES). At the end the slot is freed before the temp folder goes: other hubs share the slots, and a
    large folder takes a while to remove.
    """
    spec = ENGINES[engine]
    with ExitStack() as tmp:
        with spec.slot() as fds:
            home = spec.ready()
            env = worker_env(gh_config, engine, home)
            kept, variables = tmp.enter_context(spec.scratch())
            held = SLOT_HOMES.set(SLOT_HOMES.get() | {engine: home})
            try:
                yield fds + kept, env | variables
            finally:
                SLOT_HOMES.reset(held)


class IssueChanged(ValueError):
    """The issue changed after its launch read it, before the launch created its worktree."""


def _read_issue(n: int, repo: Path, run: Run) -> dict[str, str]:
    cmd = ["gh", "issue", "view", str(n), "--json", "title,body,state"]
    return json.loads(run(cmd, cwd=repo, check=True).stdout)


def _check_unchanged(n: int, issue: dict[str, str], repo: Path, run: Run,
                     waited: str = "waited for a run slot") -> None:
    current = _read_issue(n, repo, run)
    changed = [key for key in ("state", "body") if current[key] != issue[key]]
    if changed:
        raise IssueChanged(f"issue #{n}'s {' and '.join(changed)} changed while this launch {waited}. "
                           "It created no worktree. Launch it again to work from the current issue")


def _allowed_paths(body: str) -> list[str]:
    heading = re.search(r"(?im)^### Allowed paths[ \t]*\r?$", body)
    if heading:
        field = re.split(r"(?m)^#{1,6}[ \t]", body[heading.end():], maxsplit=1)[0].strip()
        values = [re.sub(r"(?i)^Allowed paths[ \t]*:", "", field).strip()]
    else:
        values = re.findall(r"(?im)^[ \t]*Allowed paths[ \t]*:(.*)$", body)

    paths = []
    for value in values:
        if value.strip() == "_No response_":
            continue
        words = shlex.shlex(value, posix=True)
        words.whitespace_split = True
        words.whitespace += ","
        words.quotes += "`"
        words.commenters = words.escape = ""
        paths.extend(word for word in words if word)
    if values and not paths:
        raise ValueError("supply repo-relative globs in Allowed paths:")
    for pattern in paths:
        if posixpath.isabs(pattern) or posixpath.normpath(pattern).split("/")[0] == "..":
            raise ValueError(f"Allowed paths: use a repo-relative glob in place of {pattern!r}")
    return paths


def _globs_intersect(left: list[str], right: list[str], star: str, compatible: Callable[[str, str], bool],
                     *, literal_left: bool = False) -> bool:
    """Walk pairs of token positions. A star can advance empty or consume a unit and stay."""
    pending = [(0, 0)]
    seen = set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(left) and j == len(right):
            return True
        left_star = not literal_left and i < len(left) and left[i] == star
        right_star = j < len(right) and right[j] == star
        if left_star:
            pending.append((i + 1, j))
        if right_star:
            pending.append((i, j + 1))
        if i < len(left) and j < len(right) and compatible(left[i], right[j]):
            pending.append((i if left_star else i + 1, j if right_star else j + 1))
    return False


# One fnmatch token. In a bracket class the first ']' after '[' or '[!' is literal.
CHAR_TOKEN = re.compile(r"\[(?:!.|[^!])[^]]*\]|.", re.DOTALL)


def _chars_overlap(left: str, right: str) -> bool:
    if len(left) == 1 and left not in "*?":
        return fnmatchcase(left, right)
    if len(right) == 1 and right not in "*?":
        return fnmatchcase(right, left)
    # Class membership can change only at a range boundary or just after it.
    candidates = {1, ord("/") + 1}
    for char in left + right:
        candidates.update((ord(char), ord(char) + 1))
    return any(fnmatchcase(chr(n), left) and fnmatchcase(chr(n), right)
               for n in candidates if 0 < n <= sys.maxunicode and n != ord("/"))


def _segments_overlap(left: str, right: str) -> bool:
    return _globs_intersect(CHAR_TOKEN.findall(left), CHAR_TOKEN.findall(right), "*", _chars_overlap)


def _parts(pattern: str) -> list[str]:
    if pattern.endswith("/"):
        pattern += "**"
    parts = posixpath.normpath(pattern).strip("/").split("/")
    if parts[-1] == "**":
        parts.append("*")  # A trailing globstar must reach a file below this directory.
    return parts


def _check_paths(n: int, body: str, previous: list[tuple[int, str]]) -> None:
    paths = _allowed_paths(body)
    if not paths:
        raise ValueError("parallel runs require a non-empty Allowed paths: line")
    for path in paths:
        for other, pattern in previous:
            if _globs_intersect(_parts(path), _parts(pattern), "**", _segments_overlap):
                raise ValueError(f"allowed path {path} overlaps #{other}'s {pattern}")
    previous.extend((n, path) for path in paths)


# Each active issue: why it is active, and the bodies whose Allowed paths it reserves, None for one GitHub cannot show.
Active = dict[int, tuple[str, list[str | None]]]


def active_overlaps(n: int, body: str, active: Active) -> Iterator[str]:
    """Yield one message for each active issue, other than n, whose reserved paths body's Allowed paths collide with.

    workers/issue_check.py active_work finds the active issues. A body that cannot be read or names no readable
    Allowed paths can change any path, so it collides with every issue, as autopilot reserves ** for it.
    """
    for other, (why, bodies) in sorted(active.items()):
        if other == n:
            continue
        for reserved_body in bodies:
            try:
                reserved = [] if reserved_body is None else _allowed_paths(reserved_body)
            except ValueError:
                reserved = []
            if not reserved:
                unread = "cannot be read" if reserved_body is None else "names no readable Allowed paths"
                yield f"#{other} {unread}, so it reserves every path (#{other} has {why})"
                break
            try:
                _check_paths(n, body, [(other, path) for path in reserved])
            except ValueError as exc:
                yield f"{exc} (#{other} has {why})"
                break


def _checks():
    """issue_check and autopilot_github, which import this module, so they load once it has."""
    if __package__:
        from . import autopilot_github, issue_check
    else:
        import autopilot_github
        import issue_check
    return issue_check, autopilot_github


def _refusals(n: int, body: str, open_issues: Collection[int], active: Active, state: Callable[[str], str],
              previous: list[tuple[int, str]] | None, *, allow_overlap: bool) -> list[str]:
    """Why issue n must not start: an open blocker, its own active work, or Allowed paths that overlap those of
    an active issue or of the launch's earlier issues. previous holds the latter, or is None for a single issue.
    state(ref) returns the state of an issue that open_issues does not list. A blocker whose state it cannot read
    refuses the issue too, and the other blockers and checks still count.
    """
    blockers = _checks()[1].blockers
    reasons = []
    try:
        refs = blockers(body)
    except ValueError as exc:
        refs, reasons = [], [str(exc)]
    for ref in refs:
        label = f"{'#' * ref.isdigit()}{ref}"
        try:
            if (ref.isdigit() and int(ref) in open_issues) or state(ref) != "CLOSED":
                reasons.append(f"blocked by {label}, which is still open")
        except FAILURES as exc:
            reasons.append(f"cannot read the state of blocker {label}: {_why(exc)}")
    if n in active:
        reasons.append(f"#{n} already has {active[n][0]}")
    if not allow_overlap:
        reasons += active_overlaps(n, body, active)
    if not allow_overlap and previous is not None:
        try:
            _check_paths(n, body, previous)
        except ValueError as exc:
            reasons.append(str(exc))
    return reasons


def launch_folder(repo: Path) -> Path:
    """The folder of the repository's launch lock and of what its launches hold, inside the worker directories."""
    folder = worktree_root(repo) / "logs" / "launches"
    if folder.resolve() != folder:
        raise ValueError(f"{folder} points outside the worker directories for {repo}")
    return folder


@contextmanager
def launch_lock(folder: Path, preview: bool = False) -> Iterator[None]:
    """Hold the repository's launch lock, in the launch folder.

    A launch reads, checks and claims its issues under this lock, so a second launch of the repository sees the
    first one's issues before their workers show up in `ps` or open PRs. A preview shares the lock, to read whole
    reservations, and creates no file: before the repository's first launch there is no lock and nothing to read.
    """
    lock = folder / "lock"
    if preview and not os.path.lexists(lock):
        yield
        return
    if not preview:
        folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, (os.O_RDONLY if preview else os.O_RDWR | os.O_CREAT) | os.O_NOFOLLOW, 0o600)
    mode = fcntl.LOCK_SH if preview else fcntl.LOCK_EX
    try:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            print("waiting for another launch in this repository to check its issues", file=sys.stderr, flush=True)
            fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


@contextmanager
def claim(folder: Path, bodies: dict[int, str]) -> Iterator[Path]:
    """Claim these issues, with the bodies their workers start from, until the launch ends. Hold the launch lock.

    The launch keeps its claim file locked, so the claim also ends when the launch ends without cleanup.
    """
    fd, path = mkstemp(prefix="claim-", suffix=".json", dir=folder)
    with open(fd, "w", encoding="utf-8") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX)
            json.dump({"pid": os.getpid(), "issues": bodies}, file)
            file.flush()
            yield Path(path)
        finally:
            # While the file is still locked, so no launch takes this claim for one left behind.
            Path(path).unlink(missing_ok=True)


def hold_new_pr(folder: Path, n: int, pr: int, body: str) -> None:
    """Hold issue n, with the body its worker started from, for its new PR after the launch ends. Hold the lock.

    GitHub can list a new PR, or link it to its issue, some time after it opens, and the owner can edit the issue's
    Allowed paths while the PR is open. The checks of active work drop the hold once the PR is no longer open.
    """
    fd, staged = mkstemp(prefix=".opened-", dir=folder)
    with open(fd, "w", encoding="utf-8") as file:
        json.dump({"issue": n, "body": body}, file)
    os.replace(staged, folder / f"opened-{pr}.json")


def reservations(folder: Path, own: Path | None, clean: bool) -> list[tuple[int, str, str, int | None]]:
    """What other launches hold, as (issue, why, the body its worker starts from, PR). Hold the launch lock.

    A launch in progress claims its issues, with no PR. A new PR holds its issue after its launch ended, until it
    is no longer open. A claim file that no launch holds locked is left from a launch that ended without cleanup: it
    holds nothing, and a clean check removes it.
    """
    held = []
    for path in sorted(folder.glob("claim-*.json")):
        if path == own:
            continue
        try:
            file = path.open(encoding="utf-8")
        except FileNotFoundError:  # its launch ended
            continue
        with file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                launch = json.load(file)
                why = f"a launch in progress in process {launch['pid']}"
                held += [(int(n), why, body, None) for n, body in launch["issues"].items()]
            else:
                if clean:
                    path.unlink(missing_ok=True)
    for path in sorted(folder.glob("opened-*.json")):
        pr = int(path.stem.removeprefix("opened-"))
        opened = json.loads(path.read_text(encoding="utf-8"))
        held.append((opened["issue"], f"new PR #{pr}", opened["body"], pr))
    return held


def _changed_paths(wt: Path, run: Run, *revisions: str) -> list[str]:
    diff = run(["git", "diff", *revisions, "--name-only", "--no-renames", "--ignore-submodules=none", "-z", "--"],
               cwd=wt, check=True, text=False)
    return os.fsdecode(diff.stdout).split("\0")[:-1]


def _check_changed_paths(paths: list[str], allowed: list[str]) -> None:
    patterns = [_parts(pattern) for pattern in allowed]
    for path in paths:
        parts = path.split("/")
        if not any(_globs_intersect(parts, pattern, "**", fnmatchcase, literal_left=True) for pattern in patterns):
            raise ValueError(f"{path!r} is outside Allowed paths: {', '.join(allowed)}")


def work(n: int, repo: Path, pstack: bool, dry: bool, run: Run = _run, base: str = "main",
         *, start_point: str, engine: str, issue: dict[str, str] | None = None, fast: bool = False,
         recheck: Callable[[], None] | None = None) -> str:
    """Run one worker from issue to PR. Returns one summary line.

    Once it has its run slot, and before it creates the worktree, a launch calls recheck, which raises if the
    launch must no longer start. Without recheck, a launch that can wait for its run slot reads the issue again
    after the wait.
    """
    spec = ENGINES[engine]
    if issue is None:
        issue = _read_issue(n, repo, run)
    if issue["state"] != "OPEN":
        return f"#{n}: skipped, issue is {issue['state']}"
    allowed = _allowed_paths(issue["body"])
    branch = f"{n}-{slug(issue['title'])}"
    root = worktree_root(repo)
    wt, logs = root / branch, root / "logs"
    result, log, raw = logs / f"{n}.result.md", logs / f"{n}.log", logs / f"{n}.jsonl"
    uv_cache = run(["uv", "cache", "dir"], check=True).stdout.strip()
    cmd = spec.command(wt, result, uv_cache, fast=fast)
    model = passed_model(cmd)
    tier = ", fast mode" if fast else ""  # the log and the usage line mark a fast run, to compare its usage
    if dry:
        return f"#{n}: would run in {wt} on {branch} from {start_point}: {shlex.join(cmd)}"

    # Wait for a run slot before creating the branch and worktree, so a launch that ends in the queue leaves nothing
    # behind. Check the home, the issue and the active work again after the wait, and after the fetch for an engine
    # with no queue: they can change meanwhile.
    with TemporaryDirectory(prefix="worker-gh-") as gh_config, run_slot(gh_config, engine) as (fds, env):
        if recheck:
            recheck()
        elif spec.queued:
            _check_unchanged(n, issue, repo, run)
        logs.mkdir(parents=True, exist_ok=True)
        run(["git", "worktree", "add", "-q", "-b", branch, str(wt), start_point], cwd=repo, check=True)
        try:
            # git reads the repository's settings and the conditional includes that match the worktree, where this
            # launcher pushes, or the checkout, where it fetched.
            spec.folder_ready(wt, repo)
        except HomeNotReady:  # a failed removal must not hide the refusal, which stops autopilot
            run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=False)
            run(["git", "branch", "-D", branch], cwd=repo, check=False)
            raise
        text = brief(n, issue["title"], issue["body"], pstack, engine)
        (logs / f"{n}.brief.md").write_text(text, encoding="utf-8")
        with (log.open("w", encoding="utf-8") as out,
              raw.open("w", encoding="utf-8") if spec.json else nullcontext(out) as stdout):
            out.write(f"Worker model: {model}{tier}\n")
            out.flush()  # before the engine writes to the same file
            started = monotonic()
            done = subprocess.run(cmd, cwd=wt, env=env, input=text, stdout=stdout,
                                  stderr=subprocess.STDOUT if stdout is out else out,
                                  text=True, timeout=TIMEOUT_S, pass_fds=fds)
            seconds = monotonic() - started
    if done.returncode != 0:
        return f"#{n}: {engine} exited {done.returncode}, see {log}"
    if spec.json:
        texts, usage = claude_result(raw, result, seconds)
    else:
        usage = f"Worker usage: {seconds / 60:.1f} min, model {model}{tier}."

    current = run(["git", "branch", "--show-current"], cwd=wt, check=True).stdout.strip()
    head, initial = run(["git", "rev-parse", "HEAD", f"{start_point}^{{commit}}"],
                        cwd=wt, check=True).stdout.splitlines()
    if current != branch or head != initial:
        raise ValueError(f"leave changes uncommitted on branch {branch} at {initial}")
    run(["git", "add", "-A"], cwd=wt, check=True)
    staged = _changed_paths(wt, run, "--cached")
    if not staged:
        return f"#{n}: {engine} made no changes, see {result}"
    if allowed:
        _check_changed_paths(staged, allowed)

    mode = spec.label + (", pstack poteto-mode" if pstack else "")
    run(["git", "commit", "-q", "-m", f"{issue['title']} (#{n})\n\nWorker: {mode}."], cwd=wt, check=True)
    if allowed:
        _check_changed_paths(_changed_paths(wt, run, initial, branch), allowed)
    run(["git", "push", "-q", "-u", "origin", branch], cwd=wt, check=True)
    head = f"Closes #{n}.\n\nWorker: {mode}.\n\n{usage}\n\n## Worker report\n\n"
    create = ["gh", "pr", "create", "--base", base, "--head", branch, "--title", issue["title"]]
    if spec.json:
        # A body at GitHub's character limit can pass the size limit of one command-line argument.
        body = pr_body(head, texts, f"logs/{result.name}")
        pr = run([*create, "--body-file", "-"], input=body, cwd=wt, check=True).stdout.strip()
    else:
        report = result.read_text(encoding="utf-8") if result.exists() else "(no report)"
        pr = run([*create, "--body", head + report], cwd=wt, check=True).stdout.strip()
    return f"#{n}: {pr}"


def main(argv: list[str] | None = None, run: Run = _run) -> int:
    parser = argparse.ArgumentParser(description="Run one worker per issue, in parallel.")
    parser.add_argument("issues", nargs="+", type=int)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--engine", choices=sorted(ENGINES), help="worker engine (default: the stack's build row)")
    parser.add_argument("--pstack", type=int, action="append", default=[], help="issue that starts with poteto-mode")
    parser.add_argument("--base", default="main", help="branch to start from and to open the PR against")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-overlap", action="store_true",
                        help="skip the Allowed paths checks against the launch's other issues and active work")
    parser.add_argument("--fast", action="store_true", help="run Codex workers in fast mode (Codex engine only)")
    args = parser.parse_args(argv)
    try:
        remote, repo = owned_repo(args.repo)
        folder = launch_folder(repo)
        engine = args.engine or default_engine()
    except ERRORS as exc:
        print(detail(exc), file=sys.stderr)
        return 1
    if args.fast and engine != "codex":
        print(NO_CLAUDE_FAST, file=sys.stderr)
        return 1

    run_command = run

    def run(cmd, **kw):
        if cmd[0] == "gh":
            cmd = [*cmd, "--repo", remote]
        return run_command(cmd, **kw)

    for n, count in Counter(args.issues).items():
        if count > 1:
            print(f"#{n}: failed: supply each issue once")
            return 1

    if not args.dry_run:
        try:
            ENGINES[engine].ready()
        except HomeNotReady as exc:
            print(exc, file=sys.stderr)
            return 1

    issues: dict[int, dict[str, str]] = {}
    issue_check = _checks()[0]

    def state(ref: str) -> str:
        return json.loads(run(["gh", "issue", "view", ref, "--json", "state"], cwd=repo, check=True).stdout)["state"]

    def refusals(numbers: Iterable[int], own: Path | None,
                 previous: list[tuple[int, str]] | None) -> dict[int, list[str]]:
        """Why each of these issues must not start, against the repo's active work and what other launches hold.
        Hold the launch lock. A real launch removes the claims and new PRs that no longer hold their issues."""
        try:  # gh commands that name their --repo
            held = reservations(folder, own, clean=not args.dry_run)
            open_issues, active, ended = issue_check.active_work(remote, run_command, held)
            if not args.dry_run:
                for pr in ended:
                    (folder / f"opened-{pr}.json").unlink(missing_ok=True)
        except FAILURES as exc:
            return {n: [_why(exc)] for n in numbers}
        found = {}
        for n in numbers:
            try:
                found[n] = _refusals(n, issues[n]["body"], open_issues, active, state, previous,
                                     allow_overlap=args.allow_overlap) if issues[n]["state"] == "OPEN" else []
            except FAILURES as exc:
                found[n] = [_why(exc)]
        return found

    with ExitStack() as launch:
        # Read the issues under the lock, so a launch that waited for it works from what the owner changed meanwhile.
        # Refuse the whole launch if one issue collides, and name every refused issue. A dry run refuses the same.
        # Under the same lock, a real launch claims its issues until it ends.
        try:
            with launch_lock(folder, preview=args.dry_run):
                for n in args.issues:
                    try:
                        issues[n] = _read_issue(n, repo, run)
                    except FAILURES as exc:
                        print(_failure(n, exc))
                        return 1
                found = refusals(args.issues, None, [] if len(args.issues) > 1 else None)
                if any(found.values()):
                    print("\n".join(f"#{n}: failed: {reason}" for n, reasons in found.items() for reason in reasons))
                    return 1
                own = None if args.dry_run else launch.enter_context(
                    claim(folder, {n: issue["body"] for n, issue in issues.items() if issue["state"] == "OPEN"}))
        except OSError as exc:  # the launch folder
            for n in args.issues:
                print(_failure(n, exc))
            return 1

        # A launch checks again after the fetch, and after the wait for a run slot of an engine that queues.
        waited = f"fetched origin/{args.base}" + (" and waited for a run slot" if ENGINES[engine].queued else "")

        def recheck(n: int) -> None:
            with launch_lock(folder):
                _check_unchanged(n, issues[n], repo, run, waited)
                reasons = refusals([n], own, None)[n]
            if reasons:
                raise ValueError(f"active work or blockers changed while this launch {waited}: "
                                 f"{'; '.join(reasons)}. It created no worktree")

        start_point = args.base
        if not args.dry_run:
            try:
                run(["git", "fetch", "-q", "origin", args.base], cwd=repo, check=True)
                start_point = run(["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                                  cwd=repo, check=True).stdout.strip()
            except (subprocess.SubprocessError, OSError) as exc:
                for n in args.issues:
                    print(_failure(n, exc))
                return 1

        def one(n: int) -> str:
            try:
                line = work(n, repo, n in args.pstack, args.dry_run, run, args.base, start_point=start_point,
                            engine=engine, issue=issues.get(n), fast=args.fast, recheck=lambda: recheck(n))
            except FAILURES as exc:
                return _failure(n, exc)
            # Before the claim ends, so the issue stays held, with the body its worker started from, until its PR
            # closes.
            if opened := re.search(r"/pull/(\d+)$", line):
                try:
                    with launch_lock(folder):
                        hold_new_pr(folder, n, int(opened[1]), issues[n]["body"])
                except OSError as exc:
                    return f"{line}\n#{n}: failed: cannot hold its paths while the PR is open: {exc}"
            return line

        with ThreadPoolExecutor(max_workers=len(args.issues)) as pool:
            lines = list(pool.map(one, args.issues))
    for line in lines:
        print(line)
    return 1 if any(": failed" in line or "exited" in line for line in lines) else 0


def _why(exc: Exception) -> str:
    detail = getattr(exc, "stderr", "") or ""
    return f"{exc} {detail}".strip()


def _failure(n: int, exc: Exception) -> str:
    return f"#{n}: failed: {_why(exc)}"


if __name__ == "__main__":
    sys.exit(main())
