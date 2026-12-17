"""Check a draft task form and warn about overlapping work before filing it."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import run_workers as launcher  # before autopilot_github, which imports it by its script name
    from .autopilot_github import refs, run
    from .new_hub import ERRORS, KIT, LIST_LIMIT, checkout_repo, detail, repo_name
else:
    import run_workers as launcher
    from autopilot_github import refs, run
    from new_hub import ERRORS, KIT, LIST_LIMIT, checkout_repo, detail, repo_name

FORM = KIT / "templates/github/ISSUE_TEMPLATE/task.yml"


def validate(body):
    labels = re.findall(r"^      label: (.+)$", FORM.read_text(encoding="utf-8"), re.M)
    form_names = {label.casefold() for label in labels}
    sections = re.split(r"(?im)^### ([^\r\n]+?)[ \t]*\r?$", body)
    fields = {}
    for name, value in zip(sections[1::2], sections[2::2]):
        name = name.casefold()
        if name in fields and name in form_names:
            raise ValueError(f"duplicate form section: {name}")
        fields[name] = value.strip()
    for label in labels:
        if label.casefold() not in fields:
            raise ValueError(f"missing form section: {label}")
    for label in ("Goal", "Done check"):
        if fields[label.casefold()] in {"", "_No response_"}:
            raise ValueError(f"supply {label}")

    try:
        paths = launcher._allowed_paths(body)
    except ValueError as exc:
        raise ValueError(f"Allowed paths: {exc}") from exc
    if not paths:
        raise ValueError("supply Allowed paths")
    blocked = re.split(r"(?m)^#{1,6}[ \t]", fields["blocked by"], maxsplit=1)[0].strip()
    if blocked.lower() != "none" and not re.fullmatch(r"#[1-9][0-9]*(?:(?:\s*,\s*|\s+)#[1-9][0-9]*)*", blocked):
        raise ValueError("Blocked by must contain #N references or none")


# The launcher's commands name their worktree: codex_cmd with -C, claude_cmd with --name.
# Worktree paths can contain spaces; the <n>-<slug> branch folder never does.
WORKER_COMMANDS = (
    re.compile(r"(?:^|[/ ])codex exec .*?-C (.+?) -o .+?\.result\.md -(?:\s|$)"),
    re.compile(r"(?:^|[/ ])claude -p .*?--name (/.*?-wt/\d+-[a-z0-9-]*)(?:\s|$)"),
)


def running_issues(repo, run=run):
    # Worktrees and logs survive a finished worker, so neither is evidence of a live process.
    numbers = set()
    for line in run(["ps", "-axww", "-o", "command="], check=True).stdout.splitlines():
        match = next(filter(None, (pattern.search(line) for pattern in WORKER_COMMANDS)), None)
        if not match:
            continue
        wt = Path(match[1])
        number = re.match(r"^(\d+)-", wt.name)
        if number and wt.parent.name.casefold() == repo_name(repo).casefold() + "-wt" and wt.exists():
            if checkout_repo(wt).casefold() == repo.casefold():
                numbers.add(int(number[1]))
    return numbers


def active_work(repo, run=run, launches=()):
    """Find the repo's active issues, which the worker launcher refuses to collide with.

    An issue is active while a worker runs for it, an open PR closes it, or a launch holds it. launches lists what
    launches hold as (issue, why, the body its worker starts from, PR). A launch in progress holds its issues with no
    PR. A launch's new PR holds its issue until GitHub lists the PR as closing the issue or the PR is no longer open,
    because GitHub can list a new PR, or link it to its issue, some time after it opens.

    Return the numbers of the open issues; for each active issue why it is active and the bodies whose Allowed paths
    it reserves, its current body and those its launches started from; and the new PRs that hold their issues no
    longer. An active issue can be closed already, so the open issues can omit it. Its current body then comes from
    its own view, and is None if GitHub cannot show it.
    """
    def listed(kind, fields):
        cmd = ["gh", kind, "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT, "--json", fields]
        return json.loads(run(cmd, check=True).stdout)

    def view(kind, number, field):
        cmd = ["gh", kind, "view", str(number), "--repo", repo, "--json", field]
        return json.loads(run(cmd, check=True).stdout)[field]

    def current(number):
        try:
            return view("issue", number, "body")
        except (subprocess.SubprocessError, OSError, ValueError, KeyError):
            return None

    reasons = dict.fromkeys(sorted(running_issues(repo, run)), "a running worker")
    prs = listed("pr", "number,closingIssuesReferences")
    linked = set()
    for pr in prs:
        for number in refs(pr, f"https://github.com/{repo}"):
            reasons.setdefault(number, f"open PR #{pr['number']}")
            linked.add(number)
    shown = {pr["number"] for pr in prs}
    started, ended = {}, set()
    for number, why, body, pr in launches:
        if pr is not None and (number in linked or pr not in shown and view("pr", pr, "state") != "OPEN"):
            ended.add(pr)
            continue
        reasons.setdefault(number, why)
        started.setdefault(number, []).append(body)
    bodies = {issue["number"]: issue["body"] for issue in listed("issue", "number,body")}
    active = {n: (why, list(dict.fromkeys([bodies[n] if n in bodies else current(n), *started.get(n, [])])))
              for n, why in reasons.items()}
    return set(bodies), active, ended


def warn_overlaps(repo, body):
    for message in launcher.active_overlaps(0, body, active_work(repo)[1]):
        print(f"warning: {message}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("file", type=Path, metavar="FILE.md")
    args = parser.parse_args(argv)
    try:
        repo_name(args.repo)
        body = args.file.read_text(encoding="utf-8")
        validate(body)
        warn_overlaps(args.repo, body)
    except ERRORS as exc:
        print(f"issue_check: {detail(exc)}", file=sys.stderr)
        return 1
    print(f"OK {args.file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
