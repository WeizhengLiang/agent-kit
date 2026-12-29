"""Print the watch report of parallel work: what a lock on names would have done to the merged PRs of a checkout."""

import argparse
import ast
import re
import sys
from collections import Counter, defaultdict, namedtuple
from functools import partial
from itertools import pairwise
from pathlib import Path

import run_workers as launcher  # issue_check loads it under this name in a package too

_, github = launcher._checks()
ENOUGH = 15  # after so many issues the owner decides whether the lock moves from files to names
MAIN, WHOLE, NEW = "refs/remotes/origin/main", "*", "new *"
VERDICTS = {(True, True): "right to wait", (True, False): "waited for nothing", (False, True): "missed a conflict",
            (False, False): "right to run at once"}  # by (the lock says wait, Git conflicts)
Lists = namedtuple("Lists", "changes uses")


def listed(body):
    """An issue's lists `### Changes` and `### Uses`, which the issues reference explains, each as {(file, name): is it
    marked new}. A line of another form makes both empty."""
    lists, parts = Lists({}, {}), re.split(r"(?im)^### (Changes|Uses)[ \t]*\r?$", body)
    for section, text in zip(parts[1::2], parts[2::2]):
        for line in re.split(r"(?m)^#{1,6}[ \t]", text, maxsplit=1)[0].replace("`", "").splitlines():
            if item := re.fullmatch(r"\s*- (.+?): *(\S.*)", line):
                # A heading can hold a comma, so in a guide only a comma before the next heading ends a name.
                comma = r",\s*(?=(?:new )?[#*])" if item[1].endswith(".md") else r",\s*"
                for name in filter(None, map(str.strip, re.split(comma, item[2]))):
                    key = item[1], name if name == NEW else name.removeprefix("new ")
                    getattr(lists, section.lower())[key] = name.startswith("new ")
            elif line.strip().lower() not in ("", "none", "_no response_"):
                return Lists({}, {})
    return lists


def meet(a, b):
    """The names that two issues both change, and those that one of them changes and the other one uses. A class holds
    its methods, and `*` each name of its file. Nobody knows yet which names `new *` stands for: it meets only `*`."""
    def shared(left, right):
        return sorted({f"{file}: {max(x, y, key=len)}" for file, x in left for path, y in right if file == path and (
            WHOLE in (x, y) or NEW not in (x, y) and (f"{x}.".startswith(f"{y}.") or f"{y}.".startswith(f"{x}.")))})
    return shared(a.changes, b.changes), shared(a.changes, b.uses) + shared(a.uses, b.changes)


def at_once(waits, left):
    """The size of the largest group of the issues in left in which none waits for another. waits is {issue: others}."""
    if not left:
        return 0
    n = min(left, key=lambda n: len(waits[n] & left))
    with_n = 1 + at_once(waits, left - waits[n] - {n})
    return with_n if len(waits[n] & left) < 2 else max(with_n, at_once(waits, left - {n}))


def split(path, text):
    """The lines of each name in a file, without imports and empty lines. `*` has the lines outside every name, so also
    all lines of a file that is no script or guide, or that cannot be read."""
    lines, found = text.split("\n"), defaultdict(list)
    owners, heading, code = [{WHOLE}] * len(lines), WHOLE, False
    for i, line in enumerate(lines if path.endswith(".md") else ()):
        code ^= line.lstrip().startswith(("```", "~~~"))  # a code block holds no headings
        heading = line.replace("`", "").strip() if not code and re.match(r"#{1,6}\s", line) else heading
        owners[i] = {heading}
    try:
        tree = ast.parse(text if path.endswith(".py") else "")
    except (SyntaxError, ValueError, RecursionError):
        tree = ast.parse("")
    tree.names = {WHOLE}
    for node in ast.walk(tree):  # a statement comes after the one around it, so a line keeps its innermost name
        for child in ast.iter_child_nodes(node):
            child.names = node.names
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child.names = {".".join([*(node.names - {WHOLE}), child.name])}
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                child.names = set()
            elif WHOLE in node.names and isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = getattr(child, "targets", None) or [child.target]
                child.names = {part.id for target in targets for part in ast.walk(target)
                               if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)} or node.names
            if isinstance(child, ast.stmt):
                first = min(part.lineno for part in (child, *getattr(child, "decorator_list", ()))) - 1
                while first and not lines[first - 1].partition("#")[0].strip():
                    first -= 1  # a comment belongs to the statement below it
                owners[first:child.end_lineno] = [child.names] * (child.end_lineno - first)
    for line, names in zip(lines, owners):
        for name in names if line.strip() else ():
            found[name].append(line)
    return found


