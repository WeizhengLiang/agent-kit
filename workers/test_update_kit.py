"""The update runs as a user runs it: from a kit checkout with a remote, on synthetic projects in a synthetic home."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import kit_map
import new_hub
import run_workers
import setup_claude_home
import setup_codex_home
from test_new_hub import (CODEX_RULES, OWNER_HOOKS, calls, kit, offline, open_items_entry, remove_codex_items,  # noqa: F401
                          repo_state, run, small_map_line)
from test_setup_codex_home import ready_worker_home  # noqa: F401 (a fixture)

SOURCE = Path(__file__).resolve().parents[1]
DAY = "2026-12-20T12:00:00+0000"


def git(folder, *args, day=DAY):
    env = os.environ | {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                        for key, value in (("NAME", "kit"), ("EMAIL", "kit@localhost"), ("DATE", day))}
    return subprocess.run(["git", "-C", str(folder), *args], env=env, check=True, capture_output=True, text=True).stdout


class Machine:
    """A kit checkout on main with its remote, and the projects that new_hub.py registered."""

    def __init__(self, folder, kit):
        self.folder, self.kit, self.registry = folder, kit, kit.parent / "hubs.toml"
        self.remote, self.work = folder / "kit remote.git", folder / "kit work"
        git(folder, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(kit, "symbolic-ref", "HEAD", "refs/heads/main")
        git(kit, "remote", "set-url", "origin", str(self.remote))
        (kit / ".gitignore").write_text("__pycache__/\n")
        git(kit, "add", "-A")
        git(kit, "commit", "-qm", "First kit (#1)")
        git(kit, "push", "-q", "origin", "main")
        git(folder, "clone", "-q", str(self.remote), str(self.work))
        self.processes()

    def processes(self, *commands):
        """What the fake ps lists. Without a list it fails, as in a sandbox."""
        listed = "".join(f"{100 + i} 1 {command}\n" for i, command in enumerate(commands))
        (self.folder / "ps").write_text(f"#!/bin/sh\ncat <<'END'\n{listed}END\n")
        (self.folder / "ps").chmod(0o755)

    def project(self, name):
        hub = self.folder / f"{name} project"
        assert run(hub, "--repo", f"team/{name}") == 0
        return hub

    def merge(self, title, day=DAY, **files):
        """Merge a PR on GitHub. A file without content goes."""
        for path, content in files.items():
            path = self.work / path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink() if content is None else path.write_text(content)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", title, "--allow-empty", day=day)
        git(self.work, "push", "-q", "origin", "main")

    def head(self):
        return git(self.kit, "rev-parse", "HEAD").strip()

    def update(self):
        done = subprocess.run([sys.executable, str(self.kit / "workers/update_kit.py")], cwd=self.folder,
                              capture_output=True, text=True)
        assert done.stderr == ""
        return done.returncode, done.stdout.splitlines()


def install_guard(home, text=None):
    """The command guard of a worker Codex home, by default the kit's."""
    (home / "rules").mkdir(exist_ok=True)
    (home / "rules/codex-guard.rules").write_text(text or (SOURCE / "hooks/codex-guard.rules").read_text())


@pytest.fixture
def machine(offline, tmp_path, kit, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("TZ", "UTC")
    install_guard(setup_codex_home.worker_home())
    return Machine(tmp_path, kit)


def files(*folders):
    """Each file and link with its content and the time of its last change."""
    return {path: (path.lstat().st_mtime_ns, os.readlink(path) if path.is_symlink() else path.read_bytes())
            for folder in folders for path in folder.rglob("*")
            if (path.is_symlink() or path.is_file()) and ".git" not in path.parts}


def settings(hub):
    return json.loads((hub / ".claude/settings.json").read_text())


def change(hub, **values):
    """Set keys of a project's settings. A key without a value goes."""
    data = settings(hub) | values
    (hub / ".claude/settings.json").write_text(json.dumps({key: v for key, v in data.items() if v is not None}, indent=2))


def links(hub, folder=".claude/skills"):
    return {link.name: link.readlink() for link in (hub / folder).iterdir()}


# Items 1.4, 1.5, 3 and 4: the projects


def test_three_projects_get_one_line_each(machine):
    """The proof of issue #202: one project is up to date, one misses the hook and the map, and one is gone."""
    current, old, gone = map(machine.project, ("current", "old", "gone"))
    change(old, hooks=None, statusLine=None)
    shutil.rmtree(gone)
    before = files(current)
    status, lines = machine.update()
    print(*lines, sep="\n")
    assert (status, lines) == (3, [
        f"Kit: already up to date at {machine.head()[:7]} (2026-12-20)",
        "Projects:",
        f"  {current}: already up to date",
        f"  {gone}: needs you: its folder is gone. If you deleted the project, remove its path from "
        f"{machine.registry}",
        f"  {old}: updated",
        f"Restart the Claude sessions of: {old}"])
    assert files(current) == before
    assert settings(old)["hooks"] == {"UserPromptSubmit": [open_items_entry(old)]}
    assert settings(old)["statusLine"] == small_map_line(old)

    # The line of the project that is gone stays, and the last line is only about the Claude sessions.
    status, again = machine.update()
    assert (status, again) == (3, [*lines[:4], f"  {old}: already up to date", "Nothing to do"])

    # The registry is the list that the line names. Then the rules for the project that is gone go too.
    machine.registry.write_text("hubs = " + json.dumps([str(current), str(old)]))
    status, lines = machine.update()
    assert status == 0 and lines[2:4] == [f"  {current}: updated", f"  {old}: updated"]
    assert str(gone) not in (current / ".claude/settings.json").read_text()
    before = files(current, old)
    status, lines = machine.update()
    assert status == 0 and lines[2:] == [f"  {current}: already up to date", f"  {old}: already up to date", "Nothing to do"]
    assert files(current, old) == before


def test_the_update_adds_each_part_that_needs_no_decision(machine):
    hub = machine.project("site")
    complete, linked, codex = settings(hub), links(hub), links(hub, ".agents/skills")

    def drop_link(folder):
        (hub / folder / "kit-map").unlink()

    def add_retired(folder):
        (hub / folder / "coord-start").symlink_to(machine.kit / "skills/coord-start")
        (hub / folder / "old-skill").symlink_to(machine.kit / "skills/old-skill")

    restart = f"Restart the Claude sessions of: {hub}"
    # Only Codex reads .agents/skills, so a repair there needs no restart of a Claude session.
    faults = [(lambda: drop_link(".claude/skills"), restart), (lambda: drop_link(".agents/skills"), "Nothing to do"),
              (lambda: add_retired(".claude/skills"), restart), (lambda: add_retired(".agents/skills"), "Nothing to do"),
              (lambda: change(hub, hooks=None), restart), (lambda: change(hub, statusLine=None), restart),
              (lambda: change(hub, permissions={"deny": []}), restart),
              (lambda: (hub / ".claude/settings.json").unlink(), restart),
              (lambda: shutil.rmtree(hub / ".claude"), restart),
              (lambda: (drop_link(".claude/skills"), drop_link(".agents/skills")), restart)]
    for number, (spoil, last) in enumerate(faults):
        spoil()
        status, lines = machine.update()
        assert (status, lines[2:]) == (0, [f"  {hub}: updated", last]), number
        assert (settings(hub), links(hub), links(hub, ".agents/skills")) == (complete, linked, codex), number


def test_the_user_keeps_their_own_text_settings_links_and_status_line(machine):
    hub = machine.project("site")
    own = {"type": "command", "command": f"date; {map_command(machine, hub)}"}
    change(hub, statusLine=own, hooks=OWNER_HOOKS, theme="dark")
    data = settings(hub)
    (hub / ".claude/settings.json").write_text(json.dumps(data, indent=7))  # the user's own layout
    (hub / "CLAUDE.md").write_text("# site coordinator\n\nRepositories: `team/other`\nKit checkout: `mine`\n")
    shutil.rmtree(hub / "notes")  # a new folder would replace the notes in the next backup
    (hub / ".claude/skills/mine").symlink_to(hub / "gone")
    (hub / CODEX_RULES).write_text("mine")
    before = files(hub)
    status, lines = machine.update()
    after = files(hub)
    assert status == 0 and lines[2] == f"  {hub}: updated"
    assert settings(hub) == data | {"hooks": OWNER_HOOKS | {
        "UserPromptSubmit": [*OWNER_HOOKS["UserPromptSubmit"], open_items_entry(hub)]}}
    assert {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)} == {
        hub / ".claude/settings.json"}
    (hub / ".claude/settings.json").write_text(json.dumps(settings(hub), indent=7))
    before = files(hub)
    status, lines = machine.update()
    assert status == 0 and lines[2] == f"  {hub}: already up to date" and lines[-1] == "Nothing to do"
    assert files(hub) == before


