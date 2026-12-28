"""The scheduled and on-demand production paths use only temporary hubs."""

import json
import os
import plistlib
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from test_kit_map import STEPS, TOKEN, milestone, tables, use_tools, write_kit
from test_new_hub import runner_hubs
from test_review_grade import deadline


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
    notes.mkdir()
    for day in range(1, 10):
        (notes / f"daily-2001-01-{day:02}.md").touch()
    (notes / "daily-owner.md").touch()
    calls = []
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args:
            return real_run(cmd, **kw)
        calls.append((args, Path(kw["cwd"])))
        out, rc = "", 0
        if args[:3] == ["gh", "issue", "list"]:
            out = json.dumps([dict(number=40, title="Boundaries", labels=[{"name": "from:project"}])])
        elif args[:3] == ["gh", "pr", "list"]:
            assert args[args.index("--state") + 1] == "merged" and any("merged:>=" in a for a in args)
            out = json.dumps([dict(number=140, title="Earlier run", url="https://example.org/pull/140")])
        elif "new_hub.py" in Path(args[1]).name and str(project) in args:
            rc, out = 1, "FAIL project protection"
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
    assert "pull" in calls[0][0] and calls[0][1] == kit
    scripts = [(Path(cmd[1]).name, cmd) for cmd, _ in calls if cmd[0] == sys.executable]
    assert [s for s, _ in scripts] == ["cleanup_worktrees.py", "new_hub.py"] * 2 + ["autopilot.py", "kit_map.py"]
    cleanups = [cmd for name, cmd in scripts if name == "cleanup_worktrees.py"]
    assert [cmd[cmd.index("--hub") + 1] for cmd in cleanups] == [str(owner), str(project)]
    assert "--report-only" not in cleanups[0] and "--report-only" in cleanups[1]
    assert scripts[-2][1][2:] == ["--repo", str(kit)] and scripts[-1][1][2:] == ["--all"]
    report = (notes / f"daily-{date.today()}.md").read_text()
    for value in ("from:project", "#40", "Boundaries", "Earlier run", "#140", "review failed", "FAIL project protection", "KiB"):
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
    report = (owner / "notes" / f"daily-{date.today()}.md").read_text()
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
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args:
            return real_run(cmd, **kw)
        out = "[]" if args[0] == "gh" else "12\tworktrees" if args[0] == "du" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == (project_logs in UNAVAILABLE)
    report = (owner / "notes" / f"daily-{date.today()}.md").read_text()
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
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args:
            return real_run(cmd, **kw)
        out = "[]" if args[0] == "gh" else "12\tworktrees" if args[0] == "du" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == 0
    report = (owner / "notes" / f"daily-{date.today()}.md").read_text()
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
    report = (owner / "notes" / f"daily-{date.today()}.md").read_text()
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
    real_run = subprocess.run

    def run(cmd, **kw):
        args = list(map(str, cmd))
        if args[0] == "git" and "pull" not in args or args[1].endswith("kit_map.py"):
            return real_run(cmd, **kw)
        out = "[]" if args[0] == "gh" else "12\tworktrees" if args[0] == "du" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(owner)
    assert daily.main(["--hub", str(owner)]) == bool(fault)
    report = (owner / "notes" / f"daily-{date.today()}.md").read_text()
    title, first, *rest = report.split("\n## ")
    assert title == f"# Production run {date.today()}\n" and first.startswith("Kit map\n\n")
    assert [section.split("\n", 1)[0] for section in rest] == [
        "Open kit issues by label", "Merges", "Review value", "Check failures", "Worktree cleanup",
        "Worktree disk usage"]
    failures = rest[3].split("\n\n", 1)[1].strip()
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
