"""Validate rendered task forms without contacting GitHub."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import issue_check
import run_workers

SCRIPT = Path(__file__).with_name("issue_check.py")
BODY = """### Goal
Read input.

### Done check
Two examples pass.

### Proof to show
_No response_

### What we know
_No response_

### Limits
_No response_

### Allowed paths
`src/with spaces/**`, tests/test_?.py

### Blocked by
#1, #2
"""


# `gh issue list` and `gh pr list` print the file named after their kind. `gh issue view N` prints view-N, and
# fails as GitHub does when that file is missing.
GH = """#!/usr/bin/env python3
import sys
from pathlib import Path
kind, action = sys.argv[1:3]
assert '--repo' in sys.argv
if action == 'view':
    saved = Path('view-' + sys.argv[3])
    if not saved.exists():
        sys.exit('GraphQL: Could not resolve to an issue with the number of ' + sys.argv[3])
    print(saved.read_text())
else:
    assert action == 'list' and '--limit' in sys.argv
    print(Path(kind).read_text())
"""


@pytest.fixture
def check(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("gh", "ps"):
        exe = tmp_path / name
        exe.write_text(GH if name == "gh" else
                       "#!/usr/bin/env python3\nfrom pathlib import Path\nprint(Path('processes').read_text())\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    for name in ("issue", "pr"):
        (tmp_path / name).write_text("[]")
    (tmp_path / "processes").touch()

    def execute(body):
        (tmp_path / "draft.md").write_text(body)
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", "org/project", "draft.md"],
                              text=True, capture_output=True)
    return execute


def test_valid_form(check):
    result = check(BODY)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("bad_body", "field"), [
    (BODY.replace("### Limits", "### Other"), "Limits"),
    (BODY.replace("Read input.", "_No response_"), "Goal"),
    (BODY.replace("`src/with spaces/**`", "../escape"), "Allowed paths"),
    (BODY.replace("`src/with spaces/**`", "/absolute"), "Allowed paths"),
    (BODY.replace("spaces/**`", "spaces/**"), "Allowed paths"),
    *[(BODY.replace("#1, #2", token), "Blocked by")
      for token in ("", "1", "#0", "#1 and #2", "#3 none", "https://github.com/org/project/issues/1")],
])
def test_invalid_form(check, bad_body, field):
    result = check(bad_body)
    assert result.returncode == 1 and field in result.stdout + result.stderr


KIT_REPO = "team/agent-kit"
FEATURE = "- Started by: workers/tool.py\n- First use: project"
NO_FEATURE = "Adds no feature"


def kit_issue(*sections):
    return BODY + "".join(f"\n### Used by\n\n{section}\n" for section in sections)


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A kit checkout with KIT_REPO as its origin. It holds one script and one guide."""
    folder = tmp_path / "agent-kit"
    for name in ("workers/tool.py", "skills/guide.md"):
        (folder / name).parent.mkdir(parents=True)
        (folder / name).touch()
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", f"git@github.com:{KIT_REPO}.git"], check=True)
    monkeypatch.setattr(issue_check, "KIT", folder)
    return folder


@pytest.mark.parametrize("body", [
    kit_issue(FEATURE), kit_issue(NO_FEATURE), kit_issue(FEATURE).replace("\n", "\r\n"),
    kit_issue(FEATURE) + "\n### Notes\nMore text.\n",
    kit_issue(FEATURE.replace("tool.py", "tool.py  ").replace("\n", "\n\n")),
    kit_issue(FEATURE.replace("workers/tool.py", "tests/test_x.py")),  # a new file that Allowed paths names
    kit_issue(NO_FEATURE).replace("`src/with spaces/**`", "/absolute"),  # the rule reads no other section
    kit_issue(FEATURE).replace("`src/with spaces/**`", "/absolute"),
], ids=["feature", "no-feature", "crlf", "section-after-it", "spaces", "new-file", "bad-paths-no-feature",
        "bad-paths-existing-file"])
def test_kit_issue_says_what_starts_its_feature_and_who_uses_it_first(kit, body):
    issue_check.check_used_by(KIT_REPO, body)