def map_command(machine, hub):
    return f"python3 {machine.kit}/workers/kit_map.py --tail --hub '{hub}'"


def decided(lines):
    """The lines about what only the user can decide."""
    return lines[lines.index("Only you can decide:") + 1:-1] if "Only you can decide:" in lines else []


def commands(line):
    return line.split(", run: ")[1].split(". It keeps a different one. To replace that one too, first run: ")


def test_the_codex_command_rules_wait_for_the_user_with_the_exact_command(machine):
    hub = machine.project("site")
    remove_codex_items(hub)
    status, lines = machine.update()
    assert status == 0 and lines[2] == f"  {hub}: already up to date" and lines[-1] == "Nothing to do"
    assert not any((hub / name).exists() for name in ("AGENTS.md", ".agents", ".codex"))
    line, = decided(lines)
    assert line.startswith(f"  {hub}: Codex in this hub: missing: AGENTS.md, ")
    adopt, = commands(line)
    subprocess.run(["sh", "-c", adopt], check=True, capture_output=True)
    assert decided(machine.update()[1]) == [] and (hub / CODEX_RULES).is_file()

    rules = (hub / CODEX_RULES).read_bytes()
    (hub / CODEX_RULES).write_text("mine")
    line, = decided(machine.update()[1])
    assert f"different: {CODEX_RULES}. " in line and (hub / CODEX_RULES).read_text() == "mine"
    adopt, move = commands(line)
    subprocess.run(["sh", "-c", f"{move} && {adopt}"], check=True, capture_output=True)
    assert (hub / CODEX_RULES).read_bytes() == rules and decided(machine.update()[1]) == []


def test_the_command_for_the_users_own_codex_items_keeps_each_of_them(machine):
    """A user's own skill can be a folder. The command makes room for the kit's items, and it deletes nothing."""
    hub = machine.project("site")
    skill = hub / ".agents/skills/kit-map"
    for number in (1, 2):  # the second run must not write over what the first one kept
        skill.unlink()
        skill.mkdir()
        (skill / "SKILL.md").write_text(f"my skill {number}")
        (hub / "AGENTS.md").unlink()
        (hub / "AGENTS.md").write_text(f"my guide {number}")
        status, lines = machine.update()
        line, = decided(lines)
        assert status == 3 and "different: AGENTS.md. " in line  # the skill is no choice, so it has the project's line
        adopt, move = commands(line)
        for command in (own_item_command(lines[2]), f"{move} && {adopt}"):
            subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        assert skill.samefile(machine.kit / "skills/kit-map") and (hub / "AGENTS.md").samefile(hub / "CLAUDE.md")
        status, lines = machine.update()
        assert status == 0 and decided(lines) == []
    for name, kept in (("AGENTS.md", "my guide"), ("kit-map/SKILL.md", "my skill")):
        assert sorted(path.read_text() for path in hub.glob(f"replaced-*/{name}")) == [f"{kept} 1", f"{kept} 2"]


def own_item_command(line):
    return line.split(". To replace your own item, first run: ")[1]


def own_skill(hub, folder):
    """The user's own skill in the place of a kit skill."""
    skill = hub / folder / "kit-map"
    skill.unlink()
    skill.mkdir()
    (skill / "SKILL.md").write_text("mine")
    return skill


@pytest.mark.parametrize("rules", ["kit", "own", "none"])
def test_an_own_skill_in_the_place_of_a_codex_skill_needs_the_user(machine, rules):
    """Where Codex is used, its skill links need no decision, so one that is missing is no choice. The command rules
    stay one, and the command for the skill does not touch them."""
    hub = machine.project("site")
    skill = own_skill(hub, ".agents/skills")
    if rules == "own":
        (hub / CODEX_RULES).write_text("mine")
    elif rules == "none":
        shutil.rmtree(hub / ".codex")
    before = files(hub)
    status, lines = machine.update()
    assert status == 3 and files(hub) == before
    assert lines[2].startswith(f"  {hub}: needs you: skill kit-map for Codex: expected a symlink to "
                               f"{machine.kit / 'skills/kit-map'}. To replace your own item, first run: ")
    assert "--adopt" not in lines[2] and lines[-1] == "Nothing to do"
    choices = {"kit": [], "own": [f"different: {CODEX_RULES}. "], "none": [f"missing: {CODEX_RULES}. "]}[rules]
    assert len(decided(lines)) == len(choices) and all(map(str.__contains__, decided(lines), choices))

    subprocess.run(["sh", "-c", own_item_command(lines[2])], check=True, capture_output=True)
    status, lines = machine.update()
    assert status == 0 and lines[2] == f"  {hub}: updated" and skill.samefile(machine.kit / "skills/kit-map")
    assert len(decided(lines)) == len(choices)
    assert (hub / CODEX_RULES).read_text() == "mine" if rules == "own" else (hub / CODEX_RULES).exists() == (rules == "kit")
    kept, = hub.glob("replaced-*/kit-map/SKILL.md")
    assert kept.read_text() == "mine"


