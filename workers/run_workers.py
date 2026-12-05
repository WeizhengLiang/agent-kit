"""Run several Codex workers in parallel, one per GitHub issue.

Usage: python workers/run_workers.py --repo DIR ISSUE [ISSUE ...] [--pstack ISSUE] [--dry-run] [--allow-overlap]

Parallel runs require disjoint repo-relative globs on each open issue's "Allowed paths:" line.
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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory

HEADER = """You are one worker on issue #{n} of the repository in the current folder.
Rules for this run:
- Read the issue and any documents it names.
- You have no GitHub access. Do not try to obtain it.
- Change only the allowed paths that the issue lists.
- Write the tests first where practical. Before you finish, run the project's tests and lint if they exist.
- Do not commit, push, merge or open pull requests. Leave your changes in the working tree.
- Finish with a short report: what changed, the commands you ran with their results, and open questions.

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
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def _read_issue(n: int, repo: Path, run: Run) -> dict[str, str]:
    cmd = ["gh", "issue", "view", str(n), "--json", "title,body,state"]
    return json.loads(run(cmd, cwd=repo, check=True).stdout)


def _allowed_paths(body: str) -> list[str]:
    paths = []
    for line in body.splitlines():
        label, _, value = line.partition(":")
        if label.strip().lower() == "allowed paths":
            words = shlex.shlex(value, posix=True)
            words.whitespace_split = True
            words.whitespace += ","
            words.quotes += "`"
            words.commenters = words.escape = ""
            paths.extend(word for word in words if word)
    if not paths:
        raise ValueError("parallel runs require a non-empty Allowed paths: line")
    return paths


def _globs_intersect(left: list[str], right: list[str], star: str, compatible: Callable[[str, str], bool]) -> bool:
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
        left_star = i < len(left) and left[i] == star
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
    for path in paths:
        for other, pattern in previous:
            if _globs_intersect(_parts(path), _parts(pattern), "**", _segments_overlap):
                raise ValueError(f"allowed path {path} overlaps #{other}'s {pattern}")
    previous.extend((n, path) for path in paths)


def work(n: int, repo: Path, pstack: bool, dry: bool, run: Run = _run, base: str = "main",
         *, start_point: str, issue: dict[str, str] | None = None) -> str:
    """Run one worker from issue to PR. Returns one summary line."""
    if issue is None:
        issue = _read_issue(n, repo, run)
    if issue["state"] != "OPEN":
        return f"#{n}: skipped, issue is {issue['state']}"
    branch = f"{n}-{slug(issue['title'])}"
    root = repo.parent / f"{repo.name}-wt"
    wt, logs = root / branch, root / "logs"
    result, log = logs / f"{n}.result.md", logs / f"{n}.log"
    uv_cache = run(["uv", "cache", "dir"], check=True).stdout.strip()
    codex = codex_cmd(wt, result, uv_cache)
    if dry:
        return f"#{n}: would run in {wt} on {branch} from {start_point}: {' '.join(codex)}"

    logs.mkdir(parents=True, exist_ok=True)
    run(["git", "worktree", "add", "-q", "-b", branch, str(wt), start_point], cwd=repo, check=True)
    text = brief(n, issue["title"], issue["body"], pstack)
    (logs / f"{n}.brief.md").write_text(text, encoding="utf-8")
    with TemporaryDirectory(prefix="worker-gh-") as gh_config, log.open("w", encoding="utf-8") as out:
        env = os.environ.copy()
        env["GH_CONFIG_DIR"] = gh_config
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        done = subprocess.run(codex, env=env, input=text, stdout=out, stderr=subprocess.STDOUT,
                              text=True, timeout=TIMEOUT_S)
    if done.returncode != 0:
        return f"#{n}: codex exited {done.returncode}, see {log}"
    if not run(["git", "status", "--porcelain"], cwd=wt, check=True).stdout.strip():
        return f"#{n}: codex made no changes, see {result}"

    mode = "codex exec, fast mode" + (", pstack poteto-mode" if pstack else "")
    run(["git", "add", "-A"], cwd=wt, check=True)
    run(["git", "commit", "-q", "-m", f"{issue['title']} (#{n})\n\nWorker: {mode}."], cwd=wt, check=True)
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
    repo = args.repo.resolve()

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