@pytest.mark.parametrize("body", [
    BODY, kit_issue(""), kit_issue("_No response_"), kit_issue(FEATURE, NO_FEATURE),
    *[kit_issue(section) for section in (
        FEATURE.splitlines()[0], FEATURE.splitlines()[1], "- Started by: workers/tool.py\n- First use:",
        "- Started by:\n- First use: project", FEATURE.replace("\n", " "), f"{FEATURE}\n{NO_FEATURE}",
        f"{FEATURE}\n- First use: other", f"{NO_FEATURE}\nIt is a fix.", "Adds a feature")],
    kit_issue("Nothing yet.") + f"\n### Notes\n{FEATURE}\n",
], ids=["no-section", "empty", "no-response", "two-sections", "no-first-use", "no-start", "empty-first-use",
        "empty-start", "one-line", "both-forms", "three-lines", "extra-line", "other-text", "in-another-section"])
def test_kit_issue_without_a_valid_used_by_section_is_refused(kit, body):
    with pytest.raises(ValueError) as refusal:
        issue_check.check_used_by(KIT_REPO, body)
    assert str(refusal.value) == issue_check.USED_BY


@pytest.mark.parametrize("path", [
    "skills/guide.md", "tests/new.md", "tests/NEW.MD",  # a guide starts nothing, also a new one
    "workers/missing.py", "workers", "workers/", "tests/", ".", "..", "../agent-kit/workers/tool.py",
    "tests/../../tool.py", "/workers/tool.py", "{kit}/workers/tool.py",
    "tests/*.py", "tests/a.py,tests/b.py", "tests/a.py tests/b.py", "tests/a.py, tests/b.py", "<path>"])
def test_started_by_names_one_file_of_the_kit_that_is_no_guide(kit, path):
    body = kit_issue(FEATURE.replace("workers/tool.py", path.format(kit=kit))).replace("tests/test_?.py", "tests/**")
    with pytest.raises(ValueError) as refusal:
        issue_check.check_used_by(KIT_REPO, body)
    assert str(refusal.value) == issue_check.USED_BY


def test_new_file_needs_readable_allowed_paths(kit):
    body = kit_issue(FEATURE.replace("workers/tool.py", "tests/test_x.py"))
    for paths in ("/absolute, tests/**", "_No response_", ""):
        with pytest.raises(ValueError) as refusal:
            issue_check.check_used_by(KIT_REPO, body.replace("`src/with spaces/**`, tests/test_?.py", paths))
        assert str(refusal.value) == issue_check.USED_BY


@pytest.mark.parametrize(("origin", "applies"), [
    ("https://github.com/Team/Agent-Kit", True), ("https://github.com/other/agent-kit.git", False),
    ("https://gitlab.com/team/agent-kit.git", False), (None, False)])
def test_used_by_applies_only_to_the_repo_that_the_kit_checkout_names_as_origin(kit, origin, applies):
    command = ["set-url", "origin", origin] if origin else ["remove", "origin"]
    subprocess.run(["git", "-C", str(kit), "remote", *command], check=True)
    issue_check.check_used_by("org/project", BODY)
    if applies:
        with pytest.raises(ValueError):
            issue_check.check_used_by(KIT_REPO, BODY)
    else:
        issue_check.check_used_by(KIT_REPO, BODY)


def test_kit_draft_without_the_section_is_refused_with_both_forms(check, kit, capsys):
    draft = Path("draft.md")
    draft.write_text(BODY)
    assert issue_check.main(["--repo", KIT_REPO, str(draft)]) == 1
    error = capsys.readouterr().err
    assert error == f"issue_check: {issue_check.USED_BY}\n"
    assert all(form in error for form in ("### Used by", "- Started by: <path>", "- First use: <project>", NO_FEATURE))
    assert issue_check.main(["--repo", "org/project", str(draft)]) == 0
    draft.write_text(kit_issue(FEATURE))
    assert issue_check.main(["--repo", KIT_REPO, str(draft)]) == 0


