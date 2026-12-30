"""The scheduled and on-demand production paths use only temporary hubs."""

import fcntl
import json
import os
import plistlib
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from test_kit_map import STEPS, TOKEN, milestone, tables, use_tools, write_kit
from test_new_hub import runner_hubs
from test_review_grade import deadline


TODAY = date(2026, 12, 18)


class Day(date):
    """The day of the daily job in a test."""
    now = TODAY

    @classmethod
    def today(cls):
        return cls.now


@pytest.fixture(autouse=True)
def backup(runner_hubs, monkeypatch, tmp_path):
    """Each test has a fixed day and its own home, where the job makes its copies, and the owner hub has notes."""
    import daily
    monkeypatch.setattr(daily, "date", Day)
    monkeypatch.setattr(Day, "now", TODAY)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    (tmp_path / "user").mkdir()
    (runner_hubs[0] / "notes").mkdir()
    return tmp_path / "user/agent-kit-backup"


def makes_the_copy(args):
    return Path(args[0]).name in ("find", "rsync") or "agent-kit-backup" in args[-1]


def fake_commands(monkeypatch, *real):
    """Fake the report's commands, except local git, the backup and the kit scripts named in real. gh lists nothing."""
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args or makes_the_copy(args) or Path(args[1]).name in real:
            return real_run(cmd, **kw)
        out = "[]" if args[0] == "gh" else "12\tworktrees" if args[0] == "du" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(subprocess, "run", run)


def test_launchagent_install_and_uninstall(runner_hubs, monkeypatch, tmp_path, capsys):
    import new_hub
    hub, project = runner_hubs
    kit = hub / "agent-kit"
    monkeypatch.setattr(new_hub, "KIT", kit)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    assert new_hub.main(["--hub", str(project), "--install-daily", "06:35"]) == 1
    monkeypatch.chdir(hub)
    assert new_hub.main(["--hub", str(hub), "--install-daily", "06:35"]) == 0
    path, = (Path.home() / "Library/LaunchAgents").glob("*.plist")
    job = plistlib.loads(path.read_bytes())
    assert path.stem == job["Label"]
    assert job["ProgramArguments"] == [sys.executable, str(kit / "workers/daily.py"), "--hub", str(hub)]
    assert job["StartCalendarInterval"] == {"Hour": 6, "Minute": 35}
    assert job["WorkingDirectory"] == str(hub) and "launchctl bootstrap" in capsys.readouterr().out
    assert new_hub.main(["--hub", str(hub), "--uninstall-daily"]) == 0
    assert not path.exists()


def test_daily_report_order_and_rotation(runner_hubs, tmp_path, monkeypatch):
    import daily
    owner, project = runner_hubs
    kit = owner / "agent-kit"
    notes = owner / "notes"
    for day in range(1, 10):
        (notes / f"daily-2001-01-{day:02}.md").touch()
    (notes / "daily-owner.md").touch()
    calls = []
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args or makes_the_copy(args):
            return real_run(cmd, **kw)
        calls.append((args, Path(kw["cwd"])))
        out, rc = "", 0
        if args[:3] == ["gh", "issue", "list"]:
            out = json.dumps([dict(number=40, title="Boundaries", labels=[{"name": "from:project"}])])
        elif args[:3] == ["gh", "pr", "list"]:
            assert args[args.index("--state") + 1] == "merged" and any("merged:>=" in a for a in args)
            out = json.dumps([dict(number=140, title="Earlier run", url="https://example.org/pull/140")])
        elif Path(args[1]).name == "update_kit.py":
            rc, out = 3, f"Projects:\n  {project}: needs you: project protection\n"
        elif Path(args[1]).name == "autopilot.py":
            logs = owner / "agent-kit-wt/logs"
            logs.mkdir(parents=True)
            (logs / "autopilot-example.tsv").write_text(
                "now\tpr#141\tfailure\treview failed\tkit/pull/141\n")
        elif args[0] == "du":
            out = "12\tworktrees"
        return subprocess.CompletedProcess(cmd, rc, out, "")
    monkeypatch.setattr(subprocess, "run", run)
    assert daily.main(["--hub", str(project)]) == 1
    assert not calls
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 1
    assert calls[0] == ([sys.executable, str(kit / "workers/update_kit.py")], kit)
    scripts = [(Path(cmd[1]).name, cmd) for cmd, _ in calls if cmd[0] == sys.executable]
    assert [s for s, _ in scripts] == ["update_kit.py", *["cleanup_worktrees.py"] * 2, "autopilot.py", "names.py", "kit_map.py"]
    cleanups = [cmd for name, cmd in scripts if name == "cleanup_worktrees.py"]
    assert [cmd[cmd.index("--hub") + 1] for cmd in cleanups] == [str(owner), str(project)]
    assert "--report-only" not in cleanups[0] and "--report-only" in cleanups[1]
    assert scripts[-3][1][2:] == scripts[-2][1][2:] == ["--repo", str(kit)] and scripts[-1][1][2:] == ["--all"]
    report = (notes / f"daily-{TODAY}.md").read_text()
    for value in ("from:project", "#40", "Boundaries", "Earlier run", "#140", "review failed", "project protection", "KiB"):
        assert value in report
    assert sorted(p.name for p in notes.glob("daily-2001*")) == [f"daily-2001-01-{i:02}.md" for i in range(4,10)]
    assert (notes / "daily-owner.md").exists()


