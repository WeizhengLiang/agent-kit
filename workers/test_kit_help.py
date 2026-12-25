"""The help runs as the owner runs it, from a copy of the script in a fixture kit with its own skills and scripts."""

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import kit_help
import new_hub

KIT = Path(__file__).resolve().parents[1]
MAIN = 'if __name__ == "__main__":\n    raise SystemExit("a listed script ran")\n'
# Every fixture script leaves a file beside itself when something imports or runs it.
TRAP = "from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n"


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def write_skill(kit, name, front):
    write(kit / "skills" / name / "SKILL.md", f"---\nname: {name}\n{front}---\n\ndescription: not this body line\n")


@pytest.fixture
def kit(tmp_path):
    kit = tmp_path / "production hub" / "agent-kit"
    (kit / "workers").mkdir(parents=True)
    shutil.copy(KIT / "workers/kit_help.py", kit / "workers")
    write_skill(kit, "zebra", 'description: Count the zebras.\nargument-hint: "HERD [--stripes|--spots]"\n')
    write_skill(kit, "new-project", "description: Set up a hub.\ndisable-model-invocation: true\n")
    write_skill(kit, "ant", "disable-model-invocation: true\n")
    write_skill(kit, "ant-hill", "description: Dig.\nuser-invocable: true\n")
    write_skill(kit, "planner", "description: Use when the owner plans.\nuser-invocable: false\n")
    write_skill(kit, "listener", "user-invocable: false\n")
    write(kit / "skills/notes/README.md", "A folder without a skill.\n")
    write(kit / "plugin/commands/start.md", "---\ndescription: Start here.\n---\n\nBody.\n")
    write(kit / "plugin/commands/bare.md", "A command without front matter.\n")
    write(kit / "workers/walk.py", f'"""Walk the dog.\n\nMore about the dog.\n"""\n{TRAP}{MAIN}')
    write(kit / "workers/library.py", f'"""Helpers that no one runs."""\n{TRAP}')
    write(kit / "workers/test_walk.py", f'"""Test the walk."""\n{TRAP}{MAIN}')
    write(kit / "checks/undocumented.py", TRAP + MAIN)
    write(kit / "checks/audit.py", f'"""\nAudit the dog.\n"""\n{TRAP}{MAIN}')
    write(kit / "hooks/guard.py", f'"""Guard the dog."""\n{TRAP}{MAIN}')
    return kit


def run_help(kit):
    return subprocess.run([sys.executable, str(kit / "workers/kit_help.py")], cwd=kit.parent, capture_output=True,
                          text=True)


def read_help(kit):
    """The rows of each section's table without the header, and the last line of the output."""
    result = run_help(kit)
    assert (result.returncode, result.stderr) == (0, "")
    found = {}
    for section in result.stdout.split("### ")[1:]:
        title, _, body = section.partition("\n")
        rows = [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
                for line in body.splitlines() if line.startswith("|")]
        assert set(rows[1]) == {"---"} and {len(row) for row in rows} == {len(rows[0])}
        found[title] = rows[2:]
    return found, result.stdout.splitlines()[-1]


def test_help_lists_every_command_in_sorted_order(kit):
    found, last = read_help(kit)
    assert list(found) == ["Slash commands", "Plain words", "Scripts"]
    assert found["Slash commands"] == [
        ["`/agent-kit:bare`", "no description", "plugin"],
        ["`/agent-kit:start`", "Start here.", "plugin"],
        ["`/ant`", "no description", "hub skill"],
        ["`/ant-hill`", "Dig.", "hub skill"],
        ["`/new-project`", "Set up a hub.", "user skill"],
        [r"`/zebra HERD [--stripes\|--spots]`", "Count the zebras.", "hub skill"],
    ]
    assert found["Plain words"] == [["listener", "no description"], ["planner", "Use when the owner plans."]]
    assert [(shlex.split(command.strip("`")), summary) for command, summary in found["Scripts"]] == [
        (["python3", str(kit / "checks/audit.py")], "Audit the dog."),
        (["python3", str(kit / "checks/undocumented.py")], "no description"),
        (["python3", str(kit / "workers/kit_help.py")], kit_help.__doc__.splitlines()[0]),
        (["python3", str(kit / "workers/walk.py")], "Walk the dog."),
    ]
    assert "`--help`" in last


def test_new_skill_appears_without_a_code_change(kit):
    before, _ = read_help(kit)
    write_skill(kit, "badger", "description: Dig deeper.\n")
    after, _ = read_help(kit)
    row = ["`/badger`", "Dig deeper.", "hub skill"]
    assert row not in before["Slash commands"] and row in after["Slash commands"]
    after["Slash commands"].remove(row)
    assert after == before


def test_help_never_imports_or_runs_a_listed_file(kit):
    read_help(kit)
    assert list(kit.rglob("*.ran")) == []
    subprocess.run([sys.executable, str(kit / "workers/library.py")], check=True)
    assert list(kit.rglob("*.ran")) == [kit / "workers/library.ran"]  # the trap works


def test_script_with_a_syntax_error_is_named(kit):
    write(kit / "workers/broken.py", "def broken(:\n")
    result = run_help(kit)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.startswith("kit_help: ") and "broken.py" in result.stderr


@pytest.mark.parametrize("value", [
    "Plain words, with 'quotes' and a #hash.",
    "Plain words.  # a comment",
    "Plain words\n  on two lines.",
    r'"Double \"quoted\" \\ words: caf\u00e9."  # a comment',
    "'Single ''quoted'' \\n words: # no comment.'",
    ">-\n  Folded words: # no comment\n  on two lines.\n\n  And a paragraph.",
    "|\n  Literal words\n  on two lines.",
])
def test_front_matter_agrees_with_yaml(tmp_path, value):
    """The help must run without PyYAML, so its own reader has to agree with it."""
    front = f"name: sample\ndescription: {value}\nuser-invocable: false\n"
    path = tmp_path / "SKILL.md"
    write(path, f"---\n{front}---\nBody.\n")
    fields = yaml.safe_load(front)
    assert kit_help.front_matter(path) == {
        "name": "sample", "description": " ".join(fields["description"].split()), "user-invocable": "false"}


def test_help_of_this_kit():
    assert kit_help.USER_SKILL == new_hub.NEW_PROJECT.name
    found, _ = read_help(KIT)
    listed = {row[0].strip("`").split()[0]: row[1] for row in found["Slash commands"] + found["Plain words"]}
    expected = {}
    for path in [*KIT.glob("skills/*/SKILL.md"), *KIT.glob("plugin/commands/*.md")]:
        fields = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
        name = f"/agent-kit:{path.stem}" if path.parent.name == "commands" else path.parent.name
        slash = "" if name.startswith("/") or fields.get("user-invocable") is False else "/"
        expected[slash + name] = fields["description"]
    assert listed == expected and {"/kit-help", "/kit-map", "coordinator"} <= set(listed)
    assert all(summary != kit_help.NO_DESCRIPTION for _, summary in found["Scripts"])
