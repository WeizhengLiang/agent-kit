"""Check a draft task form and warn about overlapping work before filing it."""

import argparse
import json
import re
import subprocess
import sys
from contextlib import suppress
from graphlib import CycleError, TopologicalSorter
from importlib import import_module
from pathlib import Path

if __package__:
    from . import run_workers as launcher  # before autopilot_github, which imports it by its script name
    from .autopilot_github import approved, blockers, gh, refs, run
    from .new_hub import ERRORS, KIT, LIST_LIMIT, detail, github_repo, repo_name
else:
    import run_workers as launcher
    from autopilot_github import approved, blockers, gh, refs, run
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


def plan(repo, body):
    """Warn about the names in the draft's lists. Return the line about the open issues that are approved or active."""
    names = import_module(f"{__package__}.names" if __package__ else "names")  # the launcher and autopilot need none
    draft = names.listed(body)
    if not draft.changes and launcher.new_hub.is_kit(repo):
        print("warning: a kit issue needs the section `### Changes`, only with lines `- <file>: <name>, <name>`")
    open_issues, active = active_work(repo)
    listed = gh(None, "issue", "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT, "--json",
                "number,state,labels,body")
    texts = {i["number"]: i["body"] for i in listed if approved(i) or i["number"] in dict(active.items())}
    lists = {n: names.listed(texts[n]) for n in sorted(texts)}
    files = sorted({file for own in (draft, *lists.values()) for part in own for file, _ in part})
    query = " ".join(f"f{i}: object(expression: {json.dumps(f'refs/heads/main:{file}')}) {{ ... on Blob {{ text }} }}"
                     for i, file in enumerate(files))
    query = 'query={{ repository(owner: "{}", name: "{}") {{ {} }} }}'.format(*repo.split("/"), query)
    blobs = gh(None, "api", "graphql", "-f", query)["data"]["repository"] if files else {}
    there = {file: names.split(file, blob["text"] or "" if blob else None) for file, blob in zip(files, blobs.values())}
    for (file, name), new in {**draft.uses, **draft.changes}.items():
        if not new and name not in there[file]:
            print(f"warning: {file}: {name} does not exist on main and is not marked `new`")
    for n, own in lists.items():
        advice = f"follow-up of #{n}", f"agree on the connection with #{n} first"
        for text, found in zip(advice, names.meet(draft, own, there)):
            if found:
                print(f"warning: {text}: {', '.join(found)}")

    by_files = {a: {b for b in lists if any(launcher.active_overlaps(a, texts[a], {b: ("", texts[b])}))} for a in lists}
    # An issue without a list can change each name in its Allowed paths, so it changes `*` of the listed files in them.
    locks = {n: own if own.changes else own._replace(changes={(file, names.WHOLE) for file in files if any(
        launcher.active_overlaps(0, f"### Allowed paths\n`{file}`", {n: ("", texts[n])}))}) for n, own in lists.items()}
    by_names = {a: {b for b in lists if a != b and any(names.meet(locks[a], locks[b], there))
                    or b in by_files[a] and not (lists[a].changes or lists[b].changes)} for a in lists}
    blocked = {n: {int(ref) for ref in blockers(texts[n]) if ref.isdigit()} & open_issues for n in lists}
    # Of two issues that meet, the one that uses a new name waits for the other one. Else the higher number waits.
    waits, chains = {n: blocked[n] & lists.keys() for n in lists}, {}
    needs = {a: {b for b in by_names[a] if names.meet(names.Lists((), [
        (file, name) for file, name in lists[a].uses if name not in there[file]]), locks[b], there)[1]} for a in lists}
    for a, b in [(a, b) for first in (needs, by_names) for a in reversed(lists) for b in first[a]]:
        with suppress(CycleError):  # b already waits for a
            TopologicalSorter({**waits, a: waits[a] | {b}}).prepare()
            waits[a].add(b)
    files_most = names.at_once(by_files, {n for n in lists if not blocked[n]})
    names_most = names.at_once(by_names, {n for n in lists if not blocked[n] | waits[n] & needs[n]})
    for n in TopologicalSorter(waits).static_order():
        chains[n] = max((chains[m] for m in waits[n]), key=len, default=[]) + [n]
    chain = max(chains.values(), key=len, default=[])
    return (f"plan: {len(lists)} approved issues are open. At once: {names_most} by names, {files_most} by files. "
            f"Longest chain: {len(chain)}" + f" ({' → '.join(f'#{n}' for n in chain)})" * bool(chain))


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
    try:
        print(plan(args.repo, body))
    except launcher.FAILURES as exc:  # the plan only informs. A program can write its reason only to stdout
        exc.stderr = getattr(exc, "stderr", None) or getattr(exc, "stdout", None)
        print(f"warning: the plan cannot be read: {detail(exc)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
