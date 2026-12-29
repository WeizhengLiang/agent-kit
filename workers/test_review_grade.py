"""Grade stored reviews, record escapes and count them, from the files in a run's log folder only."""
import ast
import json
import os
import signal
import socket
import subprocess
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import review_grade

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
HEAD = "a" * 40
OTHER = "0123456789abcdef" * 2 + "01234567"


def review(pr=20, head=HEAD, findings=(), notes=(), **fields):
    return {"repository": "octo/project", "pr": pr, "issue": 1, "head": head, "reviewer": "codex",
            "verdict": "changes" if findings else "approve", "findings": list(findings), "notes": list(notes),
            "lens_mode": None, "lens_checks": [], **fields}


@pytest.fixture
def logs(tmp_path, monkeypatch):
    """A run's log folder. The tool may not start a command or open a connection."""
    def refuse(*args, **kw):
        pytest.fail("review_grade reached beyond its folder")
    for module, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket"),
                         (socket, "create_connection"), (urllib.request, "urlopen")):
        monkeypatch.setattr(module, name, refuse)
    folder = tmp_path / "project-wt" / "logs"
    folder.mkdir(parents=True)
    at(monkeypatch, 0)
    return folder


def at(monkeypatch, days_ago):
    monkeypatch.setattr(review_grade, "now", lambda: NOW - timedelta(days=days_ago))


def cli(logs, *args):
    return review_grade.main(["--logs", str(logs), *args])


def tsv(path):
    return [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]


def summary(logs, capsys, *args):
    capsys.readouterr()
    assert cli(logs, "summary", *args) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    return out.strip()


def keep(logs, stored):
    """Reserve the file for a review of the head, as the review row does, and store the verdict in it."""
    return review_grade.store(review_grade.reserve(logs, stored["pr"], stored["head"]), stored)


@pytest.fixture
def outside(tmp_path):
    """A folder beside the logs folder, with an unrelated file that no symlink may redirect a write to."""
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "unrelated.txt").write_text("unrelated\n", encoding="utf-8")
    return folder


def untouched(outside):
    return {p.name: p.read_text(encoding="utf-8") for p in outside.iterdir()} == {"unrelated.txt": "unrelated\n"}


@pytest.fixture
def deadline():
    """Fail a test whose call blocks, as an open of a FIFO does while it waits for the other end."""
    def expire(signum, frame):
        pytest.fail("blocked on an entry that is not a regular file")
    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, 60)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, previous)


def contents(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_store_writes_the_review_where_its_name_says(logs):
    reserved = review_grade.reserve(logs, 20, HEAD)
    assert reserved == logs / "reviews" / f"pr20-{HEAD[:12]}.json" and reserved.read_bytes() == b""
    path = review_grade.store(reserved, review(findings=["Done check 1 is unmet."]))
    assert path == reserved
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {**review(findings=["Done check 1 is unmet."]), "reviewed_at": "2026-12-18T12:00:00+00:00"}
    assert [p.name for p in (logs / "reviews").iterdir()] == [path.name]  # no partial copy is left behind


def test_each_review_of_a_head_keeps_its_own_verdict_and_grades(logs, monkeypatch, capsys):
    """Review of PR #131: a failed fix or a restarted run reviews the same head again. The later review neither replaces
    the earlier verdict nor takes the grades of its findings."""
    at(monkeypatch, 1)
    first = keep(logs, review(findings=["Done check 1 is unmet."]))
    at(monkeypatch, 0)
    second = keep(logs, review(findings=["Done check 2 is unmet."], notes=["L1: Consider a verb."]))
    invalid = review_grade.reserve(logs, 20, HEAD)  # a review without a valid verdict leaves its file empty
    third = keep(logs, review(findings=["Done check 3 is unmet."]))
    assert [path.name for path in (first, second, invalid, third)] == [
        f"pr20-{HEAD[:12]}.json", f"pr20-{HEAD[:12]}-2.json", f"pr20-{HEAD[:12]}-3.json", f"pr20-{HEAD[:12]}-4.json"]
    assert json.loads(first.read_text(encoding="utf-8"))["findings"] == ["Done check 1 is unmet."]
    assert invalid.read_bytes() == b"" and review_grade.stored(logs) == sorted([first, second, third])
    assert cli(logs, "grade", f"{first.name}#f1", "useful") == 0
    capsys.readouterr()
    assert cli(logs, "list") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{second.name}#f1\tDone check 2 is unmet.", f"{second.name}#n1\tL1: Consider a verb.",
        f"{third.name}#f1\tDone check 3 is unmet."]
    assert summary(logs, capsys) == (
        "Last 7 days: reviews 3, findings 3, notes 1, grades useful 1 / noise 0 / wrong 0, escapes 0")
    assert cli(logs, "grade", f"{invalid.name}#f1", "useful") == 1
    assert f"no finding or note {invalid.name}#f1" in capsys.readouterr().err