@pytest.mark.parametrize("lost", [".agents", ".agents/skills"])
def test_a_codex_hub_that_lost_its_skill_folder_gets_the_links_again(machine, lost):
    hub = machine.project("site")
    linked, rules = links(hub, ".agents/skills"), (hub / CODEX_RULES).read_bytes()
    shutil.rmtree(hub / lost)
    status, lines = machine.update()
    assert (status, lines[2:]) == (0, [f"  {hub}: updated", "Nothing to do"])
    assert links(hub, ".agents/skills") == linked and (hub / CODEX_RULES).read_bytes() == rules


def test_the_command_for_the_kit_owners_hub_is_exact_too(machine, capsys):
    owner = machine.kit.parent
    git(machine.kit, "remote", "set-url", "origin", "https://github.com/team/agent-kit")
    assert run(owner, "--kit-owner", "--adopt", "--repo", "team/agent-kit") == 0
    shutil.rmtree(owner / ".codex")
    capsys.readouterr()
    run(owner, "--check")
    line, = [line for line in capsys.readouterr().out.splitlines() if line.startswith("WARN Codex")]
    subprocess.run(["sh", "-c", commands(line)[0]], check=True, capture_output=True)
    assert (owner / CODEX_RULES).is_file()


def test_a_users_own_status_line_needs_the_user_until_it_shows_the_map(machine):
    """The update keeps the user's command and names the one to add. With that one in it, the project is complete."""
    hub = machine.project("site")
    change(hub, statusLine={"type": "command", "command": "date"})
    before = files(hub)
    status, lines = machine.update()
    wanted, command = lines[2].split("add this command to it: ")
    assert status == 3 and wanted.startswith(f"  {hub}: needs you: small kit map ") and lines[3:] == ["Nothing to do"]
    assert str(hub / ".claude/settings.json") in wanted and command == map_command(machine, hub)
    assert files(hub) == before
    change(hub, statusLine={"type": "command", "command": f"date; {command}"})
    shown = subprocess.run(["sh", "-c", settings(hub)["statusLine"]["command"]], capture_output=True, text=True)
    assert shown.stdout.splitlines()[1].startswith("Kit map · ")
    before = files(hub)
    status, lines = machine.update()
    assert (status, lines[2:]) == (0, [f"  {hub}: already up to date", "Nothing to do"]) and files(hub) == before


def test_each_missing_part_is_still_named_beside_another_problem(machine):
    """A project has one line for the one thing to do. The parts then stand with what only the user can decide."""
    hub = machine.project("site")
    change(hub, statusLine={"type": "command", "command": "date"})
    own_skill(hub, ".claude/skills")
    own_skill(hub, ".agents/skills")
    repo_state(hub, protection=None)
    status, lines = machine.update()
    assert status == 3 and lines[2].startswith(f"  {hub}: needs you: team/site main protection ")
    status_line, claude, codex = decided(lines)
    assert status_line.startswith(f"  {hub}: small kit map ") and status_line.endswith(map_command(machine, hub))
    assert claude.startswith(f"  {hub}: skill kit-map: ") and " mv .claude/skills/kit-map " in claude
    assert codex.startswith(f"  {hub}: skill kit-map for Codex: ") and " mv .agents/skills/kit-map " in codex


@pytest.mark.parametrize(("content", "problem"), [("{", "Expecting property name"), ('{"hooks": 3}', "invalid hooks"),
                                                  ('{"permissions": {"deny": 3}}', "invalid deny rule list")])
def test_a_project_that_cannot_get_its_parts_stops_the_update(machine, content, problem):
    bad, good = machine.project("bad"), machine.project("good")
    if content.startswith('{"hooks"'):  # so that only the hook fails, and the update changes nothing before it
        content = json.dumps(settings(bad) | json.loads(content))
    (bad / ".claude/settings.json").write_text(content)
    change(good, hooks=None)
    before = files(good)
    status, lines = machine.update()
    assert status == 3 and lines[2].startswith(f"  {bad}: needs you: ") and problem in lines[2]
    assert lines[3:] == [f"  {good}: needs you: fix {bad} first, then run the update again",
                         "Nothing to do"]
    assert files(good) == before


def test_after_a_failed_write_no_later_project_changes_and_none_is_checked(machine):
    """Only a missing folder does not stop the others. Each project still has its line."""
    first, same, gone, locked, last = map(machine.project, ("a", "aa", "b", "c", "d"))
    shutil.rmtree(gone)
    for hub in (first, locked, last):
        change(hub, hooks=None)
    (locked / ".claude/skills/kit-map").unlink()  # the update adds this link before the write that fails
    before, count = files(same, last), len(calls(first))
    (locked / ".claude").chmod(0o500)
    status, lines = machine.update()
    (locked / ".claude").chmod(0o755)
    assert status == 3 and [line.split(": ", 1)[0].strip() for line in lines[2:-1]] == [
        str(hub) for hub in (first, same, gone, locked, last)]
    assert lines[2] == f"  {first}: updated" and ": needs you: its folder is gone. " in lines[4]
    assert ": needs you: " in lines[5] and "Permission denied" in lines[5]
    assert {line.split(": ", 1)[1] for line in (lines[3], lines[6])} == {
        f"needs you: fix {locked} first, then run the update again"}
    assert lines[-1] == f"Restart the Claude sessions of: {first}, {locked}"
    assert files(same, last) == before and calls(first)[count:] == []  # each check of a project asks GitHub

    status, lines = machine.update()  # with the folder open again
    assert lines[5:] == [f"  {locked}: updated", f"  {last}: updated",
                         f"Restart the Claude sessions of: {locked}, {last}"]


def test_a_problem_of_the_check_is_the_one_thing_that_the_user_must_do(machine):
    hub = machine.project("site")
    repo_state(hub, protection=None, labels=[])
    status, lines = machine.update()
    assert status == 3 and len(lines) == 4
    assert lines[2].startswith(f"  {hub}: needs you: team/site main protection (ci, strict): missing strict protection")
    assert "Owner command: gh api --method PUT repos/team/site/branches/main/protection" in lines[2]
    assert lines[3] == "Nothing to do"


def test_a_users_own_skill_in_the_place_of_a_kit_skill_stays_and_is_named(machine):
    hub = machine.project("site")
    (hub / ".claude/skills/kit-map").unlink()
    (hub / ".claude/skills/kit-map").mkdir()
    (hub / ".claude/skills/kit-map/SKILL.md").write_text("mine")
    status, lines = machine.update()
    wanted, move = lines[2].split(". To replace your own item, first run: ")
    assert status == 3 and wanted == (f"  {hub}: needs you: skill kit-map: expected a symlink to "
                                      f"{machine.kit / 'skills/kit-map'}")
    assert (hub / ".claude/skills/kit-map/SKILL.md").read_text() == "mine"
    subprocess.run(["sh", "-c", move], check=True, capture_output=True)
    assert machine.update()[0] == 0 and (hub / ".claude/skills/kit-map").samefile(machine.kit / "skills/kit-map")
    kept, = hub.glob("replaced-*/kit-map/SKILL.md")
    assert kept.read_text() == "mine"


