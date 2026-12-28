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


class CheckFailed(RuntimeError):
    """The named check finished without success on the selected PR head."""


class Moved(RuntimeError):
    """The PR head or its base branch changed, or main moved past the head or into a conflict with it."""


class Unreviewed(RuntimeError):
    """The PR head has changes that neither the reviewed head nor the base branch accounts for, or an older base,
    or origin lost the reviewed head."""


class RulesRefused(RuntimeError):
    """The product rules could not be verified at the selected PR head."""

    def __init__(self, message: str, head: str):
        super().__init__(message)
        self.head = head


def check_passed(pages: list[dict], head: str, name: str) -> bool:
    runs = [run for page in pages for run in page["check_runs"]
            if run["head_sha"] == head and run["name"] == name]
    for run in runs:
        if run["status"] == "completed" and run["conclusion"] != "success":
            raise CheckFailed(f"check {name!r} on {head} finished with {run['conclusion']}")
    return bool(runs) and all(run["status"] == "completed" for run in runs)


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
        raise RulesRefused(f"{rules.name} at {head}: {detail}", head) from exc
    except (TimeoutError, subprocess.TimeoutExpired):
        raise  # the wait ran out before a verdict on the rules, so nothing merges and a later try checks again
    except OSError as exc:
        raise RulesRefused(f"{rules.name} at {head}: {exc}", head) from exc


def has_rules(rules: Path, head: str, remaining) -> bool:
    """Report whether head, fetched when the checkout lacks it, has the rules table."""
    def git(*args, check=True):
        return subprocess.run(["git", "--no-replace-objects", *args], cwd=rules.parent, check=check,
                              capture_output=True, text=True, timeout=remaining())

    try:
        if git("cat-file", "-e", f"{head}^{{commit}}", check=False).returncode:
            git("fetch", "--no-tags", "--no-write-fetch-head", "origin", head)
        return bool(git("ls-tree", "--name-only", head, "--", rules.name).stdout)
    except (TimeoutError, subprocess.TimeoutExpired):
        raise
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RulesRefused(f"{rules.name} at {head}: {detail(exc)}", head) from exc


def unreviewed_files(checkout: Path, reviewed: str, head: str, tip: str, remaining) -> list[bytes]:
    """List the files at head that neither the reviewed change nor the base branch accounts for.

    The head's base must be the review's base or a later one. The head may differ from the base
    branch only in files the reviewed change touched, where the branch left the file alone or a clean
    merge of the branch into the review gives the head's copy. Each file the reviewed change touched
    must keep its reviewed content. Raise Unreviewed for a head on an older base that no file shows.
    """
    def git(*args, codes=(0,)):
        # Raw bytes: Git paths need not be UTF-8, and text mode rewrites carriage returns.
        result = subprocess.run(["git", "--no-replace-objects", *args], cwd=checkout,
                                capture_output=True, timeout=remaining())
        if codes and result.returncode not in codes:
            raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout,
                                                result.stderr.decode(errors="replace"))
        return result

    def changed(old, new, *options):
        names = git("diff-tree", "-r", "--no-renames", "--name-only", "-z", *options, old, new).stdout
        return set(names.split(b"\0")) - {b""}

    try:
        missing = [sha for sha in (reviewed, head, tip)
                   if git("cat-file", "-e", f"{sha}^{{commit}}", codes=()).returncode]
        if missing:
            git("fetch", "--no-tags", "--no-write-fetch-head", "origin", *missing)
        reviewed_base = git("merge-base", reviewed, tip).stdout.strip().decode()
        base = git("merge-base", head, tip).stdout.strip().decode()
        tree, *conflicts = git("-c", "merge.renames=false", "merge-tree", "--write-tree", "--no-messages",
                               "--name-only", "-z", reviewed, base, codes=(0, 1)).stdout.split(b"\0")
        review = changed(reviewed_base, reviewed)
        # A file the review deleted never merges cleanly with the branch's edit to it. Git 2.43's
        # merge-tree ignores merge.renames, and so carries that edit into the file the review renamed it to.
        deleted = changed(reviewed_base, reviewed, "--diff-filter=D")
        merged = review - deleted - changed(tree.decode(), head) - set(conflicts)
        own = (review - changed(reviewed_base, base)) | merged
        extra = (review & changed(reviewed, head)) | (changed(base, head) - own)
        if git("merge-base", "--is-ancestor", reviewed_base, base, codes=(0, 1)).returncode:
            # A head on an older base can revert the branch's content that the review had.
            extra |= changed(base, reviewed_base)
            if not extra:  # the bases' trees match, say because the branch reverted a change
                raise Unreviewed(f"head moved from reviewed {reviewed} to {head} on base {base}, "
                                 f"which is not the reviewed base {reviewed_base} or a later one")
        return sorted(extra)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"cannot compare reviewed head {reviewed} with {head}: {detail(exc)}") from exc


