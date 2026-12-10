"""Check a draft task form and warn about overlapping work before filing it."""

import argparse
import re
import sys
from pathlib import Path

import run_workers as launcher
from autopilot import LIST_LIMIT, gh, refs
from new_hub import ERRORS, KIT, checkout_repo, command, detail, repo_name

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


def running_issues(repo):
    # Worktrees and logs survive a finished worker, so neither is evidence of a live process.
    numbers = set()
    for line in command("ps", "-axww", "-o", "command=").splitlines():
        match = next(filter(None, (pattern.search(line) for pattern in WORKER_COMMANDS)), None)
        if not match:
            continue
        wt = Path(match[1])
        number = re.match(r"^(\d+)-", wt.name)
        if number and wt.parent.name.casefold() == repo_name(repo).casefold() + "-wt" and wt.exists():
            if checkout_repo(wt).casefold() == repo.casefold():
                numbers.add(int(number[1]))
    return numbers


def warn_overlaps(repo, body):
    def listed(kind, fields):
        return gh(None, kind, "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT, "--json", fields)

    active = running_issues(repo)
    for pr in listed("pr", "closingIssuesReferences"):
        active.update(refs(pr, f"https://github.com/{repo}"))
    for issue in listed("issue", "number,body"):
        number = issue["number"]
        if number not in active:
            continue
        try:
            paths = launcher._allowed_paths(issue["body"])
            if not paths:
                raise ValueError("missing Allowed paths")
        except ValueError as exc:
            print(f"warning: cannot compare Allowed paths with active issue #{number}: {exc}")
            continue
        try:
            launcher._check_paths(0, body, [(number, path) for path in paths])
        except ValueError as exc:
            print(f"warning: {exc}")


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
