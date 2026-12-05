"""Run several Codex workers in parallel, one per GitHub issue.

Usage: python workers/run_workers.py --repo DIR ISSUE [ISSUE ...] [--pstack ISSUE] [--dry-run]

Each worker gets a fresh worktree on branch <n>-<slug> from origin/<base> (default main) and one `codex exec` run in fast mode
(workspace-write sandbox, network on). Codex leaves its changes uncommitted. Then this script commits them,
pushes the branch and opens a PR that closes the issue. The owner merges.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HEADER = """You are one worker on issue #{n} of the repository in the current folder.
Rules for this run:
- Read the issue below, and the plan sections it names in docs/plan.md.
- Change only the allowed paths that the issue lists.
- Write the tests first where practical. Before you finish, run the project's tests and lint if they exist.
- Do not commit, push, merge or open pull requests. Leave your changes in the working tree.
- Never send input to a poker client or a live table.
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


def work(n: int, repo: Path, pstack: bool, dry: bool, run: Run = _run, base: str = "main") -> str:
    """Run one worker from issue to PR. Returns one summary line."""
    issue = json.loads(run(["gh", "issue", "view", str(n), "--json", "title,body,state"], cwd=repo, check=True).stdout)
    if issue["state"] != "OPEN":
        return f"#{n}: skipped, issue is {issue['state']}"
    branch = f"{n}-{slug(issue['title'])}"
    root = repo.parent / f"{repo.name}-wt"
    wt, logs = root / branch, root / "logs"
    result, log = logs / f"{n}.result.md", logs / f"{n}.log"
    uv_cache = run(["uv", "cache", "dir"], check=True).stdout.strip()
    codex = codex_cmd(wt, result, uv_cache)
    if dry:
        return f"#{n}: would run in {wt} on {branch} from {base}: {' '.join(codex)}"

    logs.mkdir(parents=True, exist_ok=True)
    run(["git", "fetch", "-q", "origin", base], cwd=repo, check=True)
    run(["git", "worktree", "add", "-q", "-b", branch, str(wt), f"origin/{base}"], cwd=repo, check=True)
    text = brief(n, issue["title"], issue["body"], pstack)
    (logs / f"{n}.brief.md").write_text(text, encoding="utf-8")
    with log.open("w", encoding="utf-8") as out:
        done = subprocess.run(codex, input=text, stdout=out, stderr=subprocess.STDOUT, text=True, timeout=TIMEOUT_S)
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
    args = parser.parse_args(argv)
    repo = args.repo.resolve()

    def one(n: int) -> str:
        try:
            return work(n, repo, n in args.pstack, args.dry_run, run, args.base)
        except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
            detail = getattr(exc, "stderr", "") or ""
            return f"#{n}: failed: {exc} {detail}".strip()

    with ThreadPoolExecutor(max_workers=len(args.issues)) as pool:
        lines = list(pool.map(one, args.issues))
    for line in lines:
        print(line)
    return 1 if any(": failed" in line or "exited" in line for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