def shown(path: bytes) -> str:
    """Escape a Git path for a message. Printable UTF-8 names stay as they are."""
    name = path.decode(errors="backslashreplace")
    return name if name.isprintable() else repr(name)


def merge_pr(repo: str, pr: int, check: str, timeout: int, rules: Path | None = None,
             *, checkout: Path, history: Path | None = None, run_gh=None, expect_head: str | None = None,
             expect_base: str | None = None, rules_if_present: Path | None = None) -> None:
    """Merge pr. history is the clone to compare heads in, if not checkout. expect_base is the only base branch to
    compare with and merge into."""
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
    pull = read(*view, "headRefOid,baseRefName")
    head = pull["headRefOid"]
    if not head:
        raise RuntimeError("GitHub returned an empty PR head")
    if expect_base is not None and pull["baseRefName"] != expect_base:
        raise Moved(f"PR base branch changed from {expect_base} to {pull['baseRefName']}")
    if expect_head is not None and head != expect_head:
        # GitHub can show an older base, so read the base branch's tip from origin, after the head that can contain it.
        ref = f"refs/heads/{pull['baseRefName']}"
        listed = subprocess.run(["git", "ls-remote", "--exit-code", "origin", ref], cwd=checkout, check=True,
                                stdout=subprocess.PIPE, text=True, timeout=remaining()).stdout
        # Git also lists longer names that end in ref.
        tip = {name: sha for sha, name in map(str.split, listed.splitlines())}[ref]
        # A shallow history can hide that the head has main, and so that the head reverts a change of main's.
        history = history or checkout
        if subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=history, check=True, text=True,
                          stdout=subprocess.PIPE, timeout=remaining()).stdout.strip() != "false":
            raise RuntimeError(f"cannot compare reviewed head {expect_head} with {head}: {history} is shallow; "
                               "run git fetch --unshallow there")
        try:
            extra = unreviewed_files(history, expect_head, head, tip, remaining)
        except RuntimeError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                raise TimeoutError(str(exc)) from exc
            # Origin lost the reviewed commit, say after a force push. Any other failure says nothing about the head.
            if f"not our ref {expect_head}" in str(getattr(exc.__cause__, "stderr", "")):
                raise Unreviewed(str(exc)) from exc
            raise
        if extra:
            raise Unreviewed(f"head moved from reviewed {expect_head} to {head} with changes beyond "
                             f"the review and {pull['baseRefName']}: {', '.join(map(shown, extra))}")

    while True:
        pages = read("api", f"repos/{repo}/commits/{head}/check-runs", "--method", "GET",
                     "-f", f"check_name={check}", "--paginate", "--slurp")
        passed = check_passed(pages, head, check)
        current = read(*view, "headRefOid,mergeStateStatus")
        if current["headRefOid"] != head:
            raise Moved(f"PR head changed from {head} to {current['headRefOid']}")
        # Only an update of the branch, or a fix of its conflicts, can make it clean. Both move the head.
        if current["mergeStateStatus"] == "BEHIND":
            raise Moved(f"PR head {head} is behind its base branch")
        if current["mergeStateStatus"] == "DIRTY":
            raise Moved(f"PR head {head} conflicts with its base branch")
        seconds = remaining()
        if passed and current["mergeStateStatus"] == "CLEAN":
            break
        sleep(min(5, seconds))

    if rules_if_present is not None and has_rules(rules_if_present, head, remaining):
        rules = rules_if_present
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
    tables = parser.add_mutually_exclusive_group()
    tables.add_argument("--rules", type=Path, metavar="PATH",
                        help="path to the product's rules table, read from the PR head")
    tables.add_argument("--rules-if-present", type=Path, metavar="PATH",
                        help="like --rules, but skipped when the PR head has no table at PATH")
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
        for flag, path in (("--rules", args.rules), ("--rules-if-present", args.rules_if_present)):
            if path and not path.resolve().is_relative_to(checkout):
                raise ValueError(f"{flag} must be in {checkout}")
        merge_pr(slug, args.pr, args.check, args.timeout, args.rules, checkout=checkout,
                 expect_head=args.expect_head, rules_if_present=args.rules_if_present)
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