def test_store_never_replaces_a_stored_verdict(logs):
    path = keep(logs, review(findings=["Done check 1 is unmet."]))
    with pytest.raises(ValueError, match="holds a verdict"):
        review_grade.store(path, review(findings=["Done check 2 is unmet."]))
    assert json.loads(path.read_text(encoding="utf-8"))["findings"] == ["Done check 1 is unmet."]
    assert [p.name for p in (logs / "reviews").iterdir()] == [path.name]


def test_a_reviews_symlink_is_refused(logs, outside, capsys):
    """Review of PR #131: mkdir(exist_ok=True) accepted a reviews/ symlink to another folder."""
    name = f"pr20-{HEAD[:12]}.json"
    elsewhere = json.dumps({**review(findings=["Done check 1 is unmet."]), "reviewed_at": NOW.isoformat()})
    (outside / name).write_text(elsewhere, encoding="utf-8")
    (logs / "reviews").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        review_grade.reserve(logs, 20, HEAD)
    for command in (("list",), ("summary",), ("grade", f"{name}#f1", "useful")):
        assert cli(logs, *command) == 1
        assert "symlink" in capsys.readouterr().err
    assert sorted(p.name for p in outside.iterdir()) == [name, "unrelated.txt"]
    assert (outside / name).read_text(encoding="utf-8") == elsewhere
    assert not (logs / "review-grades.tsv").exists()


def test_a_planted_symlink_never_receives_a_review(logs, outside, capsys):
    """Review of PR #131: write_text() followed a .part symlink and truncated its target. A symlink at a review's
    name is taken, so the review gets the next name, and the readers skip the symlink."""
    folder = logs / "reviews"
    folder.mkdir()
    (folder / f"pr20-{HEAD[:12]}.json").symlink_to(outside / "unrelated.txt")
    (folder / f"pr20-{HEAD[:12]}-2.json.part").symlink_to(outside / "unrelated.txt")
    (folder / f"pr20-{HEAD[:12]}-3.json").symlink_to(outside / "missing.json")
    path = keep(logs, review(findings=["Done check 1 is unmet."]))
    assert path.name == f"pr20-{HEAD[:12]}-2.json" and not path.is_symlink()
    assert untouched(outside) and review_grade.stored(logs) == [path]
    assert cli(logs, "list") == 0
    assert capsys.readouterr().out.splitlines() == [f"{path.name}#f1\tDone check 1 is unmet."]
    assert cli(logs, "grade", f"pr20-{HEAD[:12]}.json#f1", "useful") == 1


def test_store_refuses_a_symlink_where_it_reserved_a_file(logs, outside):
    path = review_grade.reserve(logs, 20, HEAD)
    path.unlink()
    path.symlink_to(outside / "unrelated.txt")
    with pytest.raises(ValueError, match="holds a verdict"):
        review_grade.store(path, review(findings=["Done check 1 is unmet."]))
    assert path.is_symlink() and untouched(outside)


@pytest.mark.parametrize(("name", "command"), [
    ("review-grades.tsv", ("grade", f"pr20-{HEAD[:12]}.json#f1", "useful")),
    ("review-grades.tsv", ("summary",)),
    ("review-escapes.tsv", ("escape", "--pr", "20", "--text", "Missed a typo.")),
    ("review-escapes.tsv", ("summary",)),
], ids=["grade", "summary-of-grades", "escape", "summary-of-escapes"])
def test_a_symlinked_tsv_is_refused(logs, outside, capsys, name, command):
    """Review of PR #131: append() followed a symlink out of the logs folder."""
    keep(logs, review(findings=["Done check 1 is unmet."]))
    (logs / name).symlink_to(outside / "unrelated.txt")
    assert cli(logs, *command) == 1
    assert "symlink" in capsys.readouterr().err and untouched(outside)


@pytest.mark.parametrize(("name", "command"), [
    ("review-grades.tsv", ("grade", f"pr20-{HEAD[:12]}.json#f1", "useful")),
    ("review-escapes.tsv", ("escape", "--pr", "20", "--text", "Missed a typo.")),
], ids=["grade", "escape"])
def test_a_hard_linked_tsv_is_refused(logs, outside, capsys, name, command):
    """Review of PR #131: O_NOFOLLOW stops a symlink but not a hard link, so append() also wrote to a file outside the
    logs folder that shares the TSV's contents."""
    keep(logs, review(findings=["Done check 1 is unmet."]))
    os.link(outside / "unrelated.txt", logs / name)
    assert cli(logs, *command) == 1
    assert "hard link" in capsys.readouterr().err and untouched(outside)
    assert os.stat(logs / name).st_nlink == 2


