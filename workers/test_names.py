"""Names, the lock on them that is only watched, and the launcher that does not know them. GitHub is synthetic."""

import ast
import json
import subprocess
import sys
from itertools import combinations
from pathlib import Path
from random import Random

import pytest

import names
import run_workers

REPO = "octo/project"


def git(folder, *args):
    who = ["-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


def commit(folder, files):
    """Write the files, remove those whose text is None, and return the new commit."""
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            (folder / path).unlink()
        else:
            (folder / path).write_bytes(text if isinstance(text, bytes) else text.encode())
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "--allow-empty", "-m", "x")
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    return folder


# Item 1: the two sections


def test_the_sections_list_every_kind_of_name():
    body = """### Changes

- workers/a.py: main, Tool.run, Tool, LIMIT, new plan, new *
- `docs/with spaces/b.md`: `## One issue, one branch, one PR`, # Title, new ## Later, at last
- c.toml: *

### Uses
* a line of prose stops the lists

### Allowed paths
- workers/z.py: not_a_name
"""
    assert names.listed(body) == ({}, {})
    lists = names.listed(body.replace("* a line of prose stops the lists", "- workers/a.py: helper\n\n_No response_"))
    assert lists.changes == {
        ("workers/a.py", "main"): False, ("workers/a.py", "Tool.run"): False, ("workers/a.py", "Tool"): False,
        ("workers/a.py", "LIMIT"): False, ("workers/a.py", "plan"): True, ("workers/a.py", "new *"): True,
        ("docs/with spaces/b.md", "## One issue, one branch, one PR"): False,
        ("docs/with spaces/b.md", "# Title"): False, ("docs/with spaces/b.md", "## Later, at last"): True,
        ("c.toml", "*"): False}
    assert lists.uses == {("workers/a.py", "helper"): False}
    assert names.listed(body.replace("* a line of prose stops the lists", "None").replace("\n", "\r\n")).changes == lists.changes


@pytest.mark.parametrize("body", ["", "### Goal\nx", "### Changes\n", "### Changes\n_No response_\n### Uses\nnone",
                                  "### Changes\n- a.py main", "### Changes\n- a.py: main\nand more"])
def test_an_issue_without_a_readable_list_has_no_names(body):
    assert names.listed(body) == ({}, {})


# Item 2: the names that changed

SCRIPT = '''"""What the script does."""

import json
import os

LIMIT = 1
LEFT, (RIGHT, *REST) = 1, (2, 3)


def helper():
    return 1


# Why the tool exists.
@decorated(
    option=1)
class Tool:
    size = 1

    @property
    def run(self):
        value = 1
        def inner():
            return value
        return inner

    async def stop(self):
        import signal
        return signal


if LIMIT:
    LATE = 1

    def guarded():
        return 1

if __name__ == "__main__":
    helper()
'''


@pytest.mark.parametrize(("old", "new", "changed"), [
    ("return 1\n\n\n# Why", "return 2\n\n\n# Why", {"helper": False}),
    ("LIMIT = 1", "LIMIT = 2", {"LIMIT": False}),
    ("LEFT, (RIGHT", "LEFT,  (RIGHT", {"LEFT": False, "RIGHT": False, "REST": False}),
    ("# Why the tool exists.", "# Why.", {"Tool": False}),
    ("option=1", "option=2", {"Tool": False}),
    ("size = 1", "size = 2", {"Tool": False}),
    ("@property", "@cached", {"Tool.run": False}),
    ("value = 1", "value = 2", {"Tool.run": False}),
    ("return value", "return 2", {"Tool.run.inner": False}),
    ("return signal", "return 2", {"Tool.stop": False}),
    ("def stop", "def end", {"Tool.stop": False, "Tool.end": True}),
    ("LATE = 1", "LATE = 2", {"LATE": False}),
    ("def guarded():\n        return 1", "def guarded():\n        return 2", {"guarded": False}),
    ("What the script does", "What it does", {"*": False}),  # a line outside every name
    ("    helper()", "    Tool()", {"*": False}),
    ("import json\nimport os", "from json import (\n    load,\n    dump)", {}),
    ("import signal", "import signal as signal", {}),
    ("\n\n\ndef helper", "\n\n   \n\n\ndef helper", {}),
    ("def helper():\n    return 1\n\n\n", "", {"helper": False}),
    ("if LIMIT:", "def added():\n    pass\n\n\nif LIMIT:", {"added": True}),
])
def test_the_innermost_name_around_a_changed_line_changed(checkout, old, new, changed):
    assert SCRIPT.count(old) == 1
    before, after = commit(checkout, {"a.py": SCRIPT}), commit(checkout, {"a.py": SCRIPT.replace(old, new)})
    assert names.changed_names(checkout, before, after) == {"a.py": changed}


