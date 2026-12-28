"""Exercise the merge CLI with a fake gh and clock."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from test_new_hub import runner_hubs

import merge_pr


REPO = "octo/project"
HEAD = "a" * 40
OTHER = "b" * 40
CHECK = "CI / unit tests"


def run_info(status="completed", conclusion="success", *, sha=HEAD, name=CHECK):
    return {"head_sha": sha, "name": name, "status": status, "conclusion": conclusion}


@dataclass
class Poll:
    runs: list
    state: str = "CLEAN"
    head: str = HEAD


@pytest.fixture
def exercise(monkeypatch, runner_hubs):
    real_run = subprocess.run

    def invoke(*polls, timeout=120, push_before_merge=False, rules=None, rules_flag="--rules",
               expect_head=None, main=None, base="main", origin=None, merge_renames=False, refusal=False, **autopilot):
        """Run the CLI, or with refusal=True call merge_pr directly, with autopilot's extra arguments, and return the
        error it raises."""
        elapsed = 0
        poll = 0
        merges = []
        head = polls[0].head

        def sleep(seconds):
            nonlocal elapsed, poll
            assert seconds > 0
            elapsed += seconds
            poll += 1

        def gh(cmd, **kwargs):
            if cmd[0] != "gh":
                if "ls-remote" in cmd and (main or origin is None):
                    assert cmd[-2:] == ["origin", f"refs/heads/{base}"]
                    assert Path(kwargs["cwd"]) == merge_pr.owned_repo(REPO)[1]
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{main}\trefs/heads/{base}\n")
                if origin is not None and {"fetch", "ls-remote"} & set(cmd):
                    cmd = [str(origin) if arg == "origin" else arg for arg in cmd]
                if merge_renames and "merge-tree" in cmd:
                    # Like Git 2.43, whose merge-tree detects renames whatever the caller configures.
                    at = cmd.index("merge-tree")
                    cmd = [*cmd[:at], "-c", "merge.renames=true", *cmd[at:]]
                return real_run(cmd, **kwargs)
            current = polls[min(poll, len(polls) - 1)]
            if cmd[1:3] == ["pr", "view"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                pull = {"headRefOid": current.head, "mergeStateStatus": current.state, "headRefName": "topic",
                        "baseRefName": base, "isCrossRepository": False}
                # Like gh, answer only the requested fields.
                response = {field: pull[field] for field in cmd[cmd.index("--json") + 1].split(",")}
            elif cmd[1] == "api":
                assert f"repos/{REPO}/commits/{head}/check-runs" in cmd
                response = {"check_runs": current.runs}
                if "--slurp" in cmd:
                    response = [response]
            elif cmd[1:3] == ["pr", "merge"]:
                assert cmd[3] == "9" and cmd[cmd.index("--repo") + 1] == REPO
                assert "--squash" in cmd and "--admin" not in cmd
                assert cmd[cmd.index("--match-head-commit") + 1] == head
                merges.append(poll)
                if push_before_merge:
                    raise subprocess.CalledProcessError(1, cmd, stderr="head commit changed")
                return subprocess.CompletedProcess(cmd, 0)
            else:
                pytest.fail(f"unexpected command: {cmd}")
            assert 0 < kwargs["timeout"] <= timeout - elapsed
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(response))

        monkeypatch.setattr(merge_pr, "monotonic", lambda: elapsed)
        monkeypatch.setattr(merge_pr, "sleep", sleep)
        monkeypatch.setattr(merge_pr.subprocess, "run", gh)
        if refusal:
            with pytest.raises(RuntimeError) as caught:
                merge_pr.merge_pr(REPO, 9, CHECK, timeout, checkout=merge_pr.owned_repo(REPO)[1],
                                  expect_head=expect_head, **autopilot)
            return caught.value, merges, elapsed
        args = ["--repo", REPO, "--pr", "9", "--check", CHECK, "--timeout", str(timeout)]
        if rules is not None:
            args.extend([rules_flag, str(rules)])
        if expect_head is not None:
            args.extend(["--expect-head", expect_head])
        return merge_pr.main(args), merges, elapsed

    return invoke


def test_old_green_cannot_merge_new_head_until_its_named_check_passes(exercise):
    other_green = [run_info(sha=OTHER), run_info(name="lint")]
    result, merges, _ = exercise(
        Poll(other_green),
        Poll([*other_green, run_info("in_progress", None)]),
        Poll([run_info()]),
    )
    assert result == 0 and merges == [2]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped"])
def test_unsuccessful_check_refuses_merge(exercise, capsys, conclusion):
    result, merges, elapsed = exercise(Poll([run_info(conclusion=conclusion)]))
    assert result != 0 and merges == [] and elapsed == 0
    assert conclusion in capsys.readouterr().err


@pytest.mark.parametrize("first", [Poll([]), Poll([run_info()], state="UNKNOWN")])
def test_push_during_either_wait_refuses_merge(exercise, capsys, first):
    result, merges, _ = exercise(first, Poll([run_info()], head=OTHER))
    assert result != 0 and merges == []
    assert "head" in capsys.readouterr().err.lower()


def test_waits_for_clean_merge_state(exercise):
    green = [run_info()]
    result, merges, _ = exercise(Poll(green, "UNKNOWN"), Poll(green, "BLOCKED"), Poll(green))
    assert result == 0 and merges == [2]


@pytest.mark.parametrize("stuck", [Poll([]), Poll([run_info()], state="UNKNOWN")])
def test_timeout_in_either_wait_refuses_merge(exercise, capsys, stuck):
    result, merges, elapsed = exercise(stuck, timeout=12)
    assert result != 0 and merges == [] and elapsed == 12
    assert "timed out" in capsys.readouterr().err.lower()


@pytest.mark.parametrize(("state", "message"), [("BEHIND", "behind"), ("DIRTY", "conflicts")])
def test_branch_behind_or_conflicting_refuses_without_waiting(exercise, capsys, state, message):
    # Strict branch protection keeps such a branch from a clean merge state until someone updates it.
    result, merges, elapsed = exercise(Poll([run_info("in_progress", None)], state))
    assert result == 1 and merges == [] and elapsed == 0
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(("polls", "error"), [
    ([Poll([run_info()], "BEHIND")], merge_pr.Moved),
    ([Poll([run_info()], "DIRTY")], merge_pr.Moved),
    ([Poll([]), Poll([run_info()], head=OTHER)], merge_pr.Moved),
    ([Poll([run_info(conclusion="failure")])], merge_pr.CheckFailed),
], ids=["behind", "conflicting", "pushed", "check-failed"])
def test_refusals_name_their_cause(exercise, polls, error):
    caught, merges, _ = exercise(*polls, refusal=True)
    assert type(caught) is error and merges == []


def test_head_with_unreviewed_changes_names_its_cause(exercise, runner_hubs):
    commits = make_history(runner_hubs[1] / "project")
    head = commits["worker"]
    caught, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"],
                                 main=commits["main"], refusal=True)
    assert type(caught) is merge_pr.Unreviewed and merges == []
    assert str(caught).endswith(": notes.md")


def test_push_at_merge_propagates_github_refusal(exercise):
    result, merges, _ = exercise(Poll([run_info()]), push_before_merge=True)
    assert result != 0 and merges == [0]


RULES = 'schema = 2\n[[rule]]\nid = "guard"\nsource = "2026-12-05 missing check"\nenforced_by = ["guard.py"]\n'


def make_history(repo):
    """Commit a reviewed PR head, main after the review, and heads that moved since."""
    def git(*args, stdin=b""):
        return subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.org", *args],
                              cwd=repo, input=stdin, check=True, capture_output=True).stdout.decode().strip()

    def commit(name, files, *parents):
        # Paths may be bytes, since Git allows names that are not UTF-8.
        blobs = {os.fsencode(path): git("hash-object", "-w", "--stdin", stdin=text.encode()).encode()
                 for path, text in files.items()}
        entries = b"".join(b"100644 blob %s\t%s\0" % (blob, path) for path, blob in blobs.items())
        commits[name] = git("commit-tree", git("mktree", "-z", stdin=entries), "-m", name,
                            *(arg for parent in parents for arg in ("-p", commits[parent])))
        git("update-ref", f"refs/fixture/{name}", commits[name])

    def app(top, middle, bottom):
        # Unchanged lines keep edits to the three places in separate merge hunks.
        return f"{top}\n.\n.\n{middle}\n.\n.\n{bottom}\n"

    commits = {}
    base = {"app.py": app(1, 1, 1), "lib.py": "1\n", "notes.md": "1\n"}
    reviewed = base | {"app.py": app(2, 1, 2)}
    merged = reviewed | {"lib.py": "2\n"}
    commit("base", base)
    commit("reviewed", reviewed, "base")
    commit("main", base | {"lib.py": "2\n"}, "base")
    commit("main-later", base | {"lib.py": "2\n", "notes.md": "2\n"}, "main")
    commit("main-overlap", base | {"app.py": "0\n" + app(1, 1, 1)}, "base")
    commit("main-part", base | {"app.py": app(2, 1, 1)}, "base")
    commit("main-middle", base | {"app.py": app(1, 3, 1)}, "base")
    commit("main-deletes", {"lib.py": "1\n", "notes.md": "1\n"}, "base")
    commit("main-odd", base | {b"caf\xe9.md": "1\n"}, "base")
    commit("main-rules", base | {"rules.toml": RULES}, "base")
    commit("update", merged, "reviewed", "main")
    commit("rebase", merged, "main")
    commit("worker", reviewed | {"notes.md": "2\n"}, "reviewed")
    commit("worker-edits-review", reviewed | {"app.py": app(3, 1, 2)}, "reviewed")
    commit("worker-odd", reviewed | {b"caf\xe9.md": "1\n", "a\rb.md": "1\n"}, "reviewed")
    commit("evil-merge", merged | {"notes.md": "2\n"}, "reviewed", "main")
    commit("drops-main", reviewed, "reviewed", "main")
    commit("drops-review", base | {"lib.py": "2\n"}, "reviewed", "main")
    commit("overlap-update", base | {"app.py": "0\n" + app(2, 1, 2)}, "reviewed", "main-overlap")
    commit("part-update", reviewed, "reviewed", "main-part")
    commit("drops-middle", reviewed, "reviewed", "main-middle")
    commit("keeps-deleted", reviewed, "reviewed", "main-deletes")
    commit("odd-update", reviewed | {b"caf\xe9.md": "1\n"}, "reviewed", "main-odd")
    commit("rules-update", reviewed | {"rules.toml": RULES}, "reviewed", "main-rules")
    # A second review renames lib.py, which main edits.
    commit("renamed", {"app.py": app(1, 1, 1), "lib2.py": "1\n", "notes.md": "1\n"}, "base")
    commit("renamed-drops-main", {"app.py": app(1, 1, 1), "lib2.py": "1\n", "notes.md": "1\n"}, "renamed", "main")
    # The edit reviewed as "rebase", on main, rebased back onto main's older base.
    commit("rebased-back", reviewed, "base")
    # Main reverts its lib.py edit, so its tree is base's again. A review on the revert.
    commit("main-reverts", base, "main")
    commit("on-revert", reviewed, "main-reverts")
    # The review merged with a commit on top of main, but without main's lib.py edit.
    commit("side", base | {"lib.py": "2\n"}, "main")
    commit("side-drops-main", reviewed, "reviewed", "side")
    return commits


def test_expect_head_same_head_merges(exercise):
    # No git: no commit "a" * 40 exists, and the fake has no tip of main.
    result, merges, _ = exercise(Poll([run_info()]), expect_head=HEAD)
    assert result == 0 and merges == [0]


@pytest.mark.parametrize(("moved", "main", "extra"), [
    pytest.param("update", "main", [], id="merge-of-main"),
    pytest.param("update", "main-later", [], id="main-moved-on-after-update"),
    pytest.param("rebase", "main", [], id="rebase-onto-main"),
    pytest.param("worker", "main", ["notes.md"], id="extra-worker-commit"),
    pytest.param("worker-edits-review", "main", ["app.py"], id="worker-edits-reviewed-file"),
    pytest.param("evil-merge", "main", ["notes.md"], id="merge-adds-a-change"),
    pytest.param("drops-main", "main", ["lib.py"], id="merge-drops-main-change"),
    pytest.param("drops-review", "main", ["app.py"], id="merge-drops-reviewed-change"),
    pytest.param("overlap-update", "main-overlap", ["app.py"], id="main-changed-a-reviewed-file"),
    pytest.param("part-update", "main-part", [], id="main-landed-part-of-a-reviewed-file"),
    pytest.param("drops-middle", "main-middle", ["app.py"], id="merge-drops-main-change-to-a-reviewed-file"),
    pytest.param("keeps-deleted", "main-deletes", ["app.py"], id="merge-keeps-a-reviewed-file-main-deleted"),
    pytest.param("odd-update", "main-odd", [], id="main-added-a-name-that-is-not-utf8"),
    pytest.param("worker-odd", "main", ["'a\\rb.md'", "caf\\xe9.md"], id="worker-added-unusual-names"),
])
def test_expect_head_merges_only_a_head_moved_by_main(exercise, runner_hubs, capsys, moved, main, extra):
    commits = make_history(runner_hubs[1] / "project")
    reviewed, head = commits["reviewed"], commits[moved]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=reviewed,
                                 main=commits[main])
    error = capsys.readouterr().err
    if extra:
        assert result == 1 and merges == []
        assert reviewed in error and head in error
        assert error.rstrip().endswith(": " + ", ".join(extra))
    else:
        assert result == 0 and merges == [0], error


@pytest.mark.parametrize("merge_renames", [False, True], ids=["git-default", "merge-tree-detects-renames"])
def test_expect_head_refuses_a_head_that_drops_main_edit_to_a_renamed_file(exercise, runner_hubs, capsys,
                                                                          merge_renames):
    # Rename detection would carry main's lib.py edit into lib2.py and hide that the head dropped it.
    commits = make_history(runner_hubs[1] / "project")
    head = commits["renamed-drops-main"]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["renamed"],
                                 main=commits["main"], merge_renames=merge_renames)
    assert result == 1 and merges == []
    assert capsys.readouterr().err.rstrip().endswith(": lib.py")


@pytest.mark.parametrize("main", ["main", "main-later"])
def test_expect_head_refuses_a_head_rebased_onto_older_main(exercise, runner_hubs, capsys, main):
    # The head keeps the reviewed edit, but its base predates main's lib.py edit that the review had.
    commits = make_history(runner_hubs[1] / "project")
    reviewed, head = commits["rebase"], commits["rebased-back"]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=reviewed,
                                 main=commits[main])
    error = capsys.readouterr().err
    assert result == 1 and merges == []
    assert reviewed in error and head in error and error.rstrip().endswith(": lib.py")


def test_expect_head_refuses_a_head_rebased_back_onto_an_older_base_with_the_same_tree(exercise, runner_hubs):
    # No file differs: main's revert restored the older base's tree. The head's base still precedes the review's.
    commits = make_history(runner_hubs[1] / "project")
    reviewed, head = commits["on-revert"], commits["rebased-back"]
    caught, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=reviewed,
                                 main=commits["main-reverts"], refusal=True)
    assert type(caught) is merge_pr.Unreviewed and merges == []
    for sha in (reviewed, head, commits["main-reverts"], commits["base"]):
        assert sha in str(caught)


def test_expect_head_reads_the_tip_of_the_prs_base_branch(exercise, runner_hubs, capsys):
    commits = make_history(runner_hubs[1] / "project")
    head = commits["update"]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"],
                                 main=commits["main"], base="release/#42")
    assert result == 0 and merges == [0], capsys.readouterr().err


def test_expect_head_never_compares_in_a_shallow_checkout(exercise, runner_hubs, tmp_path, capsys):
    """Review of PR #181: a shallow checkout can hide that a head contains main. Then the head's base looks older than
    main's lib.py edit, and the head's revert of that edit looks like a file that the head left alone. So the CLI
    refuses to compare there, and autopilot gives a full clone."""
    project = runner_hubs[1] / "project"
    commits = make_history(project)
    clone = tmp_path / "clone"
    shutil.copytree(project, clone)
    (project / ".git" / "shallow").write_text(commits["side"] + "\n")
    reviewed, head, main = commits["reviewed"], commits["side-drops-main"], commits["main"]
    assert merge_pr.unreviewed_files(project, reviewed, head, main, lambda: 30) == []
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=reviewed, main=main)
    assert result == 1 and merges == []
    assert f"{project} is shallow" in capsys.readouterr().err
    caught, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=reviewed, main=main,
                                 refusal=True, history=clone)
    assert type(caught) is merge_pr.Unreviewed and merges == []
    assert str(caught).endswith(": lib.py")


@pytest.mark.parametrize("moved", [False, True], ids=["reviewed-head", "moved-head"])
def test_expect_base_refuses_a_pr_into_another_branch(exercise, moved):
    # No git: the refusal comes before any comparison with the other branch's tip.
    caught, merges, elapsed = exercise(Poll([run_info()]), expect_head=OTHER if moved else HEAD, base="release",
                                       refusal=True, expect_base="main")
    assert type(caught) is merge_pr.Moved and merges == [] and elapsed == 0
    assert "from main to release" in str(caught)


def test_rules_if_present_checks_a_table_the_update_brought(exercise, runner_hubs, capsys):
    project = runner_hubs[1] / "project"
    commits = make_history(project)
    head = commits["rules-update"]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"],
                                 main=commits["main-rules"], rules=project / "rules.toml",
                                 rules_flag="--rules-if-present")
    assert result == 1 and merges == []
    assert "guard.py" in capsys.readouterr().err


def test_merge_reference_leaves_head_selection_to_the_tool():
    # A head the shell reads can move before the tool reads its own.
    reference = Path(__file__).resolve().parents[1] / "skills/coordinator/references/merge.md"
    command = reference.read_text().split("```sh")[-1].split("```")[0]
    assert "merge_pr.py" in command and "gh " not in command
    assert '--expect-head "$head"' in command and '--rules-if-present "$checkout/rules.toml"' in command


@pytest.fixture
def origin(tmp_path):
    """An origin with the history of make_history, and its commits. Its base branch is at main."""
    path = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    commits = make_history(path)
    # ls-remote lists the second branch too, and before the first one.
    for branch, name in (("topic-base", "main"), ("refs/heads/topic-base", "base")):
        subprocess.run(["git", "update-ref", f"refs/heads/{branch}", commits[name]], cwd=path, check=True)
    return path, commits


@pytest.mark.parametrize(("moved", "extra"), [("update", ""), ("drops-main", "lib.py")])
def test_expect_head_reads_the_tip_and_missing_commits_from_origin(origin, exercise, capsys, moved, extra):
    path, commits = origin
    head = commits[moved]
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"],
                                 base="topic-base", origin=path)
    error = capsys.readouterr().err
    assert (result, merges) == ((1, []) if extra else (0, [0])), error
    assert error.rstrip().endswith(extra)


def test_reviewed_commit_that_origin_lost_leaves_the_head_unreviewed(origin, exercise):
    # A force push can remove the reviewed commit. Then nothing shows that the review covers the head.
    path, commits = origin
    head = commits["update"]
    caught, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=OTHER, base="topic-base",
                                 origin=path, refusal=True)
    assert type(caught) is merge_pr.Unreviewed and merges == []
    assert OTHER in str(caught) and head in str(caught)


def test_failed_fetch_for_the_comparison_is_not_a_verdict_on_the_head(origin, exercise, tmp_path):
    """Review of PR #181: Git could not reach origin for the commits to compare. A later try can, so the error must not
    be Unreviewed, which drops an approval."""
    _, commits = origin
    head = commits["update"]
    caught, merges, _ = exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"],
                                 main=commits["main"], origin=tmp_path / "unreachable", refusal=True)
    assert type(caught) is RuntimeError and merges == []
    assert "cannot compare" in str(caught) and "unreachable" in str(caught)


def test_comparison_that_outlasts_the_wait_is_a_timeout(origin, exercise, monkeypatch):
    # unreviewed_files reports the end of its time limit as a RuntimeError. It says nothing about the head.
    path, commits = origin
    head = commits["update"]
    def slow(*args):
        raise RuntimeError("cannot compare: time limit reached") from TimeoutError("time limit reached")
    monkeypatch.setattr(merge_pr, "unreviewed_files", slow)
    with pytest.raises(TimeoutError, match="cannot compare"):
        exercise(Poll([run_info(sha=head)], head=head), expect_head=commits["reviewed"], base="topic-base",
                 origin=path, refusal=True)


@pytest.mark.parametrize("sha", ["abc1234", "main", "A" * 40])
def test_expect_head_must_be_a_full_sha(runner_hubs, capsys, sha):
    with pytest.raises(SystemExit):
        merge_pr.main(["--repo", REPO, "--pr", "9", "--check", CHECK, "--expect-head", sha])
    assert "--expect-head" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--rules", "--rules-if-present"])
@pytest.mark.parametrize(("case", "error"), [
    ("missing-enforcer", "guard.py"),
    ("overdue", "review_by 2000-01-01 has passed"),
    ("deleted-table", "rules.toml"),
    ("clean", ""),
    ("remote-only-head", ""),
])
def test_rules_gate_uses_only_the_pr_head(tmp_path, exercise, runner_hubs, capsys, flag, case, error):
    if flag == "--rules-if-present" and case == "deleted-table":
        error = ""  # a head without the table has nothing to check
    product = runner_hubs[1] / "project" / "rules-checkout"
    product.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=product, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    table = product / "rules.toml"
    guard = product / "guard.py"
    header = 'schema = 2\n[[rule]]\nid = "guard"\nsource = "2026-12-05 missing check"\n'
    enforced = header + 'enforced_by = ["guard.py"]\n'
    if case == "overdue":
        table.write_text(header + 'rule = "Review the guard."\njudgment = true\nreview_by = 2000-01-01\n')
    elif case != "deleted-table":
        table.write_text(enforced)
    if case != "missing-enforcer":
        guard.touch()
    git("add", ".")
    tree = git("write-tree")
    head = git("-c", "user.name=Fixture", "-c", "user.email=test@example.org",
               "commit-tree", tree, "-m", "Synthetic PR head")
    if case == "remote-only-head":
        git("update-ref", "refs/pull/9/head", head)
        origin = product.rename(tmp_path / "origin")
        product.mkdir()
        git("init", "--quiet")
        git("remote", "add", "origin", str(origin))

    # The index and working copy give the opposite answer to the PR tree.
    table.write_text(enforced if error else "invalid TOML")
    if not error:
        guard.unlink(missing_ok=True)
    else:
        guard.touch()
    git("add", ".")
    dirty_tree = git("write-tree")
    result, merges, _ = exercise(Poll([run_info(sha=head)], head=head), rules=table, rules_flag=flag)
    if error:
        assert result != 0 and not merges
        assert error in capsys.readouterr().err
    else:
        assert result == 0 and merges == [0]
    assert git("write-tree") == dirty_tree
    assert not git("diff", "--name-only")
    assert not git("ls-files", "--others", "--exclude-standard")


@pytest.mark.parametrize("gate", [merge_pr.check_rules, merge_pr.has_rules])
@pytest.mark.parametrize("expiry", ["deadline", "command"])
def test_rules_gate_reports_a_timeout_rather_than_a_refusal(tmp_path, monkeypatch, gate, expiry):
    """A slow checkout or checker can outlast the merge wait. That says nothing about the rules."""
    def remaining():
        if expiry == "deadline":
            raise TimeoutError("time limit reached")
        return 1

    def slow(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(merge_pr.subprocess, "run", slow)
    with pytest.raises((TimeoutError, subprocess.TimeoutExpired)):
        gate(tmp_path / "rules.toml", HEAD, remaining)


@pytest.mark.parametrize("gate", [merge_pr.check_rules, merge_pr.has_rules])
def test_rules_refusal_names_the_head_it_checked(tmp_path, gate):
    # Outside a Git checkout the head can be neither read nor fetched.
    with pytest.raises(merge_pr.RulesRefused) as caught:
        gate(tmp_path / "rules.toml", HEAD, lambda: 30)
    assert caught.value.head == HEAD and HEAD in str(caught.value)


def test_merge_refuses_foreign_slug_before_gh(runner_hubs, monkeypatch, capsys):
    owner, _ = runner_hubs
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: pytest.fail("foreign PR read"))
    assert merge_pr.main(["--repo", "team/agent-kit", "--pr", "9", "--check", CHECK]) == 1
    assert str(owner) in capsys.readouterr().err
