"""Check a draft task form and warn about overlapping work before filing it."""

import argparse
import json
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

if __package__:
    from . import run_workers as launcher  # before autopilot_github, which imports it by its script name
    from .autopilot_github import refs, run
    from .new_hub import ERRORS, KIT, LIST_LIMIT, detail, github_repo, repo_name
else:
    import run_workers as launcher
    from autopilot_github import refs, run
    from new_hub import ERRORS, KIT, LIST_LIMIT, detail, github_repo, repo_name

FORM = KIT / "templates/github/ISSUE_TEMPLATE/task.yml"
USED_BY = ("a kit issue needs one section `### Used by`. It holds the two lines `- Started by: <path>` and "
           "`- First use: <project>`, or the one line `Adds no feature` for a fix, a removal or a text change. "
           "<path> is one repo-relative file that is in the kit or matches Allowed paths, and no .md guide")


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


def check_used_by(repo, body, run=run):
    """Refuse an issue of the kit's own repo that does not say what starts its feature and who uses it first."""
    try:
        origin = run(["git", "remote", "get-url", "origin"], cwd=KIT, check=True).stdout.strip()
        if github_repo(origin).casefold() != repo.casefold():
            return
    except (subprocess.CalledProcessError, ValueError):
        return  # the kit's checkout names no GitHub repo
    parts = re.split(r"(?im)^### Used by[ \t]*\r?$", body)
    section = re.split(r"(?m)^#{1,6}[ \t]", parts[1], maxsplit=1)[0] if len(parts) == 2 else ""
    lines = [line.strip() for line in section.splitlines() if line.strip()]
    if lines == ["Adds no feature"]:
        return
    feature = re.fullmatch(r"- Started by: *([\w./-]+)\n- First use: *\S.*", "\n".join(lines))
    path = feature[1] if feature else ""
    repo_relative = {"", ".", ".."}.isdisjoint(path.split("/"))
    if repo_relative and not path.lower().endswith(".md") and not (KIT / path).is_dir():
        with suppress(ValueError):  # a new file outside Allowed paths, or Allowed paths that cannot be read
            if not (KIT / path).is_file():
                launcher._check_changed_paths([path], launcher._allowed_paths(body))
            return
    raise ValueError(USED_BY)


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
            origin = run(["git", "remote", "get-url", "origin"], cwd=wt, check=True).stdout.strip()
            if github_repo(origin).casefold() == repo.casefold():
                numbers.add(int(number[1]))
    return numbers


def issue_body(repo, number, run=run):
    """The body of an issue that the open issues omit, or None if GitHub cannot show it."""
    cmd = ["gh", "issue", "view", str(number), "--repo", repo, "--json", "body"]
    try:
        return json.loads(run(cmd, check=True).stdout)["body"]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        return None


class ActiveWork(dict):
    """Every active issue. The launcher refuses them all, but compares paths only with items(): the kit's own work."""
    def __init__(self, own, forks):
        super().__init__(forks | own)
        self.items = own.items


def active_work(repo, run=run):
    """Find the repo's active issues, which the worker launcher refuses to collide with.

    An issue is active while a worker runs for it or an open PR closes it. Return the numbers of the open issues, and
    for each active issue why it is active and the body whose Allowed paths it reserves. An active issue can be closed
    already, so the open issues can omit it. Its body then comes from its own view, or is None if GitHub cannot show
    it. An issue that only PRs from forks close reserves no paths.
    """
    def listed(kind, fields):
        cmd = ["gh", kind, "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT, "--json", fields]
        return json.loads(run(cmd, check=True).stdout)

    reasons = dict.fromkeys(sorted(running_issues(repo, run)), "a running worker")
    forks = {}
    for pr in listed("pr", "number,isCrossRepository,closingIssuesReferences"):
        for number in refs(pr, f"https://github.com/{repo}"):
            (forks if pr["isCrossRepository"] else reasons).setdefault(number, f"open PR #{pr['number']}")
    bodies = {issue["number"]: issue["body"] for issue in listed("issue", "number,body")}
    own = {n: (why, bodies[n] if n in bodies else issue_body(repo, n, run)) for n, why in reasons.items()}
    return set(bodies), ActiveWork(own, {n: (why, None) for n, why in forks.items()})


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
        check_used_by(args.repo, body)
        warn_overlaps(args.repo, body)
    except ERRORS as exc:
        print(f"issue_check: {detail(exc)}", file=sys.stderr)
        return 1
    print(f"OK {args.file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