def changed_names(checkout, old, new):
    """The names that differ between two commits, as {file: {name: is it missing in the old commit}}."""
    changed, show = {}, partial(github.run, cwd=checkout, check=False, errors="surrogateescape")
    for path in launcher._changed_paths(checkout, github.run, old, new):
        # A missing file has no text, and so no names.
        before, after = (split(path, show(["git", "show", f"{commit}:{path}"]).stdout) for commit in (old, new))
        changed[path] = {n: n not in before for n in {**before, **after} if before.get(n) != after.get(n)}
    return changed


def watch(checkout):
    """The lines of the report. Two PRs are neighbours when their commits follow each other on main."""
    repo, run = launcher.new_hub.checkout_repo(checkout), partial(github.run, cwd=checkout)
    options = "--repo", repo, "--limit", launcher.new_hub.LIST_LIMIT, "--json"
    issues = github.gh(checkout, "issue", "list", "--state", "all", *options, "number,body")
    bodies = {issue["number"]: issue["body"] for issue in issues if listed(issue["body"]).changes}
    prs = {(pr["mergeCommit"] or {}).get("oid"): pr for pr in github.gh(
        checkout, "pr", "list", "--state", "merged", *options, "number,mergeCommit,closingIssuesReferences")}
    run(["git", "fetch", "-q", "--no-write-fetch-head", "origin", f"+refs/heads/main:{MAIN}"])
    history = run(["git", "log", "--first-parent", "--reverse", "--format=%H", MAIN, "--"]).stdout.split()
    rows, totals, seen, last = [f"# Watch report of {repo}", ""], Counter(), set(), None
    for parent, commit in pairwise(history):
        numbers = bodies.keys() & github.refs(prs[commit], f"https://github.com/{repo}") if commit in prs else set()
        if not numbers:
            last = None
            continue
        pr, lists = prs[commit]["number"], listed("\n".join(bodies[n] for n in numbers))
        changed = changed_names(checkout, parent, commit)
        missing = [f"{path}: {name}" for path, found in changed.items() for name, new in found.items() if not any(
            file == path and (own in (WHOLE, name) or name.startswith(f"{own}.") or new and own == NEW)
            for file, own in lists.changes)]
        rows.append(f"- #{pr} changed names that its issue does not list: {', '.join(missing) or 'none'}")
        if last and last[2].keys() & changed.keys():
            waits = sum(meet(last[1], lists), [])
            merge = run(["git", "merge-tree", "--write-tree", f"--merge-base={parent}", commit, last[3]], check=False)
            verdict = VERDICTS[bool(waits), merge.returncode == 1 or bool(merge.check_returncode())]  # 2: an error
            totals[verdict] += 1
            rows.append(f"- #{last[0]}, then #{pr}: {verdict}" + f" ({', '.join(waits)})" * bool(waits))
        seen, last = seen | numbers, (pr, lists, changed, parent)
    counts = [f"{verdict} {totals[verdict]}" for verdict in list(VERDICTS.values())[:3]]
    return [*rows, "", " · ".join([*counts, f"{len(seen)} of {ENOUGH} issues"])]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, metavar="CHECKOUT")
    try:
        print(*watch(parser.parse_args(argv).repo.expanduser().resolve()), sep="\n")
    except github.ERRORS as exc:
        sys.exit(f"names: {launcher.detail(exc)}")


if __name__ == "__main__":
    main()