def test_a_project_of_another_kit_gets_nothing_from_this_one(machine):
    hub = machine.project("site")
    config = hub / "hub.toml"
    config.write_text(config.read_text().replace(str(machine.kit), "/another/kit"))
    change(hub, hooks=None)
    before = files(hub)
    status, lines = machine.update()
    assert status == 3 and lines[2] == f"  {hub}: needs you: its hub.toml names another kit, /another/kit"
    assert files(hub) == before


def test_no_link_is_written_outside_the_project(machine, tmp_path):
    hub = machine.project("site")
    outside = tmp_path / "my skills"
    shutil.rmtree(hub / ".claude/skills")
    outside.mkdir()
    (hub / ".claude/skills").symlink_to(outside)
    status, lines = machine.update()
    assert status == 3 and "points outside the hub" in lines[2] and list(outside.iterdir()) == []


# Items 1.1 and 1.2: what stops the update

UNNAMED = "a project that its command does not name"


def python(script, *args):
    return " ".join(["/opt/Python.app/Contents/MacOS/Python", str(script), *map(str, args)])


def waits(*work):
    """What an update prints, with its exit status, while this work runs."""
    return 1, ["The update changed nothing: kit work runs now.", *work,
               "Nothing is broken. Type /kit-update again when this work has ended."]


@pytest.mark.parametrize(("work", "named", "what"), [
    (lambda kit, hub: f"claude -p --verbose --name {hub}/site-wt/12-add-users", True, "1 worker"),
    (lambda kit, hub: f"codex exec --json -C {hub}/site-wt/12-add-users -o {hub}/site-wt/logs/12.result.md -",
     True, "1 worker"),
    (lambda kit, hub: python(kit / "workers/autopilot.py", "--repo", hub / "site", "--hours", 3), True, "autopilot"),
    (lambda kit, hub: python(kit / "workers/run_workers.py", "--repo", hub / "site", 12), True, "the worker launcher"),
    (lambda kit, hub: python(kit / "workers/merge_pr.py", "--repo", "Team/Site", "--pr", 7), True, "a merge"),
    (lambda kit, hub: python(kit / "workers/review_eval.py", "--repo", hub / "site", "--reviewer", "claude"),
     True, "a test of the reviewer"),
    (lambda kit, hub: python(kit / "workers/review_grade.py", "--logs", hub / "site-wt/logs", "list"),
     True, "the review grades"),
    (lambda kit, hub: python(kit / "workers/new_hub.py", "--hub", hub, "--repo", "team/site", "--adopt"),
     True, "the project setup"),
    (lambda kit, hub: python(kit / "workers/cleanup_worktrees.py", "--hub", hub), True, "the worktree cleanup"),
    (lambda kit, hub: python(kit / "workers/autopilot.py", "--repo", "site"), False, "autopilot"),
    (lambda kit, hub: python(kit / "workers/review_grade.py", "--logs", "site-wt/logs", "list"),
     False, "the review grades"),
    (lambda kit, hub: python(kit / "workers/cleanup_worktrees.py"), False, "the worktree cleanup"),
])
def test_running_work_of_any_project_changes_nothing(machine, work, named, what):
    other, hub = machine.project("other"), machine.project("site")
    change(other, hooks=None)
    shutil.rmtree(machine.project("gone"))
    machine.merge("Newer kit (#2)")
    machine.processes("/sbin/launchd", work(machine.kit, hub))
    before = files(other, hub, machine.kit), machine.head()
    assert machine.update() == waits(f"{hub.name if named else UNNAMED}: {what}")
    assert (files(other, hub, machine.kit), machine.head()) == before
    machine.processes("/sbin/launchd")
    assert machine.update()[0] == 3 and machine.head() != before[1]


@pytest.mark.parametrize(("script", "options", "named"), [
    ("update_kit", (), "every project: another update"),
    ("update_kit", ("--pulled-from", "3dc89ac"), "every project: another update"),
    ("setup_claude_home", (), "every project: the setup of a worker home"),
    ("setup_codex_home", (), "every project: the setup of a worker home"),
    ("setup_codex_home", ("--stack", "/synthetic/stack.toml"), "every project: the setup of a worker home"),
    ("daily", ("--hub", "/synthetic/production"), "production: the daily job")])
def test_work_on_what_the_projects_share_changes_nothing(machine, script, options, named):
    """An update prepares the homes before it takes the registry's lock, and a daily job works between its scripts. The
    setup of a worker home has no lock, and its command needs no option."""
    hub = machine.project("site")
    change(hub, hooks=None)
    machine.merge("Newer kit (#2)")
    machine.processes(python(machine.kit / f"workers/{script}.py", *options))
    before = files(hub, machine.kit), machine.head()
    assert machine.update() == waits(named)
    assert (files(hub, machine.kit), machine.head()) == before


@pytest.mark.parametrize("folder", [".", "production", "../production", "=production"])
def test_a_daily_job_with_a_relative_hub_is_named(machine, folder):
    """ps does not show the folder that the job started in. Only the hub that owns the kit can run the job."""
    hub, owner = machine.project("site"), machine.kit.parent
    job = python(machine.kit / "workers/daily.py", "--hub" + folder if folder[0] == "=" else f"--hub {folder}")
    machine.processes(job)
    assert machine.update() == waits(f"{UNNAMED}: the daily job")  # there is no owner hub

    git(machine.kit, "remote", "set-url", "origin", "https://github.com/team/agent-kit")
    assert run(owner, "--kit-owner", "--adopt", "--repo", "team/agent-kit") == 0
    git(machine.kit, "remote", "set-url", "origin", str(machine.remote))
    change(hub, hooks=None)
    machine.merge("Newer kit (#2)")
    before = files(hub, owner), machine.head()
    assert machine.update() == waits(f"{owner.name}: the daily job")
    machine.processes(job, python("cleanup_worktrees.py", "--hub", hub))
    assert machine.update() == waits(f"{owner.name}: the daily job", f"{hub.name}: the worktree cleanup")
    machine.processes(python("daily.py", "--hub", "/another/production"))  # the job of another kit
    assert machine.update() == waits("/another/production: the daily job")  # this machine has a production too
    assert (files(hub, owner), machine.head()) == before


