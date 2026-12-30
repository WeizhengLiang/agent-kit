"""Print the watch report of parallel work: what a lock on names would have done to the merged PRs of a checkout."""

import argparse
import ast
import os
import re
import sys
from collections import namedtuple
from itertools import accumulate, chain, pairwise
from pathlib import Path

import run_workers as launcher  # issue_check loads it under this name in a package too

_, github = launcher._checks()
MAIN, WHOLE, NEW = "refs/remotes/origin/main", "*", "new *"
VERDICTS = "right to wait", "waited for nothing", "missed a conflict", "right to run at once"
Lists = namedtuple("Lists", "changes uses")


def listed(body):
    """The two lists of an issue, each as {(file, name): is it marked new}. A line of another form makes both empty."""
    lists, parts = Lists({}, {}), re.split(r"(?im)^### (Changes|Uses)[ \t]*\r?$", body)
    for section, text in zip(parts[1::2], parts[2::2]):
        for line in re.split(r"(?m)^#{1,6}[ \t]", text, maxsplit=1)[0].replace("`", "").splitlines():
            if item := re.fullmatch(r"\s*- (.+?): *(\S.*)", line):
                comma = r",\s*(?=(?:new )?[#*])" if item[1].endswith(".md") else r",\s*"  # a heading can hold a comma
                for name in filter(None, map(str.strip, re.split(comma, item[2]))):
                    getattr(lists, section.lower())[item[1], re.sub(r"^new (?!\*$)", "", name)] = name[:4] == "new "
            elif line.strip().lower() not in ("", "none", "_no response_"):
                return Lists({}, {})
    return lists


def meet(a, b, there):
    """The names that two issues both change, and those that one of them changes and the other one uses. A class holds
    its methods, a heading only itself, `*` its file, and `new *` each name that there, {file: names on main}, lacks."""
    def shared(left, right):
        return sorted({f"{file}: {max(x, y, key=lambda name: (name[-1] != WHOLE, len(name)))}"
                       for file, x in left for path, y in right if file == path and (
                           WHOLE in (x, y) or NEW in (x, y) and not {x, y} & there[file].keys()
                           or x == y or x[0] != "#" and (x.startswith(f"{y}.") or y.startswith(f"{x}.")))})
    return shared(a.changes, b.changes), shared(a.changes, b.uses) + shared(a.uses, b.changes)


def at_once(waits, left):
    """The size of the largest group of the issues in left in which none waits for another. waits is {issue: others}."""
    n = min(left, key=lambda n: len(waits[n] & left), default=None)
    with_n = 1 + at_once(waits, left - waits[n] - {n}) if left else 0
    return max(with_n, at_once(waits, left - {n})) if left and len(waits[n] & left) > 1 else with_n


def split(path, text):
    """The lines of each name in a file, without imports and empty lines. A comment belongs to the statement below it.
    `*` has the lines outside every name, or None if the file cannot be read. The text None is a missing file."""
    lines = [] if text is None else ["", *re.split(r"\r\n?|\n", text)]  # line 1 is lines[1]
    owners, heading, code = [{WHOLE}] * len(lines), WHOLE, False
    try:
        tree = ast.parse("\n".join(lines[1:]) if path.endswith(".py") else "")
        for i, line in enumerate(lines if path.endswith(".md") else ()):
            code ^= line.lstrip().encode().startswith((b"```", b"~~~"))  # encode fails for a byte that is no UTF-8
            heading = line.replace("`", "").strip() if not code and re.match(r"#{1,6}\s", line) else heading
            owners[i] = {heading}
    except (SyntaxError, ValueError, RecursionError):
        return {WHOLE: None}
    named = {node.lineno for node in ast.walk(tree) if hasattr(node, "decorator_list")}  # functions and classes
    for i in {i for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
              for i in range(node.lineno, node.end_lineno + 1)}:  # now empty, but `def f(): import a` is `def f():`
        lines[i] = re.sub(r"(?<=[:;])\s*(import|from)\b[^;#]*(;|#.*)?", "", lines[i]).rstrip(";") * (i in named)
    top_comment = [*accumulate(range(len(lines) + 1), lambda top, i: top if re.match(r"\s*(#|$)", lines[i - 1]) else i)]
    tree.names = {WHOLE}
    for outer in ast.walk(tree):  # a statement comes after the one around it, so a line keeps its innermost name
        for node in ast.iter_child_nodes(outer):
            decorators, node.names = getattr(node, "decorator_list", None), outer.names
            if decorators is not None:  # a function or a class
                node.names = {".".join([*(outer.names - {WHOLE}), node.name])}
            elif WHOLE in outer.names and isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                node.names = {part.id for part in ast.walk(ast.Tuple(vars(node).get("targets") or [node.target]))
                              if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)} or outer.names
            if isinstance(node, ast.stmt):
                first, end = top_comment[[*(decorators or ()), node][0].lineno], top_comment[node.end_lineno + 1]
                owners[first:end] = [node.names] * (end - first)
    return {name: [line for line, names in zip(lines, owners) if name in names and line.strip()]
            for name in ({WHOLE}.union(*owners) if lines else ())}


