"""Lint the kit skill interfaces, references and installed hub entry points."""

import re
from pathlib import Path

import pytest
import yaml

from stack_check import CODE_SUFFIXES

KIT = Path(__file__).resolve().parents[1]
SKILLS = KIT / "skills"
ACTIONS = {"start", "issues", "parallel", "review-lens", "workers", "review", "merge", "autopilot", "milestone",
           "kit-change", "new-project"}
EVERY_STEP = {"words", "writing-style"}  # these apply to each action
SCRIPT_SUFFIX = "|".join(re.escape(ext) for ext in sorted(CODE_SUFFIXES))
SCRIPT_PATH = re.compile(rf"(?<![\w.-])(?:[\w.-]+/)*[\w.-]+(?:{SCRIPT_SUFFIX})\b")


def test_coordinator_references_and_menu():
    assert {p.name for p in SKILLS.iterdir() if p.is_dir()} == {
        "coordinator", "kit-help", "kit-map", "kit-update", "new-project", "tidy-memory"}
    coordinator = SKILLS / "coordinator"
    refs = {f"references/{area}.md" for area in ACTIONS | EVERY_STEP}
    assert {p.relative_to(coordinator).as_posix() for p in (coordinator / "references").glob("*.md")} == refs
    links = re.findall(r"\]\(([^)]+)\)", (coordinator / "SKILL.md").read_text())
    assert refs.issubset(links)
    assert (coordinator / "guide.md").is_file()


def test_new_project_setup_command_has_one_source():
    command = re.compile(rb"\buv[ \t]+run\b.*?(?<![\w.-])run\.py(?![\w.-])")
    sources = []
    for path in SKILLS.rglob("*"):
        if path.is_file():
            contents = path.read_bytes().replace(b"\\\n", b" ")
            sources.extend(path.relative_to(SKILLS) for _ in command.finditer(contents))
    assert sources == [Path("new-project/SKILL.md")]


@pytest.mark.parametrize(("name", "user_invocable", "disable_model"), [
    ("coordinator", False, False),
    ("kit-help", True, False),
    ("kit-map", True, False),
    ("kit-update", True, True),
    ("new-project", True, True),
    ("tidy-memory", True, True),
])
def test_skill_front_matter(name, user_invocable, disable_model):
    text = (SKILLS / name / "SKILL.md").read_text()
    front = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    assert front, f"{name} needs YAML front matter"
    fields = yaml.safe_load(front[1])
    assert fields["name"] == name
    assert isinstance(fields["description"], str) and fields["description"].strip()
    assert fields.get("user-invocable", True) is user_invocable
    assert fields.get("disable-model-invocation", False) is disable_model


@pytest.mark.parametrize("path", sorted(SKILLS.rglob("*.md")), ids=lambda p: str(p.relative_to(SKILLS)))
def test_skill_script_paths(path):
    for script in SCRIPT_PATH.findall(path.read_text()):
        script = script.removeprefix("kit/")
        if "/" in script:
            assert (KIT / script).is_file(), script
        else:
            assert any((d / script).is_file() for d in (path.parent, KIT / "workers", KIT / "checks", KIT / "hooks")), script


def test_issue_form_matches_template():
    assert (KIT / ".github/ISSUE_TEMPLATE/task.yml").read_bytes() == (
        KIT / "templates/github/ISSUE_TEMPLATE/task.yml").read_bytes()