def test_an_update_does_not_wait_for_itself_or_for_what_started_it(machine):
    """uv and the daily job wait for the update, and their command lines name a kit script too. An autopilot does not."""
    hub = machine.project("site")
    update, job = machine.kit / "workers/update_kit.py", (machine.kit / "workers/daily.py", "--hub", "/production")
    own = [f"$PPID 53 {python(update)}", f"53 52 uv run python {update}", f"52 51 {python(*job)}",
           f"51 50 uv run {python(*job)}"]  # the update started ps, so it is the parent of the fake one

    def update_beside(*rows):
        (machine.folder / "ps").write_text("#!/bin/sh\ncat <<END\n" + "\n".join([*own, *rows, "END", ""]))
        return machine.update()
    assert update_beside("50 1 /sbin/launchd")[0] == 0
    for row, line in ((f"60 1 {python(update)}", "every project: another update"),
                      (f"60 1 {python(*job)}", "production: the daily job"),
                      (f"50 1 {python('autopilot.py', '--repo', hub / 'site')}", f"{hub.name}: autopilot")):
        assert update_beside(row) == waits(line)


@pytest.mark.parametrize("command", ["/usr/bin/python3 /srv/reports/daily.py", "vim workers/update_kit.py",
                                     "/bin/zsh -c python3 /kit/workers/update_kit.py"])
def test_a_process_that_is_no_kit_work_does_not_stop_the_update(machine, command):
    machine.project("site")
    machine.processes(command)
    assert machine.update()[0] == 0


@pytest.mark.parametrize("options", [("--repo", "team/new", "--create-repo"), ()])
def test_the_installation_of_a_new_project_stops_the_update_and_is_named(machine, options):
    """The project is not registered yet, so only the command names it. ps does not show where a path with a space ends,
    so such a path names the project once the folder exists."""
    hub, new = machine.project("site"), machine.folder / "new project"
    change(hub, hooks=None)
    machine.merge("Newer kit (#2)")
    machine.processes(python(machine.kit / "workers/new_hub.py", "--hub", new, *options))
    before = files(hub, machine.kit), machine.head()
    assert machine.update() == waits(f"{UNNAMED}: the project setup")
    new.mkdir()
    assert machine.update() == waits(f"{new.name}: the project setup")
    assert (files(hub, machine.kit), machine.head()) == before


def test_a_project_that_is_installed_during_the_update_counts_too(machine):
    """An installation can begin after the look at running work. A list from before it would remove its deny rules."""
    hub, late = machine.project("site"), machine.folder / "late project"
    claude, ready = machine.folder / "claude", machine.folder / "ready-claude"
    claude.rename(ready)  # the check of the worker homes calls it, before the update takes the registry's lock
    install = shlex.join([sys.executable, str(machine.kit / "workers/new_hub.py"), "--hub", str(late), "--repo",
                          "team/late"])
    claude.write_text(f"#!/bin/sh\n[ -d {shlex.quote(str(late))} ] || {install} >&2 || exit\n"
                      f'exec {shlex.quote(str(ready))} "$@"\n')
    claude.chmod(0o755)
    status, lines = machine.update()
    assert status == 0 and lines[2:] == [f"  {late}: already up to date", f"  {hub}: already up to date", "Nothing to do"]
    assert f"Edit(/{late}/**)" in settings(hub)["permissions"]["deny"]


def test_similar_names_and_a_credential_stay_out_of_the_line(machine):
    """Issue #238, item 4: the message shows a project's name and what runs, and no other part of a command line."""
    machine.project("site")
    hub, secret = machine.project("site-2"), ("--token", "synthetic-token")
    machine.processes(python("autopilot.py", "--repo", hub / "site-2", *secret),
                      python("merge_pr.py", "--repo", "team/site-2", "--pr", 7),
                      python(machine.kit / "workers/new_hub.py", "--hub", "/synthetic/new", *secret),
                      python(machine.kit / "workers/update_kit.py", *secret), python("review_grade.py", *secret),
                      f"claude -p {' '.join(secret)} --name {hub}/site-2-wt/12-add-users {' '.join(secret)}")
    assert machine.update() == waits("every project: another update", f"{hub.name}: autopilot, a merge, 1 worker",
                                     "new: the project setup", f"{UNNAMED}: the review grades")


def test_each_project_with_work_has_one_line(machine):
    """Issue #238, item 3. The autopilot, its item and a Codex worker's two processes are one autopilot and one worker."""
    busy, other = machine.project("busy"), machine.project("other")
    machine.project("quiet")
    autopilot = machine.kit / "workers/autopilot.py"
    codex = "codex exec --json -C {0}/busy-wt/12-add-users -o {0}/busy-wt/logs/12.result.md -".format(busy)
    machine.processes(python(autopilot, "--repo", busy / "busy"),
                      python(autopilot, "--work-item", busy / "busy-wt/logs/item-ab12"),
                      f"node /opt/bin/{codex}", f"/opt/vendor/{codex}")
    status, lines = machine.update()
    print(*lines, sep="\n")
    assert (status, lines) == waits("busy project: autopilot, 1 worker")

    machine.processes(python(autopilot, "--repo", busy / "busy"), f"/opt/vendor/{codex}",
                      *(f"claude -p --name {other}/other-wt/{n}-menu" for n in (3, 4)),
                      f"claude -p --name {busy}/busy-wt/13-menu")
    assert machine.update() == waits("busy project: autopilot, 2 workers", "other project: 2 workers")


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_the_worker_of_a_fix_round_counts(machine, monkeypatch, engine):
    """Issue #238, item 3. autopilot_fix.py starts it with the launcher's command, in the folder of the item."""
    monkeypatch.setattr(setup_codex_home, "run_model", lambda: "gpt-test")
    hub, autopilot = machine.project("production"), machine.kit / "workers/autopilot.py"
    item = hub / "production-wt/logs/item-d32_azgd"
    fix = " ".join(run_workers.ENGINES[engine].command(item / "worktree", item / "fix.md", "/synthetic/uv cache"))
    machine.processes(python(autopilot, "--repo", hub / "production"), python(autopilot, "--work-item", item), fix)
    status, lines = machine.update()
    print(*lines, sep="\n")
    assert (status, lines) == waits(f"{hub.name}: autopilot, 1 worker")
    machine.processes(fix, f"claude -p --name {hub}/production-wt/12-add-users")  # it can outlive its autopilot
    assert machine.update() == waits(f"{hub.name}: 2 workers")


@pytest.mark.parametrize(("script", "options", "line"), [
    ("review_grade", "--logs {hub}/site-wt/logs escape --pr 7 --text {text}", "site project: the review grades"),
    ("review_grade", "--logs {hub}/site-wt/logs escape --pr 7 --text={text}", "site project: the review grades"),
    ("review_grade", "--logs {hub}/site-wt/logs grade pr7.json#f1 wrong --why {text}", "site project: the review grades"),
    ("review_grade", "--logs site-wt/logs escape --pr 7 --text {text}", f"{UNNAMED}: the review grades"),
    ("merge_pr", "--repo team/site --pr 7 --check {check}", "site project: a merge"),
    ("new_hub", "--hub /synthetic/new --repo team/new --required-check {check}", "new: the project setup"),
    ("new_hub", "--repo team/new --adopt --hub=/synthetic/new --required-check={check}", "new: the project setup"),
    ("new_hub", "--required-check {check} --repo team/new --hub /synthetic/new", f"{UNNAMED}: the project setup"),
    ("new_hub", "--hub ../new --repo team/new --required-check {check}", f"{UNNAMED}: the project setup")])