def read(checkout, commit, path):
    """The text of a file, or None when the commit does not have it. A file that Git cannot read is one name."""
    file = github.run(["git", "show", f"{commit}:{path}", "--"], cwd=checkout, check=False, errors="surrogateescape")
    entry = file.returncode and github.run(["git", "ls-tree", commit, f":(literal){path}"], cwd=checkout, check=False)
    if failed := entry and (entry if entry.returncode else entry.stdout and file):  # empty when the path is not there
        print(f"names: {path} counts as one name:", *(failed.stderr or failed.stdout).split(), file=sys.stderr)
        return f"\udcff{commit}"  # no UTF-8, and different in each commit
    return None if file.returncode else file.stdout


def changed_names(checkout, old, new):
    """The names that differ between two commits, as {file: {name: is it missing in the old commit}}."""
    changed = {}
    for path in launcher._changed_paths(checkout, github.run, old, new):
        texts = [read(checkout, commit, path) for commit in (old, new)]
        parts = [split(path, text) for text in texts]
        before, after = [split("", text) for text in texts] if {WHOLE: None} in parts else parts  # one name in both
        changed[path] = {n: n not in before for n in {**before, **after} if before.get(n, []) != after.get(n, [])}
    return changed


def watch(checkout):
    """The lines of the report. Two PRs are neighbours when their commits follow each other on main."""
    repo = launcher.new_hub.checkout_repo(checkout)
    options = "--repo", repo, "--limit", launcher.new_hub.LIST_LIMIT, "--json"
    issues = github.gh(checkout, "issue", "list", "--state", "all", *options, "number,body")
    bodies = {issue["number"]: issue["body"] for issue in issues if listed(issue["body"]).changes}
    prs = {(pr["mergeCommit"] or {}).get("oid"): pr for pr in github.gh(
        checkout, "pr", "list", "--state", "merged", *options, "number,mergeCommit,closingIssuesReferences")}
    github.run(["git", "fetch", "-q", "--no-write-fetch-head", "origin", f"+refs/heads/main:{MAIN}"], cwd=checkout)
    log = github.run(["git", "log", "--first-parent", "--reverse", "--format=%H", MAIN, "--"], cwd=checkout)
    rows, seen, done, last = [f"# Watch report of {repo}", ""], [], set(), None
    for parent, commit in pairwise(log.stdout.split()):
        if not (numbers := commit in prs and bodies.keys() & github.refs(prs[commit], f"https://github.com/{repo}")):
            continue
        pr, lists = prs[commit]["number"], listed("\n".join(bodies[n] for n in numbers))
        changed = changed_names(checkout, parent, commit)
        missing = [f"{path}: {y}" for path, found in changed.items() for y, new in found.items() if not any(
            x in (WHOLE, NEW * new, y) or x[0] != "#" and y.startswith(f"{x}.") for p, x in lists.changes if p == path)]
        rows.append(f"- #{pr} changed names that its issue does not list: {', '.join(missing) or 'none'}")
        if last and last[4] == parent and last[2].keys() & changed.keys():
            there = {file: split(file, read(checkout, last[3], file)) for file in dict(chain(*last[1], *lists))}
            waits = sum(meet(last[1], lists, there), [])
            merge = github.run(["git", "merge-tree", "--write-tree", f"--merge-base={parent}", commit, last[3]],
                               cwd=checkout, check=False)
            seen.append(VERDICTS[2 * (not waits) + (merge.returncode != 1 and not merge.check_returncode())])  # 2 fails
            rows.append(f"- #{last[0]}, then #{pr}: {seen[-1]}" + f" ({', '.join(waits)})" * bool(waits))
        done, last = done | numbers, (pr, lists, changed, parent, commit)
    return [*rows, "", " · ".join([*(f"{v} {seen.count(v)}" for v in VERDICTS[:3]), f"{len(done)} of 15 issues"])]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, metavar="CHECKOUT")
    try:
        print(*watch(parser.parse_args(argv).repo.expanduser().resolve()), sep="\n")
    except github.ERRORS as exc:  # git diff writes bytes, and a program can write its reason only to stdout
        exc.stderr = os.fsdecode(getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or "")
        raise SystemExit(f"names: {launcher.detail(exc)}") from exc


if __name__ == "__main__":
    main()