COMMENTS = """# Above the imports.
import os

# Above the limit.
LIMIT = 1


# Above the tool.
class Tool:
    # In the tool, above run.
    def run(self):
        # The first line of run.
        def inner():
            return 1
            # The last line of inner.
        # The last line of run.

    # Above stop.
    @property
    # Under the decorator.
    def stop(self):
        text = '''
    # In a text.
'''
        return text
    # The last line of the tool.


try:
    LATE = 1
    # The last line of the block.
except ValueError:
    # The first line of the other block.
    LATE = 2
# The last line.
"""


@pytest.mark.parametrize("script", [SCRIPT, COMMENTS], ids=["script", "comments"])
@pytest.mark.parametrize("added", ["import added", "from added import (  # why\n    # a part\n    one,\n)"])
def test_an_added_import_changes_no_name(script, added):
    """On each line and at each depth at which Python can read it."""
    lines, places = script.split("\n"), 0
    for place in range(len(lines) + 1):
        for depth in range(0, 16, 4):
            new = [" " * depth + line for line in added.split("\n")]
            text = "\n".join([*lines[:place], *new, *lines[place:]])
            try:
                count = sum(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(ast.parse(text)))
            except SyntaxError:
                continue
            if count > sum(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(ast.parse(script))):
                places += 1
                assert names.split("a.py", text) == names.split("a.py", script), text
    assert places > 25


@pytest.mark.parametrize(("comment", "name"), [
    ("Above the imports", "LIMIT"), ("Above the limit", "LIMIT"), ("Above the tool", "Tool"),
    ("In the tool, above run", "Tool.run"), ("The first line of run", "Tool.run.inner"),
    ("The last line of run", "Tool.stop"), ("Above stop", "Tool.stop"), ("Under the decorator", "Tool.stop"),
    ("In a text", "Tool.stop"), ("The last line of the block", "*"), ("The first line of the other block", "LATE"),
    ("The last line.", "*")])
def test_a_comment_belongs_to_the_statement_below_it(checkout, comment, name):
    assert COMMENTS.count(f"# {comment}") == 1
    before, after = (commit(checkout, {"a.py": text}) for text in (COMMENTS, COMMENTS.replace(f"# {comment}", "# New")))
    assert names.changed_names(checkout, before, after) == {"a.py": {name: False}}


GUIDE = """---
name: guide
---
Intro.

# Title
Text.

## Use `names.py`, or not
```sh
# no heading
run
```
More.

### Deep
End.
"""


@pytest.mark.parametrize(("old", "new", "changed"), [
    ("Intro.", "Start.", {"*": False}), ("Text.", "Words.", {"# Title": False}),
    ("run", "stop", {"## Use names.py, or not": False}), ("More.", "Less.", {"## Use names.py, or not": False}),
    ("# no heading", "# none", {"## Use names.py, or not": False}), ("End.", "End.\n\n\n", {}),
    ("### Deep", "### Low", {"### Deep": False, "### Low": True}),
])
def test_a_guide_changes_by_its_headings(checkout, old, new, changed):
    before, after = commit(checkout, {"a.md": GUIDE}), commit(checkout, {"a.md": GUIDE.replace(old, new)})
    assert names.changed_names(checkout, before, after) == {"a.md": changed}


@pytest.mark.parametrize(("path", "before", "after"), [
    ("a.toml", "x = 1\ny = 2\n", "x = 1\ny = 3\n"), ("a.png", b"\x89PNG\xff\x00", b"\x89PNG\xfe\x00"),
    ("a.py", "def broken(:\n", "def broken(::\n"), ("a.py", b"NAME = '\xff'\n", b"NAME = '\xfe'\n"),
    ("a.md", b"# Title\n\xff\n", b"# Title\n\xfe\n"), ("a.md", b"# Title \xff\n", b"# Title \xfe\n"),
    ("Makefile", "all:\n", "all: x\n")])
