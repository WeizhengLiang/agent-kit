"""Remove clean worker worktrees whose same-repository PR has finished."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from new_hub import ERRORS, LIST_LIMIT, check_clone, command, detail, read_hub, repo_name, require_hub_context, worktree_root


def worktrees(repo):
    root = worktree_root(repo)
    if not root.exists():
        return
    output = command("git", "worktree", "list", "--porcelain", "-z", cwd=repo)
    for block in output.split("\0\0"):
        fields = dict(field.partition(" ")[::2] for field in block.split("\0") if field)
        if "worktree" in fields:
            path = Path(fields["worktree"])
            if path.parent == root and path.name != "logs":
                yield path, fields


def published_revision(repo, slug, local, remote):
    if local == remote:
        return True
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", local, remote],
                              cwd=repo, capture_output=True)
    if ancestor.returncode in (0, 1):
        return ancestor.returncode == 0
    # Autopilot fixes and GitHub branch updates can advance a head outside this clone.
    comparison = command("gh", "api", f"repos/{slug}/compare/{local}...{remote}", "--jq", ".status", cwd=repo)
    return comparison.strip() in {"ahead", "identical"}


def clean_one(repo, slug, path, fields, prs, preview):
    branch = path.name
    if (not re.fullmatch(r"[0-9]+-[a-z0-9-]*", branch) or fields.get("branch") != f"refs/heads/{branch}"
            or "locked" in fields or not path.is_dir() or path.resolve() != path):
        return "kept (not an unlocked worker checkout)"
    heads = [pr for pr in prs if not pr["isCrossRepository"] and pr["headRefName"] == branch]
    if not heads or any(p["state"] not in {"MERGED", "CLOSED"} for p in heads):
        return "kept (open or unknown PR)"
    head = fields["HEAD"]
    if not any(published_revision(repo, slug, head, p["headRefOid"]) for p in heads):
        return "kept (local revision differs from PR)"
    dirty = command("git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=normal",
                    "--ignore-submodules=none", cwd=path)
    if dirty and dirty != "?? .venv/\0":
        return "kept (dirty)"
    if preview:
        return "eligible for cleanup"
    with TemporaryDirectory() as directory:
        options = []
        if dirty:
            # Let worktree remove recheck for untracked changes, including any that
            # arrived after status. Ignore only the disposable environment directory.
            excludes = Path(directory) / "exclude"
            excludes.write_text("/.venv/\n")
            options = ["-c", f"core.excludesFile={excludes}"]
        command("git", *options, "worktree", "remove", str(path), cwd=repo)
    command("git", "update-ref", "-d", fields["branch"], head, cwd=repo)
    return "removed"


def clean_merged(repo, slug, pr):
    if pr["state"] != "MERGED" or pr["isCrossRepository"]:
        return
    for path, fields in worktrees(repo):
        if path.name == pr["headRefName"]:
            print(f"{path}: {clean_one(repo, slug, path, fields, [pr], False)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", type=Path, required=True)
    parser.add_argument("--report-only", action="store_true", help="list cleanup decisions without making changes")
    args = parser.parse_args(argv)
    hub = args.hub.expanduser().resolve()
    try:
        if not args.report_only:
            require_hub_context(hub)
        config = read_hub(hub / "hub.toml")
    except ERRORS as exc:
        print(detail(exc), file=sys.stderr)
        return 1
    failed = False
    for slug in config["repos"]:
        try:
            check_clone(hub, slug)
            repo = hub / repo_name(slug)
            candidates = list(worktrees(repo))
            if not candidates:
                continue
            prs = json.loads(command("gh", "pr", "list", "--repo", slug, "--state", "all", "--limit", LIST_LIMIT,
                                     "--json", "state,headRefName,headRefOid,isCrossRepository", cwd=repo))
            for path, fields in candidates:
                try:
                    print(f"{path}: {clean_one(repo, slug, path, fields, prs, args.report_only)}")
                except ERRORS as exc:
                    print(f"{path}: cleanup failed: {detail(exc)}", file=sys.stderr)
                    failed = True
        except ERRORS as exc:
            print(f"{slug}: {detail(exc)}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