@pytest.mark.parametrize("link", ["logs", "ancestor"])
def test_a_symlinked_logs_folder_is_refused(logs, monkeypatch, capsys, link):
    """Review of PR #131: O_NOFOLLOW refused only a symlink at the last part of a path. A <repo>-wt/logs symlink, or a
    <repo>-wt symlink, to another repository's logs took its grades and escapes, and the daily report counted that
    repository's reviews as its own."""
    other = logs.parent.parent / "agent-kit-wt" / "logs"
    other.mkdir(parents=True)
    name = f"pr20-{HEAD[:12]}.json"
    keep(other, review(findings=["Done check 1 is unmet."]))
    assert cli(other, "escape", "--pr", "20", "--text", "Missed a typo.") == 0
    unfilled = review_grade.reserve(other, 21, OTHER)
    before = contents(other)
    if link == "logs":
        logs.rmdir()
        logs.symlink_to(other, target_is_directory=True)
    else:
        logs.rmdir()
        logs.parent.rmdir()
        logs.parent.symlink_to(other.parent, target_is_directory=True)
    capsys.readouterr()
    for command in (("list",), ("summary",), ("grade", f"{name}#f1", "useful"),
                    ("escape", "--pr", "20", "--text", "Missed a typo.")):
        assert cli(logs, *command) == 1
        assert "refusing to follow the symlink" in capsys.readouterr().err
    for call in (lambda: review_grade.stored(logs), lambda: review_grade.summary(logs),
                 lambda: review_grade.reserve(logs, 20, HEAD),
                 lambda: review_grade.store(logs / "reviews" / unfilled.name, review(pr=21, head=OTHER))):
        with pytest.raises(ValueError, match="refusing to follow the symlink"):
            call()
    assert contents(other) == before


@pytest.mark.parametrize(("name", "command"), [
    ("review-grades.tsv", ("grade", f"pr20-{HEAD[:12]}.json#f1", "useful")),
    ("review-grades.tsv", ("summary",)),
    ("review-escapes.tsv", ("escape", "--pr", "20", "--text", "Missed a typo.")),
    ("review-escapes.tsv", ("summary",)),
], ids=["grade", "summary-of-grades", "escape", "summary-of-escapes"])
@pytest.mark.parametrize("reader", [False, True], ids=["alone", "with-reader"])
def test_a_tsv_that_is_not_a_regular_file_is_refused_at_once(logs, capsys, deadline, name, command, reader):
    """Review of PR #131: read() of a FIFO waited for a writer, so the daily report never came, and append() waited
    for a reader. With a reader there, append() would have written into it."""
    keep(logs, review(findings=["Done check 1 is unmet."]))
    os.mkfifo(logs / name)
    end = os.open(logs / name, os.O_RDONLY | os.O_NONBLOCK) if reader else None
    try:
        assert cli(logs, *command) == 1
        assert name in capsys.readouterr().err
        if end is not None:
            try:
                assert os.read(end, 4096) == b""
            except BlockingIOError:
                pass  # nothing was written
    finally:
        if end is not None:
            os.close(end)


def test_a_review_that_is_not_a_regular_file_is_no_review(logs, capsys, deadline):
    """Review of PR #131: a FIFO at a review's name could block a read. The readers skip it, and the review gets the
    next name."""
    folder = logs / "reviews"
    folder.mkdir()
    os.mkfifo(folder / f"pr20-{HEAD[:12]}.json")
    path = keep(logs, review(findings=["Done check 1 is unmet."]))
    assert path.name == f"pr20-{HEAD[:12]}-2.json" and review_grade.stored(logs) == [path]
    assert cli(logs, "list") == 0
    assert capsys.readouterr().out.splitlines() == [f"{path.name}#f1\tDone check 1 is unmet."]
    assert summary(logs, capsys).startswith("Last 7 days: reviews 1, findings 1,")
    assert cli(logs, "grade", f"pr20-{HEAD[:12]}.json#f1", "useful") == 1
    with pytest.raises(ValueError, match="holds a verdict"):
        review_grade.store(folder / f"pr20-{HEAD[:12]}.json", review())


def test_list_names_each_finding_and_note_without_a_grade(logs, monkeypatch, capsys):
    at(monkeypatch, 2)
    keep(logs, review(findings=["L1: The role\tis missing.", "Done check 2\nis unmet."],
                                    notes=["L2: Consider a verb."]))
    at(monkeypatch, 1)
    keep(logs, review(pr=21, head=OTHER, findings=[{"message": "an object finding"}]))
    keep(logs, review(pr=22, head=OTHER))  # an approval without findings or notes lists nothing
    assert cli(logs, "list") == 0
    first, second = f"pr20-{HEAD[:12]}.json", f"pr21-{OTHER[:12]}.json"
    assert capsys.readouterr().out.splitlines() == [
        f"{first}#f1\tL1: The role is missing.",
        f"{first}#f2\tDone check 2 is unmet.",
        f"{first}#n1\tL2: Consider a verb.",
        f'{second}#f1\t{{"message": "an object finding"}}',
    ]
    assert cli(logs, "grade", f"{first}#f2", "useful") == 0
    assert cli(logs, "grade", f"{first}#n1", "noise") == 0
    capsys.readouterr()
    assert cli(logs, "list") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{first}#f1\tL1: The role is missing.",
        f'{second}#f1\t{{"message": "an object finding"}}',
    ]