def test_another_type_or_an_unreadable_file_is_one_name(checkout, path, before, after):
    first, second, gone = (commit(checkout, {path: text}) for text in (before, after, None))
    assert names.changed_names(checkout, first, second) == names.changed_names(checkout, second, gone) == {path: {"*": False}}
    assert names.changed_names(checkout, gone, second) == {path: {"*": True}}


@pytest.mark.parametrize("broken", ["def one(:\n", b"def one():\n    return '\xff'\n"])
def test_a_script_that_one_commit_cannot_read_is_one_name(checkout, broken):
    good, bad, fixed = (commit(checkout, {"a.py": text}) for text in ("def one():\n    pass\n", broken, "def two():\n    pass\n"))
    assert names.changed_names(checkout, good, bad) == names.changed_names(checkout, bad, fixed) == {"a.py": {"*": False}}
    assert names.changed_names(checkout, good, fixed) == {"a.py": {"one": False, "two": True}}


@pytest.mark.parametrize("broken", [b"# One\n\xff\n", b"# One\n\n## \xff\n"])
def test_a_guide_that_one_commit_cannot_read_is_one_name(checkout, broken):
    good, bad, fixed = (commit(checkout, {"a.md": text}) for text in ("# One\n", broken, "# One\n\n## Two\n"))
    assert names.changed_names(checkout, good, bad) == names.changed_names(checkout, bad, fixed) == {"a.md": {"*": False}}
    assert names.changed_names(checkout, good, fixed) == {"a.md": {"## Two": True}}


@pytest.mark.parametrize(("path", "before", "after"), [
    ("a.py", "def one():\n    pass\n", "def one():\n    pass\n\n\none()\n"), ("a.py", "", "one()\n"),
    ("a.md", "# Title\n", "Intro.\n\n# Title\n"), ("a.toml", "", "x = 1\n")])
def test_the_first_line_outside_every_name_is_new_only_in_a_new_file(checkout, path, before, after):
    first, second = commit(checkout, {path: before, "b": ""}), commit(checkout, {path: after})
    assert names.changed_names(checkout, first, second) == {path: {"*": False}}
    assert names.changed_names(checkout, commit(checkout, {path: None}), second)[path]["*"] is True


def lose(folder, name):
    """Remove an object of the repository, so Git cannot read the file or the folder that name stands for."""
    oid = git(folder, "rev-parse", name)
    (folder / ".git/objects" / oid[:2] / oid[2:]).unlink()


@pytest.mark.parametrize("path", ["a.py", "docs/a.md", "a.toml", "docs/[a].md", ":a.md"])
def test_a_file_that_git_cannot_read_is_one_name(checkout, path):
    """A commit that does not have the file is another case, also for a path that Git could take for a pattern."""
    first, second, gone = (commit(checkout, {path: text}) for text in ("# One\n", "# One\n\n# Two\n", None))
    lose(checkout, f"{second}:{path}")
    assert names.changed_names(checkout, first, second) == names.changed_names(checkout, second, gone) == {path: {"*": False}}
    assert names.changed_names(checkout, gone, second) == {path: {"*": True}}
    assert names.read(checkout, gone, path) is None
    lose(checkout, f"{first}:{path}")
    assert names.changed_names(checkout, first, second) == {path: {"*": False}}


def test_a_file_in_a_folder_that_git_cannot_read_is_not_missing(checkout):
    head = commit(checkout, {"docs/a.md": "# One\n"})
    assert names.read(checkout, head, "docs/a.md") == "# One\n" and names.read(checkout, head, "docs/b.md") is None
    lose(checkout, f"{head}:docs")
    assert names.split("docs/a.md", names.read(checkout, head, "docs/a.md")) == {"*": None}


def test_only_a_file_that_git_cannot_read_shows_a_reason(checkout, capsys):
    first, gone = commit(checkout, {"a.py": "LIMIT = 1\n"}), commit(checkout, {"a.py": None})
    names.changed_names(checkout, first, gone)
    assert capsys.readouterr() == ("", "")
    lose(checkout, f"{first}:a.py")
    names.changed_names(checkout, first, gone)
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("names: a.py counts as one name: fatal: ") and err.count("\n") == 1 and first in err


def test_a_submodule_is_one_name(checkout):
    """A commit has only the number of its submodule's commit, so Git cannot read a file there."""
    commits = [commit(checkout, {"a.md": "# One\n"})]
    for oid in ("a" * 40, "b" * 40):
        git(checkout, "update-index", "--add", "--cacheinfo", f"160000,{oid},part")
        git(checkout, "commit", "-q", "-m", "x")
        commits.append(git(checkout, "rev-parse", "HEAD"))
    assert names.changed_names(checkout, *commits[:2]) == {"part": {"*": True}}
    assert names.changed_names(checkout, *commits[1:]) == {"part": {"*": False}}