def test_product_cannot_start_production_by_passing_owner_path(runner_hubs, monkeypatch):
    import daily
    owner, _ = runner_hubs
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("entered production from a project"))
    assert daily.main(["--hub", str(owner)]) == 1


def test_schedule_from_nested_owner_folder(runner_hubs, monkeypatch, tmp_path):
    import new_hub
    owner, _ = runner_hubs
    monkeypatch.chdir(owner / "agent-kit")
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    assert new_hub.main(["--install-daily", "00:00"]) == 0
    assert new_hub.main(["--uninstall-daily"]) == 0


def test_daily_reports_an_unusable_kit_checkout(runner_hubs, monkeypatch):
    import daily
    owner, _ = runner_hubs
    monkeypatch.chdir(owner)
    (owner / "agent-kit").rename(owner / "missing-kit")
    assert daily.main(["--hub", str(owner)]) == 1
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    assert "missing clone" in report and "autopilot" in report


UNAVAILABLE = {"invalid": f"pr4-{'b' * 12}.json: invalid stored review", "symlink": "refusing to follow the symlink",
               "fifo": "review-grades.tsv is not a regular file"}


@pytest.mark.parametrize("project_logs", ["missing", "escapes-only", "unfilled", *UNAVAILABLE])
def test_daily_reports_the_review_value_of_each_log_folder(runner_hubs, monkeypatch, deadline, project_logs):
    """An unfilled file is a review without a valid verdict, so it is no review. Review of PR #131: a project's logs
    symlink to the kit's logs counted the kit's reviews twice, and a FIFO in a logs folder blocked the report. Each
    makes that folder's line unavailable, and the report still comes."""
    import daily
    import review_grade
    owner, project = runner_hubs
    logs, other = owner / "agent-kit-wt/logs", project / "project-wt/logs"
    logs.mkdir(parents=True)
    review_grade.store(review_grade.reserve(logs, 7, "a" * 40), {
        "repository": "team/agent-kit", "pr": 7, "issue": 3, "head": "a" * 40, "reviewer": "codex",
        "verdict": "changes", "findings": ["Done check 1 is unmet."], "notes": ["L1: Consider a verb."],
        "lens_mode": "shadow", "lens_checks": ["L1"]})
    assert review_grade.main(["--logs", str(logs), "grade", f"pr7-{'a' * 12}.json#f1", "useful"]) == 0
    assert review_grade.main(["--logs", str(logs), "escape", "--pr", "7", "--text", "Missed a typo."]) == 0
    if project_logs == "symlink":
        other.parent.mkdir(exist_ok=True)
        other.symlink_to(logs, target_is_directory=True)
    elif project_logs != "missing":
        other.mkdir(parents=True)
        assert review_grade.main(["--logs", str(other), "escape", "--pr", "4", "--text", "Missed."]) == 0
    if project_logs == "unfilled":
        review_grade.reserve(other, 4, "b" * 40)
    if project_logs == "invalid":
        (other / "reviews").mkdir()
        (other / "reviews" / f"pr4-{'b' * 12}.json").write_text("{", encoding="utf-8")
    if project_logs == "fifo":
        review_grade.store(review_grade.reserve(other, 4, "b" * 40), {
            "repository": "team/project", "pr": 4, "issue": 2, "head": "b" * 40, "reviewer": "codex",
            "verdict": "approve", "findings": [], "notes": [], "lens_mode": None, "lens_checks": []})
        os.mkfifo(other / "review-grades.tsv")
    fake_commands(monkeypatch)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == (project_logs in UNAVAILABLE)
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    section = report.split("\n## Review value\n\n", 1)[1].split("\n\n", 1)[0]
    assert section.splitlines() == [
        f"- {logs} · Last 7 days: reviews 1, findings 1, notes 1, grades useful 1 / noise 0 / wrong 0, escapes 1",
        f"- {other} · " + ("Unavailable." if project_logs in UNAVAILABLE else "No reviews."),
    ]
    failures = report.split("\n## Check failures\n\n", 1)[1].split("\n\n", 1)[0]
    if project_logs in UNAVAILABLE:
        [failure] = failures.splitlines()
        assert failure.startswith(f"- {other}: ") and UNAVAILABLE[project_logs] in failure
    else:
        assert failures == "None."