def test_grade_appends_a_row_and_a_second_grade_replaces_the_first(logs, monkeypatch, capsys):
    keep(logs, review(findings=["L1: The role is missing."], notes=["L2: Consider a verb."]))
    item = f"pr20-{HEAD[:12]}.json#f1"
    at(monkeypatch, 0.5)
    assert cli(logs, "grade", item, "noise", "--why", "Says\tthe role\nis missing;\r\nit is not.") == 0
    assert summary(logs, capsys).endswith("grades useful 0 / noise 1 / wrong 0, escapes 0")
    at(monkeypatch, 0)
    assert cli(logs, "grade", item, "useful") == 0
    assert tsv(logs / "review-grades.tsv") == [
        ["2026-12-18T00:00:00+00:00", item, "noise", "Says the role is missing;  it is not."],
        ["2026-12-18T12:00:00+00:00", item, "useful", ""],
    ]
    assert summary(logs, capsys) == ("Last 7 days: reviews 1, findings 1, notes 1, "
                                     "grades useful 1 / noise 0 / wrong 0, escapes 0")


@pytest.mark.parametrize("item", [
    f"pr20-{HEAD[:12]}.json#f2", f"pr20-{HEAD[:12]}.json#n2", f"pr20-{HEAD[:12]}.json#f0",
    f"pr20-{HEAD[:12]}.json#x1", f"pr20-{HEAD[:12]}.json", f"pr21-{HEAD[:12]}.json#f1",
    f"../reviews/pr20-{HEAD[:12]}.json#f1", f"pr20-{HEAD[:12]}#f1",
], ids=["finding-past-the-end", "note-past-the-end", "zero", "unknown-kind", "no-item", "no-review", "path",
        "no-suffix"])
def test_grade_refuses_an_id_without_a_finding_or_note(logs, capsys, item):
    keep(logs, review(findings=["L1: The role is missing."], notes=["L2: Consider a verb."]))
    assert cli(logs, "grade", item, "useful") == 1
    assert f"no finding or note {item}" in capsys.readouterr().err
    assert not (logs / "review-grades.tsv").exists()


def test_grade_takes_only_useful_noise_or_wrong(logs):
    keep(logs, review(findings=["L1: The role is missing."]))
    with pytest.raises(SystemExit) as exit:
        cli(logs, "grade", f"pr20-{HEAD[:12]}.json#f1", "great")
    assert exit.value.code == 2 and not (logs / "review-grades.tsv").exists()


def test_escape_appends_a_row_for_a_problem_that_a_review_missed(logs, capsys):
    assert cli(logs, "escape", "--pr", "20", "--text", "The resume\tlost its\nsecond page.") == 0
    assert cli(logs, "escape", "--pr", "21", "--text", "No years of experience.", "--check", "L1") == 0
    assert tsv(logs / "review-escapes.tsv") == [
        ["2026-12-18T12:00:00+00:00", "20", "", "The resume lost its second page."],
        ["2026-12-18T12:00:00+00:00", "21", "L1", "No years of experience."],
    ]
    assert summary(logs, capsys).endswith("escapes 2")


@pytest.mark.parametrize("args", [
    ("--pr", "0", "--text", "x"), ("--pr", "#20", "--text", "x"), ("--pr", "20", "--text", "x", "--check", "R1"),
    ("--pr", "20", "--text", "x", "--check", "L0"), ("--pr", "20", "--text", "x", "--check", "L1:"),
    ("--text", "x"), ("--pr", "20"),
], ids=["pr-zero", "pr-hash", "source-id", "check-zero", "check-colon", "no-pr", "no-text"])
def test_escape_refuses_a_bad_pr_or_check(logs, args):
    with pytest.raises(SystemExit) as exit:
        cli(logs, "escape", *args)
    assert exit.value.code == 2 and not (logs / "review-escapes.tsv").exists()


def test_escape_needs_text(logs, capsys):
    assert cli(logs, "escape", "--pr", "20", "--text", " \t\n") == 1
    assert "--text is empty" in capsys.readouterr().err and not (logs / "review-escapes.tsv").exists()


