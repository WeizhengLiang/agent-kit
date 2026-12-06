"""Run several Codex workers in parallel, one per GitHub issue.

Usage: python workers/run_workers.py --repo DIR ISSUE [ISSUE ...] [--pstack ISSUE] [--dry-run] [--allow-overlap]

Use the issue form's Allowed paths field or an "Allowed paths:" line in older issues.
Separate globs with commas or spaces. Backticks can quote a path containing either.
Use *, ?, and bracket classes within a name, and ** for recursive directory matching.

The runner fetches origin/<base> (default main) once before starting workers. Each worker gets a fresh
worktree on branch <n>-<slug> at that commit and one `codex exec` run in fast mode
(workspace-write sandbox, network on). Codex leaves its changes uncommitted. Then this script commits them,
pushes the branch and opens a PR that closes the issue. The owner merges.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from .new_hub import ERRORS, detail, owned_repo, worktree_root
    from .setup_codex_home import HomeNotReady, require_ready_home
else:
    from new_hub import ERRORS, detail, owned_repo, worktree_root
    from setup_codex_home import HomeNotReady, require_ready_home

HEADER = """Read any documents the issue names. Edit only its allowed paths.
Do not seek GitHub access, commit, push, merge or open pull requests.
Write tests first where practical. Run the project's tests and lint if available.
Briefly report changes, commands, results and open questions.

Issue #{n}: {title}

{body}
"""
PSTACK_PREFIX = "$pstack:poteto-mode\n\n"
TIMEOUT_S = 3 * 60 * 60

Run = Callable[..., subprocess.CompletedProcess]


def slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-")


def brief(n: int, title: str, body: str, pstack: bool) -> str:
    text = HEADER.format(n=n, title=title, body=body.strip())
    return PSTACK_PREFIX + text if pstack else text


def codex_cmd(worktree: Path, result: Path, uv_cache: str) -> list[str]:
    return [
        "codex", "exec",
        "-c", 'service_tier="fast"',
        "-s", "workspace-write",
        "-c", "sandbox_workspace_write.network_access=true",
        "--add-dir", uv_cache,
        "-C", str(worktree),
        "-o", str(result),
        "-",
    ]


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("text", True)
    return subprocess.run(cmd, capture_output=True, **kw)


def worker_env(gh_config: str | Path) -> dict[str, str]:
    env = dict(os.environ, CODEX_HOME=str(require_ready_home()), GH_CONFIG_DIR=str(gh_config))
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        env.pop(key, None)
    return env


def _read_issue(n: int, repo: Path, run: Run) -> dict[str, str]:
    cmd = ["gh", "issue", "view", str(n), "--json", "title,body,state"]
    return json.loads(run(cmd, cwd=repo, check=True).stdout)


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
         *, start_point: str, issue: dict[str, str] | None = None) -> str:
    """Run one worker from issue to PR. Returns one summary line."""
    if issue is None:
        issue = _read_issue(n, repo, run)
    if issue["state"] != "OPEN":
        return f"#{n}: skipped, issue is {issue['state']}"
    allowed = _allowed_paths(issue["body"])
    branch = f"{n}-{slug(issue['title'])}"
    root = worktree_root(repo)
    wt, logs = root / branch, root / "logs"
    result, log = logs / f"{n}.result.md", logs / f"{n}.log"
    uv_cache = run(["uv", "cache", "dir"], check=True).stdout.strip()
    codex = codex_cmd(wt, result, uv_cache)
    if dry:
        return f"#{n}: would run in {wt} on {branch} from {start_point}: {' '.join(codex)}"

    with TemporaryDirectory(prefix="worker-gh-") as gh_config:
        env = worker_env(gh_config)
        logs.mkdir(parents=True, exist_ok=True)
        run(["git", "worktree", "add", "-q", "-b", branch, str(wt), start_point], cwd=repo, check=True)
        text = brief(n, issue["title"], issue["body"], pstack)
        (logs / f"{n}.brief.md").write_text(text, encoding="utf-8")
        with log.open("w", encoding="utf-8") as out:
            done = subprocess.run(codex, env=env, input=text, stdout=out, stderr=subprocess.STDOUT,
                                  text=True, timeout=TIMEOUT_S)
    if done.returncode != 0:
        return f"#{n}: codex exited {done.returncode}, see {log}"

    current = run(["git", "branch", "--show-current"], cwd=wt, check=True).stdout.strip()
    head, initial = run(["git", "rev-parse", "HEAD", f"{start_point}^{{commit}}"],
                        cwd=wt, check=True).stdout.splitlines()
    if current != branch or head != initial:
        raise ValueError(f"leave changes uncommitted on branch {branch} at {initial}")
    run(["git", "add", "-A"], cwd=wt, check=True)
    staged = _changed_paths(wt, run, "--cached")
    if not staged:
        return f"#{n}: codex made no changes, see {result}"
    if allowed:
        _check_changed_paths(staged, allowed)

    mode = "codex exec, fast mode" + (", pstack poteto-mode" if pstack else "")
    run(["git", "commit", "-q", "-m", f"{issue['title']} (#{n})\n\nWorker: {mode}."], cwd=wt, check=True)
    if allowed:
        _check_changed_paths(_changed_paths(wt, run, initial, branch), allowed)
    run(["git", "push", "-q", "-u", "origin", branch], cwd=wt, check=True)
    report = result.read_text(encoding="utf-8") if result.exists() else "(no report)"
    body = f"Closes #{n}.\n\nWorker: {mode}.\n\n## Worker report\n\n{report}"
    pr = run(["gh", "pr", "create", "--base", base, "--head", branch, "--title", issue["title"], "--body", body],
             cwd=wt, check=True).stdout.strip()
    return f"#{n}: {pr}"


def main(argv: list[str] | None = None, run: Run = _run) -> int:
    parser = argparse.ArgumentParser(description="Run one Codex worker per issue, in parallel.")
    parser.add_argument("issues", nargs="+", type=int)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--pstack", type=int, action="append", default=[], help="issue that starts with poteto-mode")
    parser.add_argument("--base", default="main", help="branch to start from and to open the PR against")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-overlap", action="store_true", help="skip the parallel allowed-paths check")
    args = parser.parse_args(argv)
    try:
        remote, repo = owned_repo(args.repo)
        worktree_root(repo)
    except ERRORS as exc:
        print(detail(exc), file=sys.stderr)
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
            require_ready_home()
        except HomeNotReady as exc:
            print(exc, file=sys.stderr)
            return 1
    issues = {}
    if len(args.issues) > 1 and not args.allow_overlap:
        previous: list[tuple[int, str]] = []
        for n in args.issues:
            try:
                issue = issues[n] = _read_issue(n, repo, run)
                if issue["state"] == "OPEN":
                    _check_paths(n, issue["body"], previous)
            except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
                print(_failure(n, exc))
                return 1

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
            return work(n, repo, n in args.pstack, args.dry_run, run, args.base,
                        start_point=start_point, issue=issues.get(n))
        except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
            return _failure(n, exc)

    with ThreadPoolExecutor(max_workers=len(args.issues)) as pool:
        lines = list(pool.map(one, args.issues))
    for line in lines:
        print(line)
    return 1 if any(": failed" in line or "exited" in line for line in lines) else 0


def _failure(n: int, exc: Exception) -> str:
    detail = getattr(exc, "stderr", "") or ""
    return f"#{n}: failed: {exc} {detail}".strip()


if __name__ == "__main__":
    sys.exit(main())