@pytest.mark.parametrize(("before", "after", "changed"), [
    ("", "def load(): import plugin\n", {"load": True}), ("def load(): import plugin\n", "", {"load": False}),
    ("def load(): import plugin\n", "def start(): import plugin\n", {"load": False, "start": True}),
    ("def load(): import plugin\n", "def load(now): import plugin\n", {"load": False}),
    ("", "async def load(): import a; from b import c\n", {"load": True}),
    ("", "class Tool: from plugin import run\n", {"Tool": True}),
    ("class Tool:\n    size = 1\n", "class Tool:\n    size = 1\n    def load(self): import plugin\n", {"Tool.load": True}),
    ("@old\ndef load(): import plugin\n", "@old\ndef load(now): import plugin\n", {"load": False}),
    ("", "def load(): from plugin import (\n    one,\n    two)\n", {"load": True}),
    # The other lines of an import still count for nothing, as an import on a line of its own does.
    ("def load(): from plugin import (\n    one)\n", "def load(): from plugin import (\n    one,\n    two)\n", {}),
    ("def load():\n    import plugin\n", "def load():\n    import other\n", {}),
    # So does an import on the line of its function. The rest of this line counts.
    ("def load(): import plugin\n", "def load(): import other\n", {}),
    ("def load(): import plugin\n", "def load(): import plugin  # why\n", {}),
    ("def load(): import plugin\n", "def load(): from .other import (  # why\n    one)\n", {}),
    ("class Tool: from plugin import run\n", "class Tool: from other import run\n", {}),
    ("async def load(): import a; from b import c\n", "async def load(): from d import e\n", {}),
    ("def load(): import a; return 1\n", "def load(): import b, c; return 1\n", {}),
    ("def load(): import a; return 1\n", "def load(): import a; return 2\n", {"load": False}),
    ("def load(): run(); import a; stop()\n", "def load(): run(); stop()\n", {}),
    ("def load(): run()\n", "def load(): run(); import a\n", {}),
])
def test_a_function_on_one_line_with_an_import_is_a_name(checkout, before, after, changed):
    first, second = (commit(checkout, {"a.py": f"LIMIT = 1\n{text}"}) for text in (before, after))
    assert names.changed_names(checkout, first, second) == {"a.py": changed}


def test_a_moved_file_and_a_removed_file_change_every_name(checkout):
    first = commit(checkout, {"a.py": "import os\n\ndef one():\n    pass\n", "b.md": "# B\n"})
    second = commit(checkout, {"a.py": None, "b.md": None, "c.py": "import os\n\ndef one():\n    pass\n"})
    assert names.changed_names(checkout, first, second) == {
        "a.py": {"one": False}, "b.md": {"# B": False}, "c.py": {"one": True}}


# What a lock on names says


def lists(changes, uses=""):
    return names.listed(f"### Changes\n{changes}\n\n### Uses\n{uses}\n")


# What main has. The word `new` in a list decides nothing: an author can forget it, or main can have the name since.
THERE = {"a.py": names.split("a.py", "def one():\n    pass\n\n\nclass Tool:\n    def run(self):\n        pass\n"),
         "b.py": names.split("b.py", None), "c.py": names.split("c.py", "")}


@pytest.mark.parametrize(("mine", "other", "both"), [
    ("one", "one", ["a.py: one"]), ("one", "two", []), ("one", "one_more", []), ("Tool", "Tool.run", ["a.py: Tool.run"]),
    ("Tool.run", "Tool.stop", []), ("*", "one", ["a.py: one"]), ("*", "new *", ["a.py: new *"]),
    ("new plan", "new plan", ["a.py: plan"]), ("new plan", "plan", ["a.py: plan"]),
    ("new *", "new plan", ["a.py: plan"]), ("new *", "new Tool.stop", ["a.py: Tool.stop"]),
    ("new *", "plan", ["a.py: plan"]), ("new *", "Tool.stop", ["a.py: Tool.stop"]), ("new *", "new *", ["a.py: new *"]),
    ("new *", "one", []), ("new *", "Tool.run", []), ("new *", "new one", [])])