def test_summary_counts_what_the_last_days_recorded(logs, monkeypatch, capsys):
    old, new = f"pr20-{HEAD[:12]}.json", f"pr21-{OTHER[:12]}.json"
    at(monkeypatch, 10)
    keep(logs, review(findings=["a", "b", "c"], notes=["L1: n"]))
    assert cli(logs, "grade", f"{old}#f1", "wrong") == 0
    assert cli(logs, "grade", f"{old}#f2", "noise") == 0
    assert cli(logs, "escape", "--pr", "19", "--text", "missed long ago") == 0
    at(monkeypatch, 3)
    keep(logs, review(pr=21, head=OTHER, findings=["d"], notes=["L2: m", "L1: k"]))
    assert cli(logs, "grade", f"{old}#f2", "useful") == 0  # replaces the noise grade
    assert cli(logs, "grade", f"{new}#n1", "noise") == 0
    assert cli(logs, "escape", "--pr", "21", "--text", "missed", "--check", "L2") == 0
    at(monkeypatch, 0)
    assert summary(logs, capsys) == summary(logs, capsys, "--days", "7") == (
        "Last 7 days: reviews 1, findings 1, notes 2, grades useful 1 / noise 1 / wrong 0, escapes 1")
    assert summary(logs, capsys, "--days", "30") == (
        "Last 30 days: reviews 2, findings 4, notes 3, grades useful 1 / noise 1 / wrong 1, escapes 2")
    assert summary(logs, capsys, "--days", "1") == (
        "Last 1 days: reviews 0, findings 0, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0")
    assert review_grade.summary(logs) == summary(logs, capsys)


def test_summary_of_an_empty_folder(logs, capsys):
    assert summary(logs, capsys) == (
        "Last 7 days: reviews 0, findings 0, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0")
    assert not review_grade.stored(logs) and review_grade.latest_eval(logs) is None


def evaluation(caught=1, flaws=2, false_alarms=0, controls=1, errors=0, **fields):
    """The counts of a review_eval.py report, which also holds each check's and each case's record."""
    return {"repository": "octo/project", "reviewer": "codex", "caught": caught, "flaws": flaws,
            "false_alarms": false_alarms, "controls": controls, "errors": errors, "checks": [], "cases": [], **fields}


def test_summary_adds_the_latest_eval_whatever_its_age(logs, monkeypatch, capsys):
    """The eval runs after a lens, reviewer or kit review change, so its counts stay until the next one."""
    at(monkeypatch, 30)
    first = review_grade.store_eval(logs, evaluation(caught=0))
    at(monkeypatch, 10)
    second = review_grade.store_eval(logs, evaluation(caught=1, errors=1))
    later = review_grade.store_eval(logs, evaluation(caught=2, false_alarms=1))  # the same day, and second
    at(monkeypatch, 0)
    assert [path.name for path in (first, second, later)] == [
        "review-eval-2026-11-18.json", "review-eval-2026-12-08.json", "review-eval-2026-12-08-2.json"]
    stored = json.loads(later.read_text(encoding="utf-8"))
    assert stored == {**evaluation(caught=2, false_alarms=1), "ran_at": "2026-12-08T12:00:00+00:00"}
    keep(logs, review(findings=["Done check 1 is unmet."]))
    assert summary(logs, capsys) == (
        "Last 7 days: reviews 1, findings 1, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0; "
        "latest eval 2026-12-08: caught 2/2, false alarms 1/1")
    later.unlink()
    assert summary(logs, capsys).endswith("; latest eval 2026-12-08: caught 1/2, false alarms 0/1, errors 1")
    assert review_grade.latest_eval(logs)["caught"] == 1


def test_an_eval_that_stored_no_report_or_is_no_regular_file_is_no_eval(logs, outside, capsys, deadline):
    """An empty file is an eval that ended before it stored its report. A symlink could lead to another repository's
    eval, and a FIFO would block the read."""
    review_grade.store_eval(logs, evaluation(caught=1))
    (outside / "review-eval.json").write_text(json.dumps({**evaluation(caught=9), "ran_at": NOW.isoformat()}))
    (logs / "review-eval-2026-12-19.json").symlink_to(outside / "review-eval.json")
    os.mkfifo(logs / "review-eval-2026-12-20.json")
    (logs / "review-eval-2026-12-21.json").write_bytes(b"")
    assert summary(logs, capsys).endswith("; latest eval 2026-12-18: caught 1/2, false alarms 0/1")


@pytest.mark.parametrize("content", [
    "{", "[]", json.dumps(evaluation()), json.dumps({**evaluation(), "ran_at": "2026-12-18T12:00:00"}),
    json.dumps({**evaluation(caught=-1), "ran_at": NOW.isoformat()}),
    json.dumps({**evaluation(caught=True), "ran_at": NOW.isoformat()}),
    json.dumps({**evaluation(), "flaws": "2", "ran_at": NOW.isoformat()}),
], ids=["truncated", "not-an-object", "no-time", "naive-time", "negative", "boolean", "text"])
def test_an_invalid_eval_report_is_an_error(logs, capsys, content):
    (logs / "review-eval-2026-12-18.json").write_text(content, encoding="utf-8")
    assert cli(logs, "summary") == 1
    assert "review-eval-2026-12-18.json: invalid eval report" in capsys.readouterr().err