def test_daily_review_value_adds_the_latest_eval(runner_hubs, monkeypatch):
    """A log folder with an eval and no reviews still shows the eval's counts."""
    import daily
    import review_grade
    owner, project = runner_hubs
    logs, other = owner / "agent-kit-wt/logs", project / "project-wt/logs"
    logs.mkdir(parents=True)
    other.mkdir(parents=True)
    review_grade.store_eval(other, {"repository": "octo/project", "reviewer": "codex", "caught": 2, "flaws": 3,
                                    "false_alarms": 1, "controls": 2, "errors": 0, "checks": [], "cases": []})
    fake_commands(monkeypatch)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 0
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    section = report.split("\n## Review value\n\n", 1)[1].split("\n\n", 1)[0]
    ran = review_grade.latest_eval(other)["ran_at"].date()
    assert section.splitlines() == [
        f"- {logs} · No reviews.",
        f"- {other} · Last 7 days: reviews 0, findings 0, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0; "
        f"latest eval {ran}: caught 2/3, false alarms 1/2",
    ]


def test_daily_runs_no_script_of_an_unmerged_kit_branch(runner_hubs, monkeypatch, tmp_path):
    """Review of PR #146: the report ran kit_map.py of a PR branch, with the owner's access to credentials."""
    import daily
    owner, _ = runner_hubs
    kit = owner / "agent-kit"
    write_kit(kit, tmp_path / "homes")
    ran = tmp_path / "ran"
    (kit / "workers/kit_map.py").write_text(f"open({str(ran)!r}, 'w').close()\nprint('from the PR branch')\n")
    subprocess.run(["git", "-C", str(kit), "switch", "-q", "-c", "unmerged-pr"], check=True)
    real_run, calls = subprocess.run, []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(list(map(str, cmd))) or real_run(cmd, **kw))
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 1
    assert not ran.exists() and [cmd for cmd in calls if cmd[0] == sys.executable] == []
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    assert "\n## Kit map\n\nUnavailable.\n\n" in report and "from the PR branch" not in report
    failures = report.split("\n## Check failures\n\n", 1)[1].split("\n\n", 1)[0]
    assert "is on 'unmerged-pr', expected main" in failures and "Skipped the kit map" in failures


@pytest.mark.parametrize("fault", [None, "invalid stack", "crash"])
def test_daily_report_starts_with_the_kit_map(runner_hubs, monkeypatch, tmp_path, fault):
    """The map of every hub runs for real, on fixture settings and homes. Its failure costs the report only the map, and
    a repo that GitHub cannot show costs only its rows."""
    import daily
    owner, project = runner_hubs
    kit = owner / "agent-kit"
    write_kit(kit, tmp_path / "homes")
    tools = use_tools(tmp_path / "bin", monkeypatch, ["team/agent-kit"])
    tools.github({"team/agent-kit": {"milestones": [[milestone(1, "Pilot")]]}, "octo/project": {"down": ["prs"]}})
    if fault == "invalid stack":
        (kit / "stack.toml").write_text("[[row")
    elif fault == "crash":
        (kit / "workers/kit_map.py").write_text("raise RuntimeError('synthetic crash')\n")
    fake_commands(monkeypatch, "kit_map.py")
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == bool(fault)
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    title, first, *rest = report.split("\n## ")
    assert title == f"# Production run {TODAY}\n" and first.startswith("Kit map\n\n")
    assert [section.split("\n", 1)[0] for section in rest] == [
        "Open kit issues by label", "Kit update", "Merges", "Review value", "Check failures", "Worktree cleanup",
        "Worktree disk usage", "Backup"]
    failures = rest[4].split("\n\n", 1)[1].strip()
    if fault:
        assert first == "Kit map\n\nUnavailable.\n"
        assert "kit_map.py" in failures and ("synthetic crash" if fault == "crash" else "stack.toml") in failures
    else:
        found = tables(first)
        assert [row[0] for row in found["The loop"][1:]] == STEPS
        assert found[str(owner), "Project phases"][1] == ["team/agent-kit", "Pilot", "0 of 0 closed", "now"]
        assert found[str(project), "Project phases"][1][:2] == ["octo/project", "none set"]
        assert "GitHub cannot be read" in found[str(project), "Who did the work"][1][1]
        assert failures == "None." and TOKEN not in report