def test_two_issues_meet_in_the_same_name(mine, other, both):
    def meet(one, two):
        return names.meet(one, two, THERE)
    a, b = f"- a.py: {mine}", f"- a.py: {other}"
    assert meet(lists(a), lists(b)) == meet(lists(b), lists(a)) == (both, [])
    assert meet(lists("- b.py: x", a), lists(b)) == meet(lists(b), lists("- b.py: x", a)) == ([], both)
    assert meet(lists("- b.py: x", a), lists("- c.py: x", b)) == ([], [])  # both only use it
    assert meet(lists(a), lists(b.replace("a.py", "b.py"))) == ([], [])


@pytest.mark.parametrize(("mine", "other", "both"), [
    ("## v1", "## v1.1", []), ("## v1", "## v1. Later", []), ("## v1", "## v1.", []), ("## v1", "## v1", ["a.md: ## v1"]),
    ("*", "## v1.1", ["a.md: ## v1.1"]), ("new *", "## v1.1", ["a.md: ## v1.1"]), ("new *", "## v1", [])])
def test_a_heading_meets_only_the_same_heading(mine, other, both):
    there = {"a.md": names.split("a.md", "# Guide\n\n## v1\n")}
    a, b = f"- a.md: {mine}", f"- a.md: {other}"
    assert names.meet(lists(a), lists(b), there) == names.meet(lists(b), lists(a), there) == (both, [])


def test_a_missing_file_has_no_names_and_an_unreadable_one_only_the_whole_file():
    assert names.split("a.py", None) == names.split("a.md", None) == names.split("a.toml", None) == {}
    assert names.split("a.py", "") == names.split("a.md", "\n") == {"*": []}
    assert names.split("a.py", "def one(:") == names.split("a.md", "# One \udcff") == {"*": None}
    assert names.split("a.py", "def one():\r    return 1\r\n\rLIMIT = 1").keys() == {"*", "one", "LIMIT"}


def test_the_largest_group_is_exact():
    """Compared with every group of up to eight issues. In some of these, the issue that waits for the fewest others is in
    no largest group."""
    for seed in range(300):
        pick, size = Random(seed), seed % 9
        pairs = [pair for pair in combinations(range(size), 2) if pick.random() < 0.45]
        waits = {n: {a + b - n for a, b in pairs if n in (a, b)} for n in range(size)}
        groups = [set(group) for n in range(size + 1) for group in combinations(waits, n)]
        assert names.at_once(waits, set(waits)) == max(
            len(group) for group in groups if not any(waits[n] & group for n in group)), seed


def test_the_largest_group_of_many_issues_is_quick():
    row = {n: {n - 1, n + 1} & set(range(60)) for n in range(60)}
    assert names.at_once(row, set(row)) == 30
    assert names.at_once({n: set() for n in range(60)}, set(range(60))) == 60
    assert names.at_once({n: set(range(60)) - {n} for n in range(60)}, set(range(60))) == 1


# Item 5: the watch report

LINES = [f"    step({n})" for n in range(12)]


def tool(one=(), two=(), rest=""):
    """A script with two functions of twelve lines. one and two are the numbers of their changed lines, with the text."""
    def function(name, changes):
        rows = [dict(changes).get(n, line) for n, line in enumerate(LINES)]
        return "\n".join([f"def {name}():", *rows])
    return f"import os\n\n\n{function('one', one)}\n\n\n{function('two', two)}\n{rest}"


def changes(name):
    return f"### Goal\n\nx\n\n### Changes\n\n- tool.py: {name}\n"


# Each PR on main: its number, its issues with their bodies, and tool.py after it.
HISTORY = [
    (11, {1: changes("one")}, tool([(0, "    a()")])),
    (12, {2: changes("one")}, tool([(0, "    b()")])),  # the same line as #11
    (13, {3: changes("one")}, tool([(0, "    b()"), (11, "    c()")])),  # eleven lines away from #12's
    (14, {4: changes("two")}, tool([(0, "    b()"), (11, "    d()")], [(11, "    e()")])),  # #13's line, not listed
    (15, {5: "### Goal\n\nno list"}, tool([(0, "    f()"), (11, "    d()")], [(11, "    e()")])),
    (16, {6: changes("one") + "- new.toml: new *\n"}, tool([(0, "    g()"), (11, "    d()")], [(11, "    e()")])),
    (17, {7: "### Uses\n- tool.py: one\n### Changes\n- tool.py: two", 8: changes("new *")},
     tool([(0, "    g()"), (11, "    d()")], [(5, "    h()"), (11, "    e()")], "\n\ndef three():\n    pass\n")),
    (18, {9: "### Changes\n- other.md: *"}, None),
]