@pytest.mark.parametrize("days", ["0", "-1", "x", "1.5"])
def test_summary_takes_a_positive_whole_number_of_days(logs, days):
    with pytest.raises(SystemExit) as exit:
        cli(logs, "summary", "--days", days)
    assert exit.value.code == 2


@pytest.mark.parametrize("content", [
    "{", "[]", json.dumps({**review(), "findings": "none", "reviewed_at": NOW.isoformat()}),
    json.dumps({**review(), "notes": None, "reviewed_at": NOW.isoformat()}), json.dumps(review()),
    json.dumps({**review(), "reviewed_at": "yesterday"}),
    json.dumps({**review(), "reviewed_at": "2026-12-18T12:00:00"}), b"\xff{}",
], ids=["truncated", "not-an-object", "findings-not-a-list", "notes-not-a-list", "no-time", "bad-time", "naive-time",
        "not-utf-8"])
@pytest.mark.parametrize("command", [("list",), ("summary",), ("grade", f"pr20-{HEAD[:12]}.json#f1", "useful")])
def test_an_invalid_stored_review_is_an_error(logs, capsys, content, command):
    (logs / "reviews").mkdir()
    path = logs / "reviews" / f"pr20-{HEAD[:12]}.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    assert cli(logs, *command) == 1
    assert f"pr20-{HEAD[:12]}.json: invalid stored review" in capsys.readouterr().err
    assert not (logs / "review-grades.tsv").exists()


@pytest.mark.parametrize("name", ["review-grades.tsv", "review-escapes.tsv"])
@pytest.mark.parametrize("line", ["only\ttwo", "yesterday\t20\t\tmissed"], ids=["fields", "time"])
def test_an_invalid_row_is_an_error(logs, capsys, name, line):
    (logs / name).write_text(line + "\n", encoding="utf-8")
    assert cli(logs, "summary") == 1
    assert f"{name}:1:" in capsys.readouterr().err


URL = "https://github.com/octo/project"


def opened(logs, pr, report, issue=None, days_ago=0., log="autopilot-2026-12-18.tsv"):
    """A run's row for the PR that it opened, and the worker's report beside the log that the row names."""
    issue = issue or pr + 100
    when = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    with (logs / log).open("a", encoding="utf-8") as out:
        out.write(f"{when}\tissue#{issue}\tlaunch\topen, approved and unblocked\t{URL}/issues/{issue}\n"
                  f"{when}\tissue#{issue}\topened\t#{issue}: {URL}/pull/{pr}\t{logs / str(issue)}.log\n")
    if report is not None:
        (logs / f"{issue}.result.md").write_text(report, encoding="utf-8")


def sort_into(logs, topic, *items, line="Ignore: Tests that could not run."):
    """The rows that autopilot stores when its reviewer sorts these comments, each a PR number, into the topic."""
    with review_grade.walk(logs) as folder:
        for pr in items:
            review_grade.append(folder, "review-topics.tsv", f"pr{pr}-{HEAD[:12]}.json#n1", topic, line)


def lessons(logs, capsys):
    capsys.readouterr()
    assert cli(logs, "lessons") == 0
    return capsys.readouterr().out.splitlines()


REPORT = """Changed the parser.

1. This numbered line is no choice.

## Choices

1. **Tabs.** I split at tabs.
   Another option was commas,\twhich the names can hold.
2. A question: should `list` sort? For now it does not.

   - It would need a date.

## Proof

1. All tests pass.
"""
TESTS = "The reviewer could not run the tests"


def test_lessons_prints_the_choices_and_the_repeated_topics(logs, capsys):
    assert lessons(logs, capsys) == []
    opened(logs, 20, REPORT, days_ago=2)
    opened(logs, 21, "No choices.\n\n## Choices\n\nNone\n", days_ago=1)
    opened(logs, 22, "A report without the section.\n")
    opened(logs, 23, None)  # its report is gone
    sort_into(logs, TESTS, 21, 20, 21)
    sort_into(logs, "A name is unclear", 20, line="Check: Each name says what it holds.")  # on one PR only
    assert lessons(logs, capsys) == [
        "pr20#c1\t**Tabs.** I split at tabs. Another option was commas, which the names can hold.",
        "pr20#c2\tA question: should `list` sort? For now it does not. - It would need a date.",
        f"t1\t{TESTS} | #20, #21 | Ignore: Tests that could not run."]