def test_warns_only_for_overlapping_active_work(check, tmp_path):
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    (tmp_path / "processes").write_text(f"/bin/codex exec -C {wt} -o {wt.parent}/logs/8.result.md -\n")
    (tmp_path / "pr").write_text(json.dumps([
        {"number": 20 + n, "isCrossRepository": n == 5,  # #5's PR comes from a fork, so it reserves no paths
         "closingIssuesReferences": [{"number": n, "url": f"https://github.com/{repo}/issues/{n}"}]}
        for n, repo in [(5, "org/project"), (6, "org/project"), (7, "other/project"), (9, "org/project")]]))
    (tmp_path / "issue").write_text(json.dumps([
        {"number": n, "body": "Allowed paths: " + ("docs/**" if n == 9 else "tests/test_x.py")}
        for n in range(5, 10)]))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    out = result.stdout + result.stderr
    assert "#6" in out and "#8" in out and "warn" in out.lower()
    assert "#6 has open PR #26" in out and "#8 has a running worker" in out
    assert not any(f"#{n}" in out for n in [5, 7, 9])


@pytest.mark.parametrize("readable", [True, False])
def test_warns_for_a_closed_issue_that_is_still_active(check, tmp_path, readable):
    """The owner can close an issue while its worker runs. The open issues omit it, so its body comes from its own
    view, and an issue that cannot be read reserves every path."""
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    (tmp_path / "processes").write_text(f"/bin/codex exec -C {wt} -o {wt.parent}/logs/8.result.md -\n")
    if readable:
        (tmp_path / "view-8").write_text(json.dumps({"body": "Allowed paths: tests/test_?.py"}))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == ("warning: allowed path tests/test_?.py overlaps #8's tests/test_?.py "
                                             "(#8 has a running worker)" if readable else
                                             "warning: #8 cannot be read, so it reserves every path "
                                             "(#8 has a running worker)")


def test_warns_for_a_running_claude_build(check, tmp_path):
    wt = tmp_path / "local hub/project-wt/8-report"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "git@github.com:org/project.git"], check=True)
    command = run_workers.claude_cmd(wt, wt.parent / "logs/8.result.md", "/cache/uv")
    (tmp_path / "processes").write_text(" ".join(["/usr/local/bin/claude", *command[1:]]) + "\n")
    (tmp_path / "issue").write_text(json.dumps([{"number": 8, "body": "Allowed paths: tests/test_x.py"}]))
    result = check(BODY)
    assert result.returncode == 0, result.stderr
    assert "#8" in result.stdout and "warn" in result.stdout.lower()


# Issue #213: the names of an issue and the plan

# As GH, and the files of the folder main for `gh api graphql`. Each command goes to the file calls. The file broken
# holds a word and a stream: a command with this word fails, with its reason on this stream.
PLAN_GH = """#!/usr/bin/env python3
import json, re, sys
from pathlib import Path
with open('calls', 'a') as calls:
    calls.write(' '.join(sys.argv[1:3]) + '\\n')
if Path('broken').exists():
    word, stream = Path('broken').read_text().split()
    if word in ' '.join(sys.argv):
        print('HTTP 502:\\nno answer', file=getattr(sys, stream))
        sys.exit(1)
if sys.argv[1:3] == ['api', 'graphql']:
    query = sys.argv[sys.argv.index('-f') + 1]
    assert re.match(r'query=\\{ repository\\(owner: "[\\w-]+", name: "[\\w-]+"\\) \\{ f0: ', query), query
    files = {name: json.loads(path) for name, path in re.findall(
        r'(f\\d+): object\\(expression: ("[^"]*")\\) \\{ ... on Blob \\{ text \\} \\}', query)}
    # A tag main could take the place of the branch, so only its full name counts.
    assert files and all(path.startswith('refs/heads/main:') for path in files.values()), query
    files = {name: Path('main', path.removeprefix('refs/heads/main:')) for name, path in files.items()}
    found = {name: {'text': path.read_text()} if path.is_file() else {} if path.is_dir() else None
             for name, path in files.items()}
    print(json.dumps({'data': {'repository': found}}))
else:
    kind, action = sys.argv[1:3]
    assert action == 'list' and '--repo' in sys.argv and '--limit' in sys.argv
    print(Path(kind).read_text())
"""
SCRIPT_ON_MAIN = "import os\n\nLIMIT = 1\n\n\ndef main():\n    pass\n\n\nclass Tool:\n    def run(self):\n        pass\n"