def merge_history(folder, history=HISTORY):
    """Commit each PR on main. Return what GitHub lists: the issues and the merged PRs. text can also be {file: text}."""
    commit(folder, {"tool.py": tool(), "other.md": "# Other\n"})
    issues, prs = [], []
    for number, bodies, text in history:
        files = text if isinstance(text, dict) else {"tool.py": text} if text else {"other.md": "# Other\nMore.\n"}
        if number == 16:
            files["new.toml"] = "x = 1\n"
        issues += [{"number": n, "body": body} for n, body in bodies.items()]
        prs.append({"number": number, "mergeCommit": {"oid": commit(folder, files)}, "closingIssuesReferences": [
            {"number": n, "url": f"https://github.com/{REPO}/issues/{n}"} for n in bodies]})
    return issues, prs[::-1]


def use_github(monkeypatch, issues, prs, broken=None, stream="stderr"):
    """Fake gh, and make origin's main the checkout's own branch. The Git command broken fails with a reason on stream."""
    real_run = subprocess.run

    def run(cmd, **kw):
        if cmd[0] == "gh":
            assert cmd[cmd.index("--repo") + 1] == REPO and cmd[cmd.index("--limit") + 1] == "1000000"
            wanted = {"issue": ("all", issues), "pr": ("merged", prs)}[cmd[1]]
            assert cmd[2] == "list" and cmd[cmd.index("--state") + 1] == wanted[0]
            fields = cmd[cmd.index("--json") + 1].split(",")
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{f: row[f] for f in fields} for row in wanted[1]]), "")
        if cmd[1] == broken:
            reason = f"fatal: {broken}\nis broken"
            streams = [text if kw["text"] else text.encode() for text in (reason * (stream == "stdout"), reason * (stream == "stderr"))]
            done = subprocess.CompletedProcess(cmd, 128, *streams)
            if kw["check"]:
                done.check_returncode()
            return done
        if cmd[:2] == ["git", "fetch"]:
            cmd = ["git", "update-ref", "refs/remotes/origin/main", "refs/heads/main"]
        return real_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)


def test_the_watch_report_has_each_verdict(checkout, monkeypatch, capsys):
    """#15 has no list, so it has no neighbours. #17 closes two issues, and #18 shares no file with it."""
    use_github(monkeypatch, *merge_history(checkout))
    before = git(checkout, "status", "--porcelain"), git(checkout, "rev-parse", "main")
    names.main(["--repo", str(checkout)])
    assert capsys.readouterr().out.splitlines() == [
        f"# Watch report of {REPO}", "",
        "- #11 changed names that its issue does not list: none",
        "- #12 changed names that its issue does not list: none",
        "- #11, then #12: right to wait (tool.py: one)",
        "- #13 changed names that its issue does not list: none",
        "- #12, then #13: waited for nothing (tool.py: one)",
        "- #14 changed names that its issue does not list: tool.py: one",
        "- #13, then #14: missed a conflict",
        "- #16 changed names that its issue does not list: none",
        "- #17 changed names that its issue does not list: none",
        "- #16, then #17: waited for nothing (tool.py: one)",  # #17 uses one
        "- #18 changed names that its issue does not list: none", "",
        "right to wait 1 · waited for nothing 2 · missed a conflict 1 · 8 of 15 issues"]
    assert (git(checkout, "status", "--porcelain"), git(checkout, "rev-parse", "main")) == before


def test_neighbours_that_can_run_at_once_count_only_as_issues(checkout, monkeypatch, capsys):
    use_github(monkeypatch, *merge_history(checkout, [
        (11, {1: changes("one")}, tool([(0, "    a()")])),
        (12, {2: changes("two")}, tool([(0, "    a()")], [(6, "    b()")]))]))
    names.main(["--repo", str(checkout)])
    out = capsys.readouterr().out.splitlines()
    assert "- #11, then #12: right to run at once" in out
    assert out[-1] == "right to wait 0 · waited for nothing 0 · missed a conflict 0 · 2 of 15 issues"