def test_lessons_prints_the_ten_newest_choices_of_the_last_seven_days_and_counts_the_others(logs, capsys):
    five = "## Choices\n" + "".join(f"{n}. Choice {n}\n" for n in range(1, 6))
    opened(logs, 19, five, days_ago=7.1)
    opened(logs, 23, five, days_ago=6.9)
    opened(logs, 22, five, days_ago=1, log="autopilot-2026-12-17-1.tsv")
    opened(logs, 21, five, days_ago=3)
    assert lessons(logs, capsys) == [f"pr{pr}#c{n}\tChoice {n}" for pr in (22, 21) for n in range(1, 6)] + [
        "5 more choices"]
    assert summary(logs, capsys).endswith(", escapes 0, open choices 15, open topics 0")


def test_a_second_launch_replaces_the_choices_of_the_first(logs, capsys):
    """The issue's report is the second worker's, so none of its choices may show under the first PR."""
    opened(logs, 20, REPORT, issue=7, days_ago=2)
    opened(logs, 30, "## Choices\n1. Commas.\n", issue=7, days_ago=1)
    assert lessons(logs, capsys) == ["pr30#c1\tCommas."]
    assert cli(logs, "answer", "pr20#c1", "keep") == 1


def test_choices_of_a_claude_run_with_several_results_all_show(logs, capsys):
    opened(logs, 20, "### Result 1 of 2\n\n## Choices\n\n1. Tabs.\n\n"
                     "### Result 2 of 2\n\n1. Checked.\n\n## Choices\n1) Dots.")
    assert lessons(logs, capsys) == ["pr20#c1\tTabs.", "pr20#c2\tDots."]


@pytest.mark.parametrize(("reply", "issue"), [("keep", ""), ("change", "7"), ("always", "7"), ("skip", "")])
def test_an_answered_choice_leaves_the_list(logs, capsys, reply, issue):
    opened(logs, 20, REPORT)
    before = contents(logs)
    assert cli(logs, "answer", "pr20#c1", reply, *(["--issue", issue] if issue else [])) == 0
    assert tsv(logs / "review-answers.tsv") == [["2026-12-18T12:00:00+00:00", "pr20#c1", reply, issue]]
    assert [line.split("\t")[0] for line in lessons(logs, capsys)] == ["pr20#c2"]
    assert {path: text for path, text in contents(logs).items() if path.name != "review-answers.tsv"} == before


@pytest.mark.parametrize(("args", "error"), [
    (("pr20#c1", "change"), "change needs --issue"), (("pr20#c1", "always"), "always needs --issue"),
    (("t1", "always"), "always needs --issue"), (("t1", "keep"), "takes only always or skip"),
    (("t1", "change", "--issue", "7"), "takes only always or skip"), (("t2", "skip"), "no choice or topic t2"),
    (("pr20#c3", "keep"), "no choice or topic pr20#c3"),
], ids=["change-no-issue", "always-no-issue", "topic-no-issue", "topic-keep", "topic-change", "no-topic", "no-choice"])
def test_answer_refuses_a_missing_issue_an_unknown_id_or_the_wrong_answer(logs, capsys, args, error):
    opened(logs, 20, REPORT)
    sort_into(logs, TESTS, 20, 21)
    assert cli(logs, "answer", *args) == 1
    assert error in capsys.readouterr().err and not (logs / "review-answers.tsv").exists()


@pytest.mark.parametrize("args", [("pr20#c1", "maybe"), ("pr20#c1", "change", "--issue", "#7"), ("pr20#c1",)])
def test_answer_takes_only_the_four_answers_and_an_issue_number(logs, args):
    opened(logs, 20, REPORT)
    with pytest.raises(SystemExit) as exit:
        cli(logs, "answer", *args)
    assert exit.value.code == 2 and not (logs / "review-answers.tsv").exists()


def test_a_choice_keeps_its_id_and_can_be_answered_after_it_left_the_list(logs, capsys):
    opened(logs, 20, REPORT, days_ago=30)
    assert lessons(logs, capsys) == [] and cli(logs, "answer", "pr20#c2", "keep") == 0


def test_a_topic_stays_until_an_answer_and_a_skipped_one_comes_back_with_another_pr(logs, monkeypatch, capsys):
    line = f"t1\t{TESTS} | #20, #21 | Ignore: Tests that could not run."
    at(monkeypatch, 200)
    sort_into(logs, TESTS, 20, 21)
    at(monkeypatch, 100)
    assert lessons(logs, capsys) == [line]  # without an answer, whatever its age
    assert cli(logs, "answer", "t1", "skip") == 0
    assert lessons(logs, capsys) == []
    at(monkeypatch, 50)
    sort_into(logs, TESTS, 21, line="")
    assert lessons(logs, capsys) == []  # another comment, but on a PR that the owner saw
    sort_into(logs, TESTS, 22, line="")
    assert lessons(logs, capsys) == [line.replace("#21", "#21, #22")]
    at(monkeypatch, 40)
    assert cli(logs, "answer", "t1", "skip") == 0 and lessons(logs, capsys) == []


