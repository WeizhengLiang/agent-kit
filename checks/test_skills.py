"""Lint each coordinator skill and its kit script references in CI."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from stack_check import CODE_SUFFIXES

KIT = Path(__file__).resolve().parents[1]
SKILLS = KIT / "skills"
ACTIONS = {"start", "issue", "workers", "review", "merge", "autopilot", "milestone", "kit-change"}
SCRIPT_SUFFIX = "|".join(re.escape(ext) for ext in sorted(CODE_SUFFIXES))
SCRIPT_PATH = re.compile(rf"(?<![\w.-])(?:[\w.-]+/)*[\w.-]+(?:{SCRIPT_SUFFIX})\b")


def test_coordinator_actions_and_guide():
    guide = SKILLS / "coord-start/guide.md"
    links = {(guide.parent / path).resolve() for path in re.findall(r"\]\(([^)]+)\)", guide.read_text())}
    for action in ACTIONS:
        skill = SKILLS / f"coord-{action}/SKILL.md"
        assert skill.is_file()
        assert skill in links


@pytest.mark.parametrize("folder", sorted(p for p in SKILLS.glob("*") if p.is_dir()), ids=lambda p: p.name)
def test_skill_front_matter_and_scripts(folder):
    text = (folder / "SKILL.md").read_text()
    front = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    assert front, f"{folder.name} needs YAML front matter"
    # Ruby ships a YAML parser on macOS and the Ubuntu CI image.
    parsed = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(STDIN.read))"],
                            input=front[1], text=True, capture_output=True)
    assert parsed.returncode == 0, parsed.stderr
    fields = json.loads(parsed.stdout)
    assert isinstance(fields, dict)
    assert fields["name"] == folder.name
    assert isinstance(fields["description"], str) and fields["description"].strip()
    for script in SCRIPT_PATH.findall(text):
        script = script.removeprefix("kit/")
        if "/" in script:
            assert (KIT / script).is_file(), script
        else:
            assert any((KIT / d / script).is_file() for d in ("workers", "checks", "hooks")), script