def test_new_names_wait_for_each_other(checkout, monkeypatch, capsys):
    """Both PRs add a function at the end of the file. Only the second issue gives the name. #13 calls it outside every
    name, which `new *` does not hold."""
    one, two = (f"\n\ndef {name}():\n    pass\n" for name in ("three", "four"))
    use_github(monkeypatch, *merge_history(checkout, [
        (11, {1: changes("new *")}, tool(rest=one)), (12, {2: changes("new four")}, tool(rest=one + two)),
        (13, {3: changes("new *")}, tool(rest=one + two + "\n\nfour()\n"))]))
    names.main(["--repo", str(checkout)])
    out = capsys.readouterr().out.splitlines()
    assert "- #11, then #12: right to wait (tool.py: four)" in out
    assert "- #13 changed names that its issue does not list: tool.py: *" in out


@pytest.mark.parametrize(("first", "second"), [("new *", "three"), ("three", "new *"), ("new *", "new *")])
def test_the_lock_knows_which_names_main_did_not_have(checkout, monkeypatch, capsys, first, second):
    """#11 adds three and #12 changes it. The commit before both decides what is new, not the word `new`."""
    added = "\n\ndef three():\n    pass\n"
    use_github(monkeypatch, *merge_history(checkout, [
        (11, {1: changes(first)}, tool(rest=added)), (12, {2: changes(second)}, tool(rest=added.replace("pass", "return 3")))]))
    names.main(["--repo", str(checkout)])
    name = "new *" if first == second else "three"
    assert f"- #11, then #12: right to wait (tool.py: {name})" in capsys.readouterr().out.splitlines()


def test_a_guide_with_an_unreadable_heading_leaves_the_report_readable(checkout, monkeypatch, capsys):
    """The daily report reads the output as UTF-8."""
    use_github(monkeypatch, *merge_history(checkout, [(11, {1: changes("one")}, {"other.md": b"# Other \xff\n"})]))
    names.main(["--repo", str(checkout)])
    out = capsys.readouterr().out
    assert out.encode() and "- #11 changed names that its issue does not list: other.md: *" in out.splitlines()


def test_a_file_with_only_other_imports_is_shared(checkout, monkeypatch, capsys):
    """Imports are no names, but Git does not know that, so their conflict is one that a lock on names misses."""
    use_github(monkeypatch, *merge_history(checkout, [
        (11, {1: changes("one")}, tool().replace("import os", "import re")),
        (12, {2: changes("two")}, tool().replace("import os", "import json"))]))
    names.main(["--repo", str(checkout)])
    assert "- #11, then #12: missed a conflict" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("listed", ["*", "Tool", "new *", "new Tool", "Tool.run"])
def test_a_listed_name_holds_the_names_in_it(checkout, monkeypatch, capsys, listed):
    """`new *` holds each name that the PR adds, but no name that was there, such as one."""
    text = tool([(0, "    a()")], rest="\n\nclass Tool:\n    def run(self):\n        pass\n")
    use_github(monkeypatch, *merge_history(checkout, [(11, {1: changes(listed)}, text)]))
    names.main(["--repo", str(checkout)])
    missing = {"*": "none", "Tool.run": "tool.py: one, tool.py: Tool"}.get(listed, "tool.py: one")
    assert f"- #11 changed names that its issue does not list: {missing}" in capsys.readouterr().out.splitlines()


def test_a_listed_heading_holds_only_itself(checkout, monkeypatch, capsys):
    guides = [{"guide.md": f"# Guide\n\n## v1\n{one}\n\n## v1.1\n{two}\n"} for one, two in ("ab", "ac", "dc")]
    body = "### Changes\n- guide.md: "
    use_github(monkeypatch, *merge_history(checkout, [
        (11, {1: f"{body}new *"}, guides[0]), (12, {2: f"{body}## v1"}, guides[1]), (13, {3: f"{body}## v1"}, guides[2])]))
    names.main(["--repo", str(checkout)])
    out = capsys.readouterr().out.splitlines()
    assert "- #12 changed names that its issue does not list: guide.md: ## v1.1" in out
    assert "- #13 changed names that its issue does not list: none" in out