def test_an_older_comment_that_is_sorted_after_a_skip_does_not_bring_the_topic_back(logs, monkeypatch, capsys):
    """Review of PR #190: one call sorts at most 100 comments, so an older one can get its topic after the owner's skip.
    The time of its review counts, not the time of the sorting."""
    def sort(*reviews):
        with review_grade.walk(logs) as folder:
            for path in reviews:
                review_grade.append(folder, "review-topics.tsv", f"{path.name}#n1", TESTS, "Ignore: Tests.")
    at(monkeypatch, 9)
    older = keep(logs, review(pr=22, notes=["No test ran."]))
    shown = [keep(logs, review(pr=pr, notes=["No test ran."])) for pr in (20, 21)]
    at(monkeypatch, 8)
    sort(*shown)
    at(monkeypatch, 7)
    assert cli(logs, "answer", "t1", "skip") == 0
    at(monkeypatch, 6)
    sort(older)
    assert lessons(logs, capsys) == [] and "open topics" not in summary(logs, capsys)
    at(monkeypatch, 5)
    again = keep(logs, review(pr=20, notes=["No test ran."]))
    at(monkeypatch, 4)
    sort(again)
    assert lessons(logs, capsys) == []  # a new comment, but on a PR that the owner saw
    at(monkeypatch, 3)
    newer = keep(logs, review(pr=22, notes=["No test ran."]))
    at(monkeypatch, 2)
    sort(newer)  # the owner never saw #22 under the topic, and this comment is newer than the answer
    assert lessons(logs, capsys) == [f"t1\t{TESTS} | #20, #21, #22 | Ignore: Tests."]


def test_a_topic_with_the_answer_always_does_not_come_back(logs, monkeypatch, capsys):
    at(monkeypatch, 2)
    sort_into(logs, TESTS, 20, 21)
    at(monkeypatch, 1)
    assert cli(logs, "answer", "t1", "always", "--issue", "190") == 0
    at(monkeypatch, 0)
    sort_into(logs, TESTS, 22, 23, line="")
    assert lessons(logs, capsys) == []


def test_summary_counts_the_open_choices_and_topics_before_the_eval(logs, capsys):
    opened(logs, 20, REPORT)
    sort_into(logs, TESTS, 20, 21)
    sort_into(logs, "A name is unclear", 20, 22)
    line = "Last 7 days: reviews 0, findings 0, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0"
    assert summary(logs, capsys) == f"{line}, open choices 2, open topics 2"
    assert cli(logs, "answer", "pr20#c1", "keep") == cli(logs, "answer", "t2", "skip") == 0
    review_grade.store_eval(logs, evaluation())
    assert summary(logs, capsys) == (
        f"{line}, open choices 1, open topics 1; latest eval 2026-12-18: caught 1/2, false alarms 0/1")
    assert cli(logs, "answer", "pr20#c2", "keep") == cli(logs, "answer", "t1", "skip") == 0
    assert summary(logs, capsys).startswith(f"{line}; latest eval")


def test_ungraded_leaves_out_sorted_comments_and_old_reviews(logs, monkeypatch):
    """Autopilot's reviewer sorts these. A grade does not count as a topic."""
    at(monkeypatch, 31)
    keep(logs, review(findings=["old"]))
    at(monkeypatch, 29)
    name = keep(logs, review(pr=21, findings=["a"], notes=["b"])).name
    at(monkeypatch, 0)
    assert cli(logs, "grade", f"{name}#f1", "useful") == 0
    assert review_grade.ungraded(logs, review_grade.TOPICS, days=30) == [(f"{name}#f1", "a"), (f"{name}#n1", "b")]
    sort_into(logs, TESTS, 21)
    assert review_grade.ungraded(logs, review_grade.TOPICS, days=30) == [(f"{name}#f1", "a")]


@pytest.mark.parametrize("name", ["review-topics.tsv", "review-answers.tsv"])
def test_an_invalid_topic_or_answer_row_is_an_error(logs, capsys, name):
    (logs / name).write_text("only\ttwo\n", encoding="utf-8")
    for command in ("lessons", "summary"):
        assert cli(logs, command) == 1
        assert f"{name}:1:" in capsys.readouterr().err


def test_logs_must_be_a_folder(tmp_path, capsys):
    assert review_grade.main(["--logs", str(tmp_path / "missing"), "summary"]) == 1
    assert "is not a folder" in capsys.readouterr().err
    assert not (tmp_path / "missing").exists()


def test_review_grade_imports_nothing_that_reaches_the_network_or_github():
    """The grades and escapes stay local files: the tool imports no module that runs a command or opens a socket."""
    tree = ast.parse(Path(review_grade.__file__).read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= {"argparse", "collections", "contextlib", "datetime", "itertools", "json", "os", "re", "stat",
                        "sys", "pathlib", "tempfile"}