def test_the_text_of_an_option_names_no_project(machine, script, options, line):
    """Issue #238, item 4. A text can hold a --hub, a credential and the name of a project where nothing runs."""
    hub, other = machine.project("site"), machine.project("other")
    check = "Repro --hub /synthetic/demo token=synthetic"
    options = options.format(hub=hub, check=check, text=f"{check} in {other} and team/other")
    machine.processes(python(machine.kit / f"workers/{script}.py", options))
    assert machine.update() == waits(line)


@pytest.mark.parametrize("quoted", ["workers/new_hub.py", "python3 workers/new_hub.py",
                                    "/usr/bin/python3 /kit/workers/new_hub.py"])
@pytest.mark.parametrize(("script", "options", "line"), [
    ("review_grade", "--logs {hub}/site-wt/logs escape --pr 7 --text {text}", "site project: the review grades"),
    ("review_grade", "--logs {hub}/site-wt/logs escape --pr 7 --text={text}", "site project: the review grades"),
    ("review_grade", "--logs {hub}/site-wt/logs escape --pr 7 --tex {text}", "site project: the review grades"),
    ("review_grade", "--logs {hub}/site-wt/logs grade a#f1 wrong --why {text}", "site project: the review grades"),
    ("merge_pr", "--repo team/site --pr 7 --check {text}", "site project: a merge"),
    ("new_hub", "--hub /synthetic/new --repo team/new --required-check {text}", "new: the project setup")])
def test_a_script_that_a_text_mentions_does_not_run(machine, script, options, line, quoted):
    """Issue #238, item 4. The script that runs comes first in a command line, and a text comes after it."""
    options = options.format(hub=machine.project("site"), text=f"{quoted} --hub /demo printed token=synthetic")
    for path in (machine.kit / f"workers/{script}.py", f"{script}.py"):
        machine.processes(python(path, options))
        status, lines = machine.update()
        print(*lines, sep="\n")
        assert (status, lines) == waits(line)


@pytest.mark.parametrize("program", ["/usr/bin/python3 /srv/notes.py --message workers/new_hub.py",
                                     "/usr/bin/python3 /srv/notes.py --text /kit/workers/cleanup_worktrees.py",
                                     "claude -p Run python3 workers/new_hub.py"])
@pytest.mark.parametrize("end", ["", " --repo team/new", pytest.param(" long" * 300, id="long")])
def test_the_text_of_another_program_stays_out_of_the_line(machine, program, end):
    """Issue #238, item 4. The update cannot tell that no kit script runs, so it waits and names no project."""
    machine.project("site")
    what = "the project setup" if "new_hub" in program else "the worktree cleanup"
    for space in " \t":
        machine.processes(f"{program} --hub /demo{space}token=synthetic{end}")
        assert machine.update() == waits(f"{UNNAMED}: {what}")


def test_two_projects_with_one_folder_name_show_their_paths(machine):
    (machine.folder / "more").mkdir()
    hub, twin = machine.project("site"), machine.folder / "more/site project"
    twin.mkdir()
    machine.processes(python("cleanup_worktrees.py", "--hub", hub), python("daily.py", "--hub", twin))
    assert machine.update() == waits(f"{hub}: the worktree cleanup", f"{twin}: the daily job")


def test_work_that_names_no_project_has_its_own_line_beside_the_others(machine):
    """A launch from the project's folder does not name it, but its worker does."""
    hub = machine.project("site")
    machine.processes(python(machine.kit / "workers/run_workers.py", "--repo", "site", 12),
                      f"claude -p --name {hub}/site-wt/12-add-users")
    assert machine.update() == waits(f"{hub.name}: 1 worker", f"{UNNAMED}: the worker launcher")


@pytest.fixture
def copy(machine):
    """Another copy of the kit in a temporary folder, as the kit's own tests make it."""
    folder = machine.folder / "pytest-7/agent kit"
    (folder / "workers").mkdir(parents=True)
    for name in ("update_kit", "setup_claude_home", "setup_codex_home"):
        (folder / f"workers/{name}.py").touch()
    return folder


@pytest.mark.parametrize("script", ["update_kit", "setup_claude_home", "setup_codex_home"])
def test_work_on_another_copy_of_the_kit_does_not_stop_the_update(machine, copy, script):
    """Issue #238, item 1. The copy of a test that ended can be gone."""
    hub, name = machine.project("site"), f"workers/{script}.py"
    change(hub, hooks=None)
    machine.processes(python(copy / name), python(f"/private/tmp/pytest-8/kit/{name}"), f"uv run {python(copy / name)}")
    status, lines = machine.update()
    print(*lines, sep="\n")
    assert status == 0 and lines[2] == f"  {hub}: updated"

    machine.processes(python(copy / name), python(machine.kit / name))  # the copy does not hide the real work
    status, lines = machine.update()
    print(*lines, sep="\n")
    what = "another update" if script == "update_kit" else "the setup of a worker home"
    assert (status, lines) == waits(f"every project: {what}")


def test_the_kit_option_names_the_kit_of_an_update(machine, copy):
    """Issue #238, item 2: setup starts the newest update from a temporary copy, for the kit that --kit names."""
    machine.project("site")
    update, own = copy / "workers/update_kit.py", machine.kit / "workers/update_kit.py"
    for command in (python(update, "--kit", machine.kit), python(update, f"--kit={machine.kit}"),
                    python("/gone/workers/update_kit.py", "--kit", machine.kit)):
        machine.processes(command)
        assert machine.update() == waits("every project: another update"), command
    machine.processes(python(own, "--kit", copy), python(update, f"--kit={copy}"))
    assert machine.update()[0] == 0


def test_an_update_waits_when_it_cannot_tell_the_kit_of_a_script(machine, copy):
    """ps shows neither the folder that a script started in nor where an argument with a space ends."""
    machine.project("site")
    link = machine.folder / "link"
    link.symlink_to(machine.kit)
    update = "workers/update_kit.py"
    for command in (python(update), python("update_kit.py"), python(f"../kit/{update}"), python(link / update),
                    python(copy / update, "--kit", "../agent-kit"), python(copy / update, "--kit", link),
                    python("-m", "coverage", "run", machine.kit / update),
                    python("/opt/bin/coverage", "run", machine.kit / update), python("/opt/bin/coverage", "run", update),
                    python("workers/setup_codex_home.py")):
        machine.processes(command)
        what = "another update" if "update_kit" in command else "the setup of a worker home"
        assert machine.update() == waits(f"every project: {what}"), command


