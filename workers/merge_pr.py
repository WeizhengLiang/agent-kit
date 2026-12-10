#!/usr/bin/env python3
"""Squash-merge a PR after its named check and optional product rules pass on its current head."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from cleanup_worktrees import clean_merged
from new_hub import owned_repo, detail


def check_passed(pages: list[dict], head: str, name: str) -> bool:
    runs = [run for page in pages for run in page["check_runs"]
            if run["head_sha"] == head and run["name"] == name]
    for run in runs:
        if run["status"] == "completed" and run["conclusion"] != "success":
            raise RuntimeError(f"check {name!r} on {head} finished with {run['conclusion']}")
    return bool(runs) and all(run["status"] == "completed" for run in runs)


class RulesRefused(RuntimeError):
    """The product rules could not be verified at the selected PR head."""


def check_rules(rules: Path, head: str, remaining) -> None:
    def git(*args, **kwargs):
        return subprocess.run(["git", "--no-replace-objects", *args], cwd=rules.parent, stderr=subprocess.PIPE,
                              text=True, timeout=remaining(), **kwargs)

    checker = Path(__file__).resolve().parents[1] / "checks" / "rules_check.py"
    try:
        with TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            root.mkdir()
            table = Path(temp) / "rules.toml"
            if git("cat-file", "-e", f"{head}^{{commit}}").returncode:
                git("fetch", "--no-tags", "--no-write-fetch-head", "origin", head, check=True)
            with table.open("wb") as output:
                git("show", f"{head}:./{rules.name}", stdout=output, check=True)
            # Materialize the full tree using a private index. The caller may have
            # staged changes, untracked enforcers or a sparse checkout.
            git(f"--work-tree={root}", "-c", "core.sparseCheckout=false",
                "read-tree", "-m", "-u", "--no-recurse-submodules", head,
                env=dict(os.environ, GIT_INDEX_FILE=str(Path(temp) / "index")), check=True)
            subprocess.run([sys.executable, "-I", str(checker), str(table), "--root", str(root)],
                           check=True, text=True, capture_output=True, timeout=remaining())
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RulesRefused(f"{rules.name} at {head}: {detail}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RulesRefused(f"{rules.name} at {head}: {exc}") from exc


def unreviewed_files(checkout: Path, reviewed: str, head: str, tip: str, remaining) -> list[str]:
    """List the files at head that neither the reviewed change nor the base branch accounts for.

    The head may differ from the base branch only in files the reviewed change touched and the
    branch left alone, and each file the reviewed change touched must keep its reviewed content.
    """
    def git(*args, check=True):
        return subprocess.run(["git", "--no-replace-objects", *args], cwd=checkout, check=check,
                              capture_output=True, text=True, timeout=remaining())

    def changed(old, new):
        names = git("diff-tree", "-r", "--no-renames", "--name-only", "-z", old, new).stdout
        return set(names.split("\0")) - {""}

    try:
        missing = [sha for sha in (reviewed, head, tip)
                   if git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode]
        if missing:
            git("fetch", "--no-tags", "--no-write-fetch-head", "origin", *missing)
        reviewed_base = git("merge-base", reviewed, tip).stdout.strip()
        base = git("merge-base", head, tip).stdout.strip()
        review = changed(reviewed_base, reviewed)
        reviewed_only = review - changed(reviewed_base, base)
        return sorted((review & changed(reviewed, head)) | (changed(base, head) - reviewed_only))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"cannot compare reviewed head {reviewed} with {head}: {detail(exc)}") from exc


def merge_pr(repo: str, pr: int, check: str, timeout: int, rules: Path | None = None,
             *, checkout: Path, run_gh=None, expect_head: str | None = None) -> None:
    deadline = monotonic() + timeout
    if run_gh is None:
        run_gh = subprocess.run

    def remaining() -> float:
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError("time limit reached")
        return seconds

    def read(*args: str):
        result = run_gh(["gh", *args], stdout=subprocess.PIPE, text=True,
                        check=True, timeout=remaining())
        return json.loads(result.stdout)

    view = ["pr", "view", str(pr), "--repo", repo, "--json"]
    head = read(*view, "headRefOid")["headRefOid"]
    if not head:
        raise RuntimeError("GitHub returned an empty PR head")
    if expect_head is not None and head != expect_head:
        branch = read(*view, "baseRefName")["baseRefName"]
        tip = read("api", f"repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
        extra = unreviewed_files(checkout, expect_head, head, tip, remaining)
        if extra:
            raise RuntimeError(f"head moved from reviewed {expect_head} to {head} with changes beyond "
                               f"the review and {branch}: {', '.join(extra)}")

    while True:
        pages = read("api", f"repos/{repo}/commits/{head}/check-runs", "--method", "GET",
                     "-f", f"check_name={check}", "--paginate", "--slurp")
        passed = check_passed(pages, head, check)
        current = read(*view, "headRefOid,mergeStateStatus")
        if current["headRefOid"] != head:
            raise RuntimeError(f"PR head changed from {head} to {current['headRefOid']}")
        seconds = remaining()
        if passed and current["mergeStateStatus"] == "CLEAN":
            break
        sleep(min(5, seconds))

    if rules is not None:
        check_rules(rules, head, remaining)
    run_gh(["gh", "pr", "merge", str(pr), "--repo", repo, "--squash",
            "--match-head-commit", head], check=True)
    try:
        if (checkout.parent / f"{checkout.name}-wt").is_dir():
            merged = read(*view, "state,headRefName,headRefOid,isCrossRepository")
            if merged["headRefOid"] == head:
                clean_merged(checkout, repo, merged)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"merged {repo}#{pr}; local cleanup failed: {detail(exc)}", file=sys.stderr)


def commit_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError(f"expected a full lowercase commit SHA, got {value!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--check", required=True, metavar="NAME")
    parser.add_argument("--rules", type=Path, metavar="PATH",
                        help="path to the product's rules table, read from the PR head")
    parser.add_argument("--expect-head", type=commit_sha, metavar="SHA",
                        help="the reviewed head; a different head merges only if the move added just the "
                             "base branch's content")
    parser.add_argument("--timeout", type=int, default=900, metavar="SECONDS",
                        help="maximum wait for the check and CLEAN merge state (default: 900 seconds)")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        slug, checkout = owned_repo(args.repo)
        if args.rules and not args.rules.resolve().is_relative_to(checkout):
            raise ValueError(f"--rules must be in {checkout}")
        merge_pr(slug, args.pr, args.check, args.timeout, args.rules, checkout=checkout,
                 expect_head=args.expect_head)
    except (TimeoutError, subprocess.TimeoutExpired):
        print(f"timed out after {args.timeout}s waiting for {args.check!r} and a CLEAN merge state",
              file=sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError, KeyError, ValueError, RuntimeError) as exc:
        print(f"{args.repo}#{args.pr}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