def named(changes="", uses="", paths="src/new.py", blocked="none"):
    """A complete issue with the two sections, unless they are empty."""
    body = BODY.replace("`src/with spaces/**`, tests/test_?.py", paths).replace("#1, #2", blocked)
    sections = {"Changes": changes, "Uses": uses}
    return body + "".join(f"\n### {title}\n\n{text}\n" for title, text in sections.items() if text)


def filed(number, body, *labels):
    return {"number": number, "state": "OPEN", "body": body, "labels": [{"name": label} for label in labels]}


@pytest.fixture
def plan(check, tmp_path):
    """Check a draft against these open issues, while each PR of prs closes the issue with its number less 20."""
    (tmp_path / "gh").write_text(PLAN_GH)
    for path, text in {"tool.py": SCRIPT_ON_MAIN, "docs/a b.md": "# Title\n\n## Use it, or not\n", "x.toml": "a = 1\n"}.items():
        (tmp_path / "main" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "main" / path).write_text(text)

    def execute(draft, *issues, prs=()):
        (tmp_path / "issue").write_text(json.dumps(issues))
        (tmp_path / "pr").write_text(json.dumps([
            {"number": n, "isCrossRepository": fork, "closingIssuesReferences": [
                {"number": n - 20, "url": f"https://github.com/org/project/issues/{n - 20}"}]} for n, fork in prs]))
        (tmp_path / "calls").write_text("")
        result = check(draft)
        assert (result.returncode, result.stderr) == (0, "")
        *warnings, last = result.stdout.splitlines()
        assert "OK draft.md" in warnings
        return [line for line in warnings if line != "OK draft.md"], last
    return execute


def test_warns_of_a_follow_up_and_of_a_connection(plan):
    """The draft does not meet issue 3. Issues 4 and 5 are not approved. A PR of the repo's own makes 6 active, and one of a fork not 7."""
    follows = named("- tool.py: main, Tool")
    warnings, last = plan(
        named("- tool.py: main", "- tool.py: LIMIT\n- docs/a b.md: # Title"),
        filed(1, follows, "autopilot"), filed(2, named("- tool.py: LIMIT, new other", "- tool.py: main"), "autopilot"),
        filed(3, named("- tool.py: Tool.run, new *", "- docs/a b.md: # Title"), "autopilot", "pstack"),
        filed(4, follows), filed(5, follows, "autopilot", "needs-owner"),
        filed(6, follows.replace("src/new.py", "src/six.py")), filed(7, follows), prs=[(26, False), (27, True)])
    assert warnings == ["warning: follow-up of #1: tool.py: main",
                        "warning: agree on the connection with #2 first: tool.py: main, tool.py: LIMIT",
                        "warning: follow-up of #6: tool.py: main"]
    assert last == ("plan: 4 approved issues are open. At once: 1 by names, 2 by files. "
                    "Longest chain: 4 (#1 → #2 → #3 → #6)")


def test_a_new_name_meets_every_name_that_does_not_exist_yet(plan):
    every, one = named("- tool.py: new *"), named("- tool.py: new helper")
    assert plan(every, filed(1, one, "autopilot"))[0] == ["warning: follow-up of #1: tool.py: helper"]
    assert plan(one, filed(1, every, "autopilot"))[0] == ["warning: follow-up of #1: tool.py: helper"]
    assert plan(named("- x.toml: *", "- tool.py: new helper"), filed(1, every, "autopilot"))[0] == [
        "warning: agree on the connection with #1 first: tool.py: helper"]
    assert plan(every, filed(1, every, "autopilot"), filed(2, named("- tool.py: main"), "autopilot"))[0] == [
        "warning: follow-up of #1: tool.py: new *"]