@pytest.mark.parametrize("script", ["autopilot", "daily"])
def test_other_work_from_another_copy_still_stops_the_update(machine, copy, script):
    """Its command names the project that it works on, and that project can be a real one."""
    hub = machine.project("site")
    options = ("--repo", hub / "site") if script == "autopilot" else ("--hub", hub)
    machine.processes(python(copy / f"workers/{script}.py", *options))
    assert machine.update() == waits(f"{hub.name}: {'autopilot' if script == 'autopilot' else 'the daily job'}")


@pytest.mark.parametrize("fault", ["ps", "branch", "detached", "diverged", "offline", "registry"])
def test_an_update_that_cannot_start_says_why_and_changes_nothing(machine, fault):
    hub = machine.project("site")
    change(hub, hooks=None)
    machine.merge("Newer kit (#2)")
    if fault == "ps":
        (machine.folder / "ps").write_text("#!/bin/sh\necho 'ps: operation not permitted' >&2\nexit 1\n")
    elif fault == "branch":
        git(machine.kit, "switch", "-q", "-c", "pr-7")
    elif fault == "detached":
        git(machine.kit, "switch", "-q", "--detach")
    elif fault == "diverged":
        git(machine.kit, "commit", "-qm", "Local", "--allow-empty")
    elif fault == "offline":
        machine.remote.rename(machine.folder / "moved")
    else:
        machine.registry.write_text("hubs = 3")
    before = files(hub, machine.kit), machine.head()
    status, (line,) = machine.update()
    reason = {"ps": "ps", "branch": "is on pr-7, expected main", "detached": "is on a detached HEAD, expected main",
              "diverged": "fast-forward", "offline": "kit remote.git", "registry": "needs a hubs array"}[fault]
    assert status == 1 and line.startswith("The update changed nothing: ") and reason in line
    assert (files(hub, machine.kit), machine.head()) == before


# Item 1.3: the worker homes


def test_a_worker_home_that_is_not_ready_stops_the_update_before_the_projects(machine):
    hub = machine.project("site")
    change(hub, hooks=None)
    (machine.kit.parent / "setup.json").write_text('{"engines": "claude,codex"}')
    home = setup_codex_home.worker_home()
    (home / "auth.json").unlink()
    before, count = files(hub), len(calls(hub))
    status, lines = machine.update()
    assert status == 3 and lines[1].startswith("The update stopped at the worker homes: ")
    assert files(hub) == before and calls(hub)[count:] == []  # each check of a project asks GitHub
    assert lines[-3:] == ["Projects:", f"  {hub}: needs you: fix the worker homes first, then run the update again",
                          "Nothing to do"]

    # The next run cannot see that this pull changed a skill, so this run says it.
    text = (machine.work / "skills/kit-map/SKILL.md").read_text()
    machine.merge("Text (#2)", **{"skills/kit-map/SKILL.md": f"{text}More.\n"})
    status, lines = machine.update()
    assert status == 3 and lines[1] == "  Text (#2)" and lines[2].startswith("The update stopped at the worker homes: ")
    assert files(hub) == before and lines[-1] == f"Restart the Claude sessions of: {hub}"


@pytest.fixture
def homes(monkeypatch, tmp_path):
    """Two worker homes that note each call. A home is ready when its name is in the set. Both are in tmp_path."""
    import update_kit
    noted, ready = [], set()

    def home(module, name):
        def check():
            noted.append(f"check {name}")
            if name not in ready:
                raise setup_codex_home.HomeNotReady(f"{name} is not ready")
            return tmp_path

        def prepare(stack):
            noted.append(f"prepare {name}")
            ready.add(name)
        monkeypatch.setattr(module, "require_ready_home", check)
        monkeypatch.setattr(module, "prepare", prepare)
    home(setup_claude_home, "claude")
    home(setup_codex_home, "codex")
    monkeypatch.setattr(update_kit.subprocess, "run", lambda cmd, **kw: noted.append(" ".join(cmd)) or (
        subprocess.CompletedProcess(cmd, 0, "", "")))
    monkeypatch.setattr(update_kit, "needs_codex_home", lambda: True)
    return update_kit, noted, ready


def test_only_a_home_whose_check_asks_for_it_is_prepared_again(homes, ready_worker_home, monkeypatch, tmp_path):  # noqa: F811
    update_kit, noted, ready = homes
    ready |= {"claude", "codex"}
    install_guard(tmp_path)
    update_kit.prepare_homes()
    assert noted == ["check claude", "check codex"]
    ready.clear()
    noted.clear()
    update_kit.prepare_homes()
    assert noted == ["check claude", "prepare claude", "check claude",
                     "check codex", "codex debug models", "prepare codex", "check codex"]
    monkeypatch.setattr(update_kit, "needs_codex_home", lambda: False)
    ready.clear()
    noted.clear()
    update_kit.prepare_homes()
    assert noted == ["check claude", "prepare claude", "check claude"]


@pytest.mark.parametrize("fault", ["changed", "deleted"])
def test_a_codex_home_without_the_kits_command_guard_is_prepared_again(homes, ready_worker_home, tmp_path, fault):  # noqa: F811
    """No launch checks the guard, so the home counts as ready without it."""
    update_kit, noted, ready = homes
    ready |= {"claude", "codex"}
    if fault == "changed":
        install_guard(tmp_path, "# an older guard\n")
    update_kit.prepare_homes()
    assert noted == ["check claude", "check codex", "codex debug models", "prepare codex", "check codex"]


@pytest.mark.parametrize(("script", "reason"), [
    ("echo 'synthetic: login expired' >&2", "synthetic: login expired"),
    ("echo 'synthetic: login expired'", "synthetic: login expired"), (":", "exit 7")])
def test_the_update_shows_why_the_model_list_of_a_codex_home_that_is_not_ready_failed(machine, script, reason):
    hub = machine.project("site")
    codex, home = machine.folder / "codex", setup_codex_home.worker_home()
    codex.rename(machine.folder / "ready-codex")
    codex.write_text(f'#!/bin/sh\n[ "$1" = debug ] || exec "{machine.folder}/ready-codex" "$@"\n{script}\nexit 7\n')
    codex.chmod(0o755)
    for name in ("auth.json", "models_cache.json"):
        (home / name).unlink()
    status, lines = machine.update()
    assert status == 3 and lines[1] == f"The update stopped at the worker homes: codex debug models failed: {reason}"
    assert "models_cache.json is missing" in lines[2] and lines[3] == setup_codex_home.login_command(home)
    assert lines[-2] == f"  {hub}: needs you: fix the worker homes first, then run the update again"


