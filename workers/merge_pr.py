#!/usr/bin/env python3
"""Squash-merge a PR after its named check passes on its current head."""

import argparse
import json
import subprocess
import sys
from time import monotonic, sleep


def check_passed(pages: list[dict], head: str, name: str) -> bool:
    runs = [run for page in pages for run in page["check_runs"]
            if run["head_sha"] == head and run["name"] == name]
    for run in runs:
        if run["status"] == "completed" and run["conclusion"] != "success":
            raise RuntimeError(f"check {name!r} on {head} finished with {run['conclusion']}")
    return bool(runs) and all(run["status"] == "completed" for run in runs)


def merge_pr(repo: str, pr: int, check: str, timeout: int) -> None:
    deadline = monotonic() + timeout

    def remaining() -> float:
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def read(*args: str):
        result = subprocess.run(["gh", *args], stdout=subprocess.PIPE, text=True,
                                check=True, timeout=remaining())
        return json.loads(result.stdout)

    view = ["pr", "view", str(pr), "--repo", repo, "--json"]
    head = read(*view, "headRefOid")["headRefOid"]
    if not head:
        raise RuntimeError("GitHub returned an empty PR head")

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

    subprocess.run(["gh", "pr", "merge", str(pr), "--repo", repo, "--squash",
                    "--match-head-commit", head], check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--check", required=True, metavar="NAME")
    parser.add_argument("--timeout", type=int, default=900, metavar="SECONDS",
                        help="maximum wait for the check and CLEAN merge state (default: 900 seconds)")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        merge_pr(args.repo, args.pr, args.check, args.timeout)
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