@pytest.mark.parametrize("name", ["helper", "Tool.helper", "new helper"])
def test_a_new_name_needs_no_mark_to_meet_the_others(plan, name):
    """main decides which names exist. The author of either issue can forget the word `new`."""
    every, bare = named("- tool.py: new *"), name.removeprefix("new ")
    missing = [f"warning: tool.py: {name} does not exist on main and is not marked `new`"] * (name == bare)
    connection = f"warning: agree on the connection with #1 first: tool.py: {bare}"
    assert plan(named("- x.toml: *", f"- tool.py: {name}"), filed(1, every, "autopilot"))[0] == [*missing, connection]
    assert plan(named(f"- tool.py: {name}"), filed(1, every, "autopilot"))[0] == [
        *missing, f"warning: follow-up of #1: tool.py: {bare}"]
    assert plan(every, filed(1, named("- x.toml: *", f"- tool.py: {name}"), "autopilot"))[0] == [connection]
    last = plan(BODY, filed(1, every, "autopilot"), filed(2, named("- x.toml: *", f"- tool.py: {name}"), "autopilot"))[1]
    assert "At once: 1 by names" in last


def test_a_name_that_exists_is_not_new(plan):
    """An issue can say `new` about a name that another issue has added since."""
    assert plan(named("- tool.py: new *"), filed(1, named("- tool.py: new main"), "autopilot"))[0] == []


def test_warns_of_a_name_that_main_does_not_have(plan, tmp_path):
    """All files come with one question to GitHub, and issues without lists ask nothing."""
    warnings, _ = plan(named(
        "- tool.py: main, Tool, Tool.run, LIMIT, *, new plan, new *, gone, run\n- docs/a b.md: ## Use it, or not, ## Gone, now\n"
        "- x.toml: *, a\n- docs: *", "- gone.py: *, main, new later\n- tool.py: used"))
    assert warnings == [f"warning: {name} does not exist on main and is not marked `new`" for name in (
        "gone.py: *", "gone.py: main", "tool.py: used", "tool.py: gone", "tool.py: run", "docs/a b.md: ## Gone, now",
        "x.toml: a", "docs: *")]
    assert (tmp_path / "calls").read_text().count("api graphql") == 1
    assert plan(named("- gone.py: new *\n- tool.py: new plan"))[0] == []
    assert plan(named(), filed(1, named(), "autopilot"))[0] == []
    assert "api graphql" not in (tmp_path / "calls").read_text()


def test_only_a_kit_issue_needs_the_changes(plan, kit, monkeypatch, capsys):
    import new_hub
    monkeypatch.setattr(new_hub, "KIT", kit)
    draft = Path("draft.md")
    for changes, wanted in [("", True), ("- tool.py main", True), ("- tool.py: main\nand more", True),
                            ("- tool.py: main", False), ("- tool.py: new *", False)]:
        assert plan(named(changes))[0] == []  # org/project is not the kit's repo
        draft.write_text(named(changes) + f"\n### Used by\n\n{NO_FEATURE}\n")
        assert issue_check.main(["--repo", KIT_REPO, str(draft)]) == 0
        out = capsys.readouterr().out
        assert ("warning: a kit issue needs the section `### Changes`" in out) == wanted


NONE_OPEN = "plan: 0 approved issues are open. At once: 0 by names, 0 by files. Longest chain: 0"