def test_a_project_without_lists_has_an_empty_report(checkout, monkeypatch, capsys):
    """A PR without an issue, without a merge commit on main or with an issue of another repository is not watched."""
    issues, prs = merge_history(checkout, [(15, {5: "no list"}, tool([(0, "    a()")]))])
    issues.append({"number": 6, "body": changes("one")})
    prs[0]["closingIssuesReferences"].append({"number": 6, "url": "https://github.com/octo/other/issues/6"})
    prs += [{"number": 20 + i, "mergeCommit": oid and {"oid": oid}, "closingIssuesReferences": [
        {"number": 6, "url": f"https://github.com/{REPO}/issues/6"}]} for i, oid in enumerate([None, "a" * 40])]
    use_github(monkeypatch, issues, prs)
    names.main(["--repo", str(checkout)])
    assert capsys.readouterr().out.splitlines() == [
        f"# Watch report of {REPO}", "", "",
        "right to wait 0 · waited for nothing 0 · missed a conflict 0 · 0 of 15 issues"]


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
@pytest.mark.parametrize("broken", ["fetch", "merge-tree", "diff"])
def test_a_failed_git_command_ends_with_its_reason(checkout, monkeypatch, broken, stream):
    """`git diff` runs for bytes."""
    use_github(monkeypatch, *merge_history(checkout), broken=broken, stream=stream)
    with pytest.raises(SystemExit) as end:
        names.main(["--repo", str(checkout)])
    assert end.value.code == f"names: fatal: {broken} is broken"


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
@pytest.mark.parametrize("broken", ["show", "ls-tree"])
def test_a_failed_read_shows_its_reason_and_the_report_goes_on(checkout, monkeypatch, capsys, broken, stream):
    """#11 adds b.toml. Its parent does not have the file, and only `git ls-tree` can tell that."""
    history = merge_history(checkout, [(11, {1: "### Changes\n- b.toml: *"}, {"b.toml": "x = 1\n"})])
    use_github(monkeypatch, *history, broken=broken, stream=stream)
    names.main(["--repo", str(checkout)])
    out, err = capsys.readouterr()
    assert "- #11 changed names that its issue does not list: none" in out.splitlines()
    assert err == f"names: b.toml counts as one name: fatal: {broken} is broken\n"


# Item 7: the launcher, autopilot and the merge use only Allowed paths

PLAIN = {1: "### Goal\n\nx\n\n### Allowed paths\n\nworkers/a.py\n\n### Blocked by\n\nnone",
         2: "### Goal\n\nx\n\n### Allowed paths\n\nworkers/b.py\n\n### Blocked by\n\nnone",
         3: "### Goal\n\nx\n\n### Allowed paths\n\nworkers/**\n\n### Blocked by\n\nnone"}
# The names of issues 1 and 2 meet, and those of issues 1 and 3 do not. A lock on names would turn both results.
SECTIONS = {1: "\n\n### Changes\n\n- workers/a.py: main", 2: "\n\n### Changes\n\n- workers/a.py: main",
            3: "\n\n### Changes\n\n- workers/b.py: other\n\n### Uses\n\n- workers/b.py: main"}


@pytest.mark.parametrize("sections", [{}, SECTIONS], ids=["without", "with"])
def test_the_launcher_compares_only_allowed_paths(tmp_path, monkeypatch, capsys, sections):
    """The expected lines are those of the launcher before issue #213."""
    repo = tmp_path / "project"
    repo.mkdir()
    monkeypatch.setattr(run_workers, "owned_repo", lambda target: (REPO, repo))

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            body = PLAIN[int(cmd[3])] + sections.get(int(cmd[3]), "")
            out = json.dumps({"title": f"Issue {cmd[3]}", "body": body, "state": "OPEN"})
        elif cmd[0] == "gh":
            assert cmd[2] == "list", cmd
            out = "[]"
        else:
            out = "https://github.com/octo/kit" if "get-url" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    launch = ["--repo", str(repo), "--engine", "claude", "--dry-run"]
    assert run_workers.main([*launch, "1", "2"], run=run) == 0
    started = capsys.readouterr().out.splitlines()
    assert [line.split(" --")[0] for line in started] == [
        f"#{n}: would run in {repo}-wt/{n}-issue-{n} on {n}-issue-{n} from main: claude -p" for n in (1, 2)]
    assert run_workers.main([*launch, "1", "3"], run=run) == 1
    assert capsys.readouterr().out == "#3: failed: allowed path workers/** overlaps #1's workers/a.py\n"


def test_the_launcher_autopilot_and_the_merge_never_load_the_names():
    code = "import sys, autopilot, merge_pr, run_workers; print('names' in sys.modules, 'issue_check' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(names.__file__).parent, capture_output=True, text=True)
    assert (done.stdout, done.stderr) == ("False True\n", "")