TOTALS = "right to wait 1 · waited for nothing 2 · missed a conflict 0 · 4 of 15 issues"


@pytest.mark.parametrize("merges", [[], [{"number": 7, "title": "Tidy", "url": "https://example.org/pull/7"}]])
@pytest.mark.parametrize("fault", [None, "crash", "another branch"])
def test_daily_shows_the_totals_of_the_lock_on_names_in_one_line(runner_hubs, monkeypatch, merges, fault):
    import daily
    owner, _ = runner_hubs
    kit = owner / "agent-kit"
    fake_commands(monkeypatch)
    fake_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if Path(args[1]).name == "names.py":
            assert args[2:] == ["--repo", str(kit)] and fault != "another branch"
            report = f"# Watch report of team/agent-kit\n\n- #11 changed names\n\n{TOTALS}\n"
            return subprocess.CompletedProcess(cmd, bool(fault), "" if fault else report, "names: no main" if fault else "")
        if args[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(merges), "")
        return fake_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    if fault == "another branch":
        subprocess.run(["git", "-C", str(kit), "switch", "-q", "-c", "unmerged-pr"], check=True)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == bool(fault)
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    section, failures = (report.split(f"\n## {title}\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
                         for title in ("Merges", "Check failures"))
    listed = "- Unavailable." if fault == "another branch" else "- [#7](https://example.org/pull/7) Tidy" if merges else "- None."
    assert section == [listed, f"- A lock on names, only watched: {'Unavailable.' if fault else TOTALS}"]
    assert any("names: no main" in line for line in failures) == (fault == "crash")
    assert "#11 changed names" not in report


def fill(hub, *paths):
    for path in paths:
        (hub / path).parent.mkdir(parents=True, exist_ok=True)
        (hub / path).write_text(f"synthetic {path}\n")


def files(folder):
    """Each file and link below folder, with its text or its target."""
    return {str(path.relative_to(folder)): os.readlink(path) if path.is_symlink() else path.read_text()
            for path in folder.rglob("*") if path.is_symlink() or path.is_file()}


@pytest.fixture
def run_daily(runner_hubs, monkeypatch):
    """Run the daily job on a day after TODAY. Return the report's Backup lines and Check failures."""
    import daily
    owner, _ = runner_hubs
    fake_commands(monkeypatch)
    monkeypatch.chdir(owner)

    def run(after=0):
        Day.now = TODAY + timedelta(days=after)
        status = daily.main(["--hub", str(owner)])
        name = f"daily-{Day.now}.md"  # in the hub folder when the notes folder cannot take it
        report = (owner / name if (owner / name).exists() else owner / "notes" / name).read_text()
        copies, failures = (report.split(f"\n## {title}\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
                            for title in ("Backup", "Check failures"))
        assert status == (failures != ["None."])
        return copies, failures
    return run


def test_backup_holds_only_the_notes_and_review_records_of_each_hub(runner_hubs, run_daily, backup, tmp_path):
    owner, project = runner_hubs
    logs = "project-wt/logs"
    kept = ["CLAUDE.md", "notes/plan.md", "notes/deep/er/we[i]rd *name.md", "notes/.hidden", f"{logs}/reviews/pr4.json",
            f"{logs}/review-answers.tsv", f"{logs}/review-topics.tsv", f"{logs}/autopilot-1.tsv"]
    fill(project, *kept, "AGENTS.md", ".claude/settings.json", "project/code.py", "project/notes/n.md",
         "project-wt/12-branch/hub.toml", "project-wt/12-branch/notes/n.md", f"{logs}/7.log", f"{logs}/autopilot-1.log",
         f"{logs}/review-eval-1.log", f"{logs}/notes/n.md", "other-wt/logs/autopilot-1.tsv", "worker home/auth.json")
    fill(owner, "notes/owner.md", "agent-kit-wt/logs/reviews/pr7.json")
    fill(tmp_path / "outside", "private.txt")
    for name, target in {"folder": tmp_path / "outside", "file": tmp_path / "outside/private.txt", "gone": "x"}.items():
        (project / "notes" / name).symlink_to(target)
    os.mkfifo(project / "notes/fifo")
    (project / "notes/big").write_bytes(b"x" * 300 * 1024)
    copies, failures = run_daily()
    assert failures == ["None."]
    copy = backup / "current"
    links = {"notes/folder": str(tmp_path / "outside"), "notes/file": str(tmp_path / "outside/private.txt"),
             "notes/gone": "x"}
    assert files(copy / "product hub") == links | {
        path: (project / path).read_text() for path in ["hub.toml", "notes/big", *kept]}
    assert files(copy / "production") == {path: (owner / path).read_text() for path in [
        "hub.toml", "hubs.toml", "notes/owner.md", "agent-kit-wt/logs/reviews/pr7.json"]}
    assert backup.stat().st_mode & 0o777 == 0o700
    [line] = copies
    folder, size, made = line.split(" · ")
    assert (folder, made) == (f"- {copy}", f"made {TODAY}")
    assert 300 <= int(size.removesuffix(" KiB")) < 500


def test_backup_holds_the_review_grades_and_the_results_of_the_reviewer_tests(runner_hubs, run_daily, backup):
    """The kit's own scripts write the files, so the backup must know the names that they choose."""
    import review_grade
    _, project = runner_hubs
    logs = project / "project-wt/logs"
    fill(logs, "7.log", "review-eval-1.log")
    review_grade.store(review_grade.reserve(logs, 4, "b" * 40), {
        "repository": "octo/project", "pr": 4, "issue": 2, "head": "b" * 40, "reviewer": "codex", "verdict": "changes",
        "findings": ["Done check 1 is unmet."], "notes": [], "lens_mode": None, "lens_checks": []})
    assert review_grade.main(["--logs", str(logs), "grade", f"pr4-{'b' * 12}.json#f1", "useful"]) == 0
    assert review_grade.main(["--logs", str(logs), "escape", "--pr", "4", "--text", "Missed a typo."]) == 0
    evals = {review_grade.store_eval(logs, {
        "repository": "octo/project", "reviewer": "codex", "caught": 2, "flaws": 3, "false_alarms": 1, "controls": 2,
        "errors": 0, "checks": [], "cases": []}).name for _ in range(2)}
    _, failures = run_daily()
    assert failures == ["None."]
    copy = files(backup / "current/product hub/project-wt/logs")
    assert copy.keys() == {"review-grades.tsv", "review-escapes.tsv", f"reviews/pr4-{'b' * 12}.json", *evals}
    assert len(evals) == 2 and copy == {name: (logs / name).read_text() for name in copy}


def test_backup_updates_current_with_only_the_changes(runner_hubs, run_daily, backup):
    """The copy of a read-only folder takes changes too, and goes when the hub's folder goes."""
    _, project = runner_hubs
    fill(project, "notes/same.md", "notes/changed.md", "notes/gone.md", "notes/type/a.md", "notes/locked/a.md",
         "notes/same-size.md", "project-wt/logs/reviews/pr4.json")
    (project / "notes/locked").chmod(0o555)
    for name in ("same", "same-size"):
        os.utime(project / f"notes/{name}.md", (10**9, 10**9))
    backup.mkdir(mode=0o755)
    run_daily()
    copy = backup / "current/product hub"
    same = (copy / "notes/same.md").stat()
    assert backup.stat().st_mode & 0o777 == 0o700
    (project / "notes/changed.md").write_text("a longer text than before\n")
    edited = project / "notes/same-size.md"
    edited.write_text(edited.read_text().upper())
    os.utime(edited, ns=(10**18, 10**18 + 5 * 10**8))  # half a second later, with the same size
    (project / "notes/gone.md").unlink()
    (project / "notes/type/a.md").unlink()
    (project / "notes/type").rmdir()
    (project / "notes/locked").chmod(0o755)
    (project / "notes/locked/a.md").unlink()
    (project / "notes/locked").rmdir()
    (project / "project-wt/logs").rename(project / "project-wt/moved")
    (project / "project-wt/logs").symlink_to("moved")
    fill(project, "notes/type", "notes/new.md")
    copies, _ = run_daily(6)
    assert files(copy) == {"project-wt/logs": "moved"} | {path: (project / path).read_text() for path in [
        "hub.toml", "notes/same.md", "notes/same-size.md", "notes/changed.md", "notes/type", "notes/new.md"]}
    now = (copy / "notes/same.md").stat()
    assert (now.st_ino, now.st_ctime_ns) == (same.st_ino, same.st_ctime_ns)
    assert not (copy / "notes/locked").exists()
    assert [line.split(" · made ")[1] for line in copies] == [str(TODAY)]


def test_backup_keeps_two_copies_and_starts_a_new_one_after_seven_days(runner_hubs, run_daily, backup):
    """The age counts from the day that current was made, so a daily update does not stop the change."""
    _, project = runner_hubs
    note = project / "notes/plan.md"
    fill(project, "notes/locked/a.md")
    (project / "notes/locked").chmod(0o555)
    made = {}
    for after in range(16):
        note.write_text("x" * (after + 1))
        copies, failures = run_daily(after)
        assert failures == ["None."]
        assert sorted(path.name for path in backup.iterdir()) == ["current", "previous"][:len(copies)]
        assert (backup / "current/product hub/notes/plan.md").read_text() == note.read_text()
        made[after] = [(date.fromisoformat(line.split(" · made ")[1]) - TODAY).days for line in copies]
        if after in (7, 13, 14):
            assert len((backup / "previous/product hub/notes/plan.md").read_text()) == (7 if after < 14 else 14)
    (project / "notes/locked").chmod(0o755)
    assert made == {after: [0] if after < 7 else [7, 0] if after < 14 else [14, 7] for after in range(16)}


@pytest.mark.parametrize("fault", ["missing", "unreadable", "unreadable subfolder", "link", "no hub", "same name"])
def test_backup_keeps_every_copy_when_notes_cannot_be_read(runner_hubs, run_daily, backup, tmp_path, fault):
    """The other hub still gets its update, and the first good run after day seven makes the new copy."""
    owner, project = runner_hubs
    fill(project, "notes/a/first.md", "notes/z/last.md", "project-wt/logs/reviews/pr4.json")
    run_daily()
    run_daily(7)
    copy, before = backup / "current/product hub", files(backup / "previous")
    kept = files(copy)
    fill(owner, "notes/new.md")
    (project / "project-wt/logs/reviews/pr4.json").unlink()
    notes, registry = project / "notes", owner / "hubs.toml"
    text = registry.read_text()
    if fault == "unreadable":
        notes.chmod(0)
    elif fault == "unreadable subfolder":
        (notes / "a/first.md").unlink()
        (notes / "z").chmod(0)
    elif fault == "no hub":
        project.rename(tmp_path / "moved")
    elif fault == "same name":
        fill(tmp_path / "x/product hub", "notes/other.md")
        registry.write_text("hubs = " + json.dumps([str(owner), str(project), str(tmp_path / "x/product hub")]))
    else:
        notes.rename(project / "moved")
        if fault == "link":
            notes.symlink_to("moved")
    copies, failures = run_daily(14)
    assert files(copy) == kept and files(backup / "previous") == before
    assert (backup / "current/production/notes/new.md").exists()
    assert [line.split(" · made ")[1] for line in copies] == [str(TODAY + timedelta(days=7)), str(TODAY)]
    assert any(line.startswith(f"- Backup of {project}: ") for line in failures)
    if fault == "unreadable":
        notes.chmod(0o755)
    elif fault == "unreadable subfolder":
        (notes / "z").chmod(0o755)
    elif fault == "no hub":
        (tmp_path / "moved").rename(project)
    elif fault == "same name":
        registry.write_text(text)
    else:
        notes.unlink(missing_ok=True)
        (project / "moved").rename(notes)
    copies, failures = run_daily(15)
    assert failures == ["None."]
    assert [line.split(" · made ")[1] for line in copies] == [str(TODAY + timedelta(days=after)) for after in (15, 7)]


@pytest.mark.parametrize("fault", ["missing", "unreadable", "link"])
def test_backup_keeps_the_owner_notes_until_the_folder_is_back(runner_hubs, run_daily, backup, fault):
    """The report must not make a new notes folder. The next run would copy that one and delete the saved notes."""
    owner, _ = runner_hubs
    notes = owner / "notes"
    fill(owner, "notes/plan.md")
    run_daily()
    run_daily(7)
    kept, before = files(backup / "current/production"), files(backup / "previous")
    assert "notes/plan.md" in kept
    if fault == "unreadable":
        notes.chmod(0)
    else:
        notes.rename(owner / "moved")
        if fault == "link":
            notes.symlink_to("moved")
    for after in range(14, 23):
        copies, failures = run_daily(after)
        assert files(backup / "current/production") == kept and files(backup / "previous") == before
        assert any(line.startswith(f"- Backup of {owner}: ") for line in failures)
        assert [line.split(" · made ")[1] for line in copies] == [str(TODAY + timedelta(days=7)), str(TODAY)]
    assert os.path.lexists(notes) == (fault != "missing")
    assert sorted(path.name for path in owner.glob("daily-*")) == [
        f"daily-{TODAY + timedelta(days=after)}.md" for after in range(16, 23)]
    if fault == "unreadable":
        notes.chmod(0o755)
    else:
        notes.unlink(missing_ok=True)
        (owner / "moved").rename(notes)
    copies, failures = run_daily(23)
    assert failures == ["None."] and (notes / f"daily-{TODAY + timedelta(days=23)}.md").exists()
    assert (backup / "current/production/notes/plan.md").exists()
    assert [line.split(" · made ")[1] for line in copies] == [str(TODAY + timedelta(days=after)) for after in (23, 7)]


def check_out(folder, slug=None):
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    if slug:
        subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", f"https://github.com/{slug}.git"], check=True)


@pytest.mark.parametrize("target", ["missing", "unreadable"])
def test_backup_copies_a_linked_hub_toml_without_its_target(runner_hubs, run_daily, backup, tmp_path, target):
    """To read either target is an error. The hub's own checkouts name its repos, and no other worker folder is copied."""
    _, project = runner_hubs
    kept = ["notes/plan.md", "project-wt/logs/reviews/pr4.json", "project-wt/logs/autopilot-1.tsv"]
    fill(project, *kept, "project-wt/logs/7.log", "project-wt/12-branch/notes/n.md", "project/logs/autopilot-1.tsv",
         *(f"{name}-wt/logs/autopilot-1.tsv" for name in ("other", "renamed", "linked")))
    check_out(project / "renamed", "octo/another")
    check_out(tmp_path / "linked", "octo/linked")
    (project / "linked").symlink_to(tmp_path / "linked")
    check_out(project / "scratch")
    run_daily()
    fill(project, "notes/new.md", "project-wt/logs/reviews/pr5.json")
    outside = tmp_path / "outside.toml"
    (project / "hub.toml").rename(outside)
    outside.chmod(0)
    if target == "missing":
        outside.unlink()
    (project / "hub.toml").symlink_to(outside)
    origin = ["git", "-C", str(project / "project"), "remote"]
    subprocess.run([*origin, "set-url", "origin", "git@github.com:Octo/Project.git"], check=True)
    _, failures = run_daily(1)
    assert not any(line.startswith("- Backup") for line in failures)
    copy = files(backup / "current/product hub")
    assert copy == {"hub.toml": str(outside)} | {
        path: (project / path).read_text() for path in [*kept, "notes/new.md", "project-wt/logs/reviews/pr5.json"]}
    subprocess.run([*origin, "remove", "origin"], check=True)
    _, failures = run_daily(2)
    assert any(line.startswith(f"- Backup of {project}: ") for line in failures)
    assert files(backup / "current/product hub") == copy


def test_backup_keeps_every_copy_when_the_registry_cannot_be_read(runner_hubs, run_daily, backup):
    owner, _ = runner_hubs
    run_daily()
    before = files(backup)
    (owner / "hubs.toml").write_text("hubs = [")
    copies, _ = run_daily(8)
    assert files(backup) == before and [line.split(" · made ")[1] for line in copies] == [str(TODAY)]


def test_backup_runs_before_autopilot_and_without_a_pull(runner_hubs, monkeypatch, backup):
    """A shorter PATH, as in the scheduled job, changes nothing. A second daily job waits until the copy is made."""
    import daily
    owner, project = runner_hubs
    fill(project, "notes/plan.md")
    fake_commands(monkeypatch)
    fake_run, order = subprocess.run, []
    pull = 0

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if Path(args[1]).name == "update_kit.py" and pull:
            return subprocess.CompletedProcess(cmd, pull, "The update changed nothing: synthetic pull failure", "")
        if Path(args[0]).name == "rsync":
            with pytest.raises(BlockingIOError):
                lock = os.open(owner, os.O_RDONLY)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(lock)
        if Path(args[1]).name == "autopilot.py":
            order.append((backup / "current/product hub/notes/plan.md").exists())
        return fake_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 0 and order == [True]
    fill(project, "notes/later.md")
    pull = 1
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert daily.main(["--hub", str(owner)]) == 1 and order == [True]
    assert (backup / "current/product hub/notes/later.md").exists()


def test_a_failed_backup_does_not_stop_the_daily_job(runner_hubs, run_daily, backup):
    """A file in the place of the backup folder stops every copy. A note that cannot be read stops only its own."""
    _, project = runner_hubs
    backup.touch()
    copies, [failure] = run_daily()
    assert copies == ["- Unavailable."] and failure.startswith("- Backup: ") and str(backup) in failure
    backup.unlink()
    fill(project, "notes/plan.md", "notes/secret.md")
    (project / "notes/secret.md").chmod(0)
    copies, [failure] = run_daily()
    assert len(copies) == 1 and failure.startswith(f"- Backup of {project}: ") and "secret.md" in failure
    assert (backup / "current/product hub/notes/plan.md").exists() and "synthetic" not in failure


UPDATE = "Kit: a (2026-12-17) → b (2026-12-18)\n  Tidy (#7)\nProjects:\n  /hub: {}\n{}\n"


@pytest.mark.parametrize(("status", "out", "err", "failure"), [
    (0, UPDATE.format("updated", "Restart the Claude sessions of: /hub"), "", None),
    (3, UPDATE.format("needs you: ci is missing", "Nothing"), "", "The section Kit update says what to do."),
    (1, "The update changed nothing: kit work runs now in /hub. Try again later, when it has ended\n", "",
     "The section Kit update says what to do."),
    (1, "", "Traceback: synthetic crash\n", "Traceback: synthetic crash")])
def test_the_daily_job_updates_the_kit_and_every_project_with_the_one_script(
        runner_hubs, monkeypatch, status, out, err, failure):
    """The kit's autopilot starts only with an updated kit. A project that needs its user does not stop it."""
    import daily
    owner, _ = runner_hubs
    kit = owner / "agent-kit"
    fake_commands(monkeypatch)
    fake_run, calls = subprocess.run, []

    def run(cmd, **kw):
        args = list(map(str, cmd))
        calls.append(args)
        if Path(args[1]).name == "update_kit.py":
            assert args[2:] == [] and kw["cwd"] == kit
            return subprocess.CompletedProcess(cmd, status, out, err)
        return fake_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == bool(status)
    names = [Path(args[1]).name for args in calls]
    assert names.count("update_kit.py") == 1 and names.count("autopilot.py") == (status != 1)
    assert "new_hub.py" not in names and not any("pull" in args for args in calls)
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    section, failures = (report.split(f"\n## {title}\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
                         for title in ("Kit update", "Check failures"))
    assert section == ([f"- {line.strip()}" for line in out.splitlines()] or ["None."])
    skipped = ["- Skipped kit autopilot because the kit or registry could not be refreshed."] * (status == 1)
    assert failures == ([f"- {failure}", *skipped] if failure else ["None."])


def test_an_update_that_cannot_start_does_not_stop_the_backup_and_the_report(runner_hubs, monkeypatch, backup):
    import daily
    owner, project = runner_hubs
    fill(project, "notes/plan.md")
    fake_commands(monkeypatch)
    fake_run, names = subprocess.run, []

    def run(cmd, **kw):
        names.append(Path(cmd[1]).name)
        if names[-1] == "update_kit.py":
            raise FileNotFoundError(2, "No such file or directory", "/synthetic/python3")
        return fake_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 1
    assert (backup / "current/product hub/notes/plan.md").exists()
    report = (owner / "notes" / f"daily-{TODAY}.md").read_text()
    section, failures = (report.split(f"\n## {title}\n\n", 1)[1].split("\n\n", 1)[0].splitlines()
                         for title in ("Kit update", "Check failures"))
    assert section == ["None."] and failures == [
        "- update_kit.py: [Errno 2] No such file or directory: '/synthetic/python3'",
        "- Skipped kit autopilot because the kit or registry could not be refreshed."]
    assert "autopilot.py" not in names and {"cleanup_worktrees.py", "kit_map.py"} <= {*names}  # the rest still runs


def test_the_daily_job_of_an_unmerged_kit_branch_starts_no_update(runner_hubs, monkeypatch):
    import daily
    owner, _ = runner_hubs
    subprocess.run(["git", "-C", str(owner / "agent-kit"), "switch", "-q", "-c", "unmerged-pr"], check=True)
    fake_commands(monkeypatch)
    fake_run, calls = subprocess.run, []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(list(map(str, cmd))) or fake_run(cmd, **kw))
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 1
    assert not any("update_kit.py" in arg for args in calls for arg in args)
    assert "\n## Kit update\n\nNone.\n" in (owner / "notes" / f"daily-{TODAY}.md").read_text()