def test_the_plan_compares_names_with_files(plan):
    """An issue without a list can change each name in its Allowed paths. Two issues that add any name meet."""
    one, two, three = (named(f"- tool.py: {name}", paths="tool.py") for name in ("main", "Tool", "new *"))
    assert plan(BODY) == ([], NONE_OPEN)
    assert plan(BODY, filed(1, one)) == ([], NONE_OPEN)
    assert plan(BODY, *[filed(n, body, "autopilot") for n, body in enumerate([one, two, three, three], 1)])[1] == (
        "plan: 4 approved issues are open. At once: 3 by names, 1 by files. Longest chain: 2 (#3 → #4)")
    assert plan(BODY, *[filed(n, body, "autopilot") for n, body in enumerate(
        [one, named(paths="tool.py"), two, named(paths="docs/**")], 1)])[1] == (
        "plan: 4 approved issues are open. At once: 3 by names, 2 by files. Longest chain: 3 (#1 → #2 → #3)")
    # An issue that only uses a name waits for it, also when their files differ.
    assert plan(BODY, filed(1, one, "autopilot"), filed(2, named("- x.toml: *", "- tool.py: main", "x.toml"), "autopilot"))[
        1] == "plan: 2 approved issues are open. At once: 1 by names, 2 by files. Longest chain: 2 (#1 → #2)"


@pytest.mark.parametrize(("one", "two", "most", "files"), [
    (named(paths="a.py"), named("- b.py: x", "- a.py: helper", "b.py"), 1, 2),  # a use of a reserved file
    (named(paths="src/**"), named("- b.py: x", "- src/deep/a b.py: helper", "b.py"), 1, 2),
    (named("", "- b.py: x", "a.py"), named("- b.py: x", paths="b.py"), 1, 2),  # an issue with only Uses
    (named("", "- b.py: x", "a.py"), named(paths="b.py"), 1, 2),
    (named("", "- c.py: x", "a.py"), named("", "- c.py: x", "b.py"), 2, 2),  # both only use it
    (named(paths="src/*.py"), named(paths="src/a.*"), 1, 1), (named(paths="a.py"), named(paths="b.py"), 2, 2),
    (named(paths="../a.py"), named("- b.py: x", paths="b.py"), 1, 1),  # unreadable paths reserve every file
    (named(paths="a.py"), named("- b.py: x", paths="a.py, b.py"), 2, 1),  # the list says that a.py stays the same
])
def test_an_issue_without_a_list_changes_every_file_of_its_allowed_paths(plan, one, two, most, files):
    for first, second in ((one, two), (two, one)):
        last = plan(BODY, filed(1, first, "autopilot"), filed(2, second, "autopilot"))[1]
        assert f"At once: {most} by names, {files} by files. Longest chain: {3 - most} " in last


@pytest.mark.parametrize(("adds", "needs", "chain"), [
    ("- a.py: new helper", "- a.py: new helper", "4 (#1 → #2 → #3 → #4)"),
    ("- a.py: new *", "- a.py: new helper", "4 (#1 → #2 → #3 → #4)"),
    ("- a.py: helper", "- a.py: helper", "4 (#1 → #2 → #3 → #4)"),
    ("- a.py: helper", "- a.py: other", "2 (#1 → #2)")])
def test_the_longest_chain_goes_through_names_and_blockers(plan, adds, needs, chain):
    issues = [named("- 1.py: *"), named(adds, blocked="#1"), named("- 3.py: *", needs), named("- 4.py: *", blocked="#3")]
    last = plan(BODY, *[filed(n, body, "autopilot") for n, body in enumerate(issues, 1)])[1]
    assert last.endswith(f"Longest chain: {chain}")


def test_the_issue_that_adds_a_name_comes_before_the_one_that_uses_it(plan):
    """The numbers decide only for a name that exists. No name turns around a blocker or another new name."""
    def chain(first, second, **other):
        return plan(BODY, filed(1, first, "autopilot"), filed(2, named(*second, **other), "autopilot"))[1].split(": ")[-1]
    assert chain(named("- b.py: *", "- a.py: new x"), ["- a.py: new x"]) == "2 (#2 → #1)"
    assert chain(named("- b.py: *", "- a.py: x"), ["- a.py: x"]) == "2 (#2 → #1)"  # main has no x
    assert chain(named("- b.py: *", "- tool.py: main"), ["- tool.py: main"]) == "2 (#1 → #2)"
    assert chain(named("- b.py: *", "- a.py: new x"), ["- a.py: new x"], blocked="#1") == "2 (#1 → #2)"
    assert chain(named("- b.py: new y", "- a.py: new x"), ["- a.py: new x", "- b.py: new y"]) == "2 (#1 → #2)"