def test_the_update_shows_what_a_failed_model_list_command_wrote_to_both_streams(machine):
    """Issue #224, item 5."""
    machine.project("site")
    codex = machine.folder / "codex"
    codex.write_text("#!/bin/sh\necho 'synthetic: HTTP 401 for the model list'\n"
                     "echo 'synthetic: login expired' >&2\nexit 7\n")
    (setup_codex_home.worker_home() / "models_cache.json").unlink()
    status, lines = machine.update()
    print(*lines, sep="\n")
    assert status == 3 and lines[1:3] == [
        "The update stopped at the worker homes: codex debug models failed: synthetic: login expired",
        "synthetic: HTTP 401 for the model list"]


@pytest.mark.parametrize("ready_after", [False, True])
@pytest.mark.parametrize("status", [7, 0])
def test_the_model_list_command_is_named_only_when_it_failed(
        homes, ready_worker_home, monkeypatch, capsys, status, ready_after):  # noqa: F811
    """The repair does not hide the failure: the update shows both output streams when the home is ready again too."""
    update_kit, _, ready = homes
    ready.add("claude")
    monkeypatch.setattr(update_kit.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, status, "synthetic: HTTP 401\n", "synthetic: login expired\n"))
    failed = "codex debug models failed: synthetic: login expired\nsynthetic: HTTP 401\n" * bool(status)

    def prepare(stack):
        if not ready_after:
            raise subprocess.CalledProcessError(1, ["codex", "plugin"], "", "synthetic: no marketplace")
        ready.add("codex")
    monkeypatch.setattr(setup_codex_home, "prepare", prepare)
    if ready_after:
        update_kit.prepare_homes()
        assert capsys.readouterr().out == (f"The Codex worker home is ready, but {failed}" if failed else "")
        return
    with pytest.raises((ValueError, subprocess.CalledProcessError)) as failure:
        update_kit.prepare_homes()
    found = getattr(failure.value, "stderr", None) or str(failure.value)  # as finish() shows it
    assert found == failed + "synthetic: no marketplace" and capsys.readouterr().out == ""


# Item 3: what the pull changed


def test_the_pulled_code_finishes_the_update(machine):
    """The process that pulls holds the old code. A new skill and a changed script count in the same run."""
    hub, other = machine.project("site"), machine.project("other")
    old = machine.head()[:7]
    script = (machine.kit / "workers/update_kit.py").read_text()
    assert '"Projects:"' in script
    (machine.work / "skills/kit-help/SKILL.md").unlink()
    machine.merge("New skill (#2)", day="2026-12-28T12:00:00+0000", **{
        "skills/fresh/SKILL.md": "---\nname: fresh\n---\n",
        "workers/update_kit.py": script.replace('"Projects:"', '"All projects:"')})
    status, lines = machine.update()
    assert (status, lines) == (0, [
        f"Kit: {old} (2026-12-20) → {machine.head()[:7]} (2026-12-28)", "  New skill (#2)", "All projects:",
        f"  {other}: updated", f"  {hub}: updated", f"Restart the Claude sessions of: {other}, {hub}"])
    assert git(machine.kit, "rev-parse", "refs/remotes/origin/main").strip() == machine.head()
    for folder in (".claude/skills", ".agents/skills"):
        assert {"fresh"} <= links(hub, folder).keys() and "kit-help" not in links(hub, folder)


def test_a_changed_skill_needs_a_restart_and_a_changed_script_does_not(machine):
    hub = machine.project("site")
    machine.merge("Script (#2)", **{"workers/extra.py": "print()\n"})
    status, lines = machine.update()
    assert status == 0 and lines[1:] == ["  Script (#2)", "Projects:", f"  {hub}: already up to date", "Nothing to do"]
    text = (machine.work / "skills/kit-map/SKILL.md").read_text()
    machine.merge("Text (#3)", **{"skills/kit-map/SKILL.md": f"{text}More.\n"})
    status, lines = machine.update()
    assert status == 0 and lines[3:] == [f"  {hub}: already up to date", f"Restart the Claude sessions of: {hub}"]


@pytest.mark.parametrize(("count", "more"), [(10, []), (12, ["  and 2 more"])])
def test_at_most_ten_titles_are_shown(machine, count, more):
    for number in range(count):
        git(machine.work, "commit", "-qm", f"Change {number} (#{number + 2})\n\nThe body stays out.", "--allow-empty")
    git(machine.work, "push", "-q", "origin", "main")
    machine.project("site")
    _, lines = machine.update()
    newest = [f"  Change {number} (#{number + 2})" for number in reversed(range(count))][:10]
    assert lines[1:lines.index("Projects:")] == newest + more


# Items 5 and 10: how a user starts it


@pytest.mark.parametrize("head", ["pr-7", "a detached HEAD"])
def test_the_skill_runs_no_code_of_a_checkout_that_is_not_on_main(machine, head):
    """The checkout can hold a PR's code, which must not run with the user's credentials. update_kit.py imports other
    scripts before it can look at the branch, so the skill's command looks first."""
    text = (SOURCE / "skills/kit-update/SKILL.md").read_text(encoding="utf-8")
    command, ran = re.search(r"(?s)```sh\n(.*?)```", text)[1], machine.folder / "ran"
    hub = machine.project("site")
    change(hub, hooks=None)

    def start():
        done = subprocess.run(["sh", "-c", command], cwd=hub, env=os.environ | {"kit": str(machine.kit)},
                              capture_output=True, text=True)
        assert done.stderr == ""
        return done.returncode, done.stdout.splitlines()

    git(machine.kit, "switch", "-q", *(["--detach"] if head != "pr-7" else ["-c", head]))
    for name in ("kit_map", "update_kit"):
        script = machine.kit / f"workers/{name}.py"
        script.write_text(f"open({str(ran)!r}, 'w').close()\n{script.read_text()}")
    git(machine.kit, "commit", "-qam", "The code of a PR")
    before = files(hub, machine.kit), machine.head()
    assert start() == (1, [f"The update changed nothing: {machine.kit} is on {head}, expected main"])
    assert not ran.exists() and (files(hub, machine.kit), machine.head()) == before

    git(machine.kit, "switch", "-q", "main")
    status, lines = start()
    assert status == 0 and lines[2] == f"  {hub}: updated" and not ran.exists()


def test_the_skill_describes_the_message_in_the_same_words():
    """Issue #238, item 5. The guide names each kind of work as the message does."""
    text = (SOURCE / "skills/kit-update/SKILL.md").read_text(encoding="utf-8")
    for words in (*waits("production: autopilot, 1 worker")[1], "every project", UNNAMED, *kit_map.WORK.values()):
        assert f"`{words}`" in text, words


def test_each_guide_gives_the_one_way_to_update():
    skill = (SOURCE / "skills/kit-update/SKILL.md").read_text(encoding="utf-8")
    assert 'python3 "$kit/workers/update_kit.py"' in skill
    for name in ("README.md", "skills/coordinator/references/new-project.md"):
        text = (SOURCE / name).read_text(encoding="utf-8")
        assert "To update the kit and every project, " in text and "`/kit-update`" in text
        assert not re.search(r"git pull|pulls updates|setup` again[^.]*update", text)