def test_an_issue_that_needs_a_new_name_cannot_start(plan):
    """#1 adds a, #2 uses it and adds b, and #3 uses b. #1 and #3 share no name, but #3 needs the work of #2."""
    rows = [("- 1.py: new a", ""), ("- 2.py: new b", "- 1.py: new a"), ("- 3.py: *", "- 2.py: new b")]
    issues = [named(changes, uses, f"{n}.py") for n, (changes, uses) in enumerate(rows, 1)]
    free = named("- x.toml: *", "- tool.py: main", "x.toml")
    for bodies, counts in [(issues, "1 by names, 3 by files. Longest chain: 3 (#1 → #2 → #3)"),
                           ([body.replace("new ", "") for body in issues], "1 by names, 3 by files. Longest chain: 3 (#1 → #2 → #3)"),
                           (issues[::-1], "1 by names, 3 by files. Longest chain: 3 (#3 → #2 → #1)"),
                           ([*issues, free], "2 by names, 4 by files. Longest chain: 3 (#1 → #2 → #3)")]:
        last = plan(BODY, *[filed(n, body, "autopilot") for n, body in enumerate(bodies, 1)])[1]
        assert last == f"plan: {len(bodies)} approved issues are open. At once: {counts}"


def test_of_two_issues_that_need_each_other_one_can_start(plan):
    issues = [named("- 1.py: new a", "- 2.py: new b", "1.py"), named("- 2.py: new b", "- 1.py: new a", "2.py")]
    assert "At once: 1 by names, 2 by files. Longest chain: 2 " in plan(
        BODY, *[filed(n, body, "autopilot") for n, body in enumerate(issues, 1)])[1]


def test_a_blocked_issue_waits_for_its_blocker(plan):
    """#2 waits for #9, which has a higher number, and #3 for #7, which is open but not approved. #1 is closed."""
    issues = [filed(n, named(f"- {n}.py: *", paths=f"{n}.py", blocked=blocked), *labels) for n, blocked, labels in [
        (2, "#9", ["autopilot"]), (3, "#7 #1", ["autopilot"]), (4, "#1", ["autopilot"]), (7, "none", []),
        (9, "none", ["autopilot"])]]
    assert plan(BODY, *issues)[1] == (
        "plan: 4 approved issues are open. At once: 2 by names, 2 by files. Longest chain: 2 (#9 → #2)")


@pytest.mark.parametrize(("blocked", "reason"), [
    ("#2", "('nodes are in a cycle', [1, 2, 1])"), ("later", "unrecognized Blocked by reference 'later'")])
def test_a_plan_that_cannot_be_read_is_only_a_warning(plan, blocked, reason):
    """The names of the draft are still compared."""
    issues = [filed(1, named("- tool.py: main", blocked=blocked), "autopilot"), filed(2, named(blocked="#1"), "autopilot")]
    assert plan(named("- tool.py: main"), *issues) == (
        ["warning: follow-up of #1: tool.py: main"], f"warning: the plan cannot be read: {reason}")


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
@pytest.mark.parametrize("command", ["graphql", "number,state,labels,body"])
def test_a_failed_command_of_the_plan_shows_its_reason(plan, tmp_path, command, stream):
    """The draft is still checked: the plan only informs."""
    (tmp_path / "broken").write_text(f"{command} {stream}")
    assert plan(named("- tool.py: main")) == ([], "warning: the plan cannot be read: HTTP 502: no answer")


def test_the_plan_also_works_as_a_module_of_the_package(plan, tmp_path):
    plan(named("- tool.py: main"), filed(1, named("- tool.py: main"), "autopilot"))
    done = subprocess.run([sys.executable, "-m", "workers.issue_check", "--repo", "org/project", "draft.md"],
                          env={**os.environ, "PYTHONPATH": str(SCRIPT.parents[1])}, text=True, capture_output=True)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == [
        "OK draft.md", "warning: follow-up of #1: tool.py: main",
        "plan: 1 approved issues are open. At once: 1 by names, 1 by files. Longest chain: 1 (#1)"]
