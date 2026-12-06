"""Audit a synthetic Claude memory directory and resume note through the CLI."""

import subprocess
import sys
from pathlib import Path

import pytest


CHECK = Path(__file__).with_name("memory_check.py")
HEADER = """---
name: Build
description: >
  The build uses a local fixture.
type: project
modified: 2026-12-06T12:00:00Z
---
"""


@pytest.fixture
def notes(tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    resume = tmp_path / "coordinator-resume.md"
    resume.write_text("current\n" * 100)
    return memory, resume


def audit(memory, resume):
    return subprocess.run([sys.executable, str(CHECK), "--memory-dir", str(memory), "--resume", str(resume)],
                          capture_output=True, text=True)


def test_synced_memory_and_limits(notes):
    memory, resume = notes
    (memory / "MEMORY.md").write_text("- [Build](./build.md#usage)\n- [[nested/read me|Read me]]\n" + "x" * 150)
    (memory / "nested").mkdir()
    (memory / "nested/read me.md").write_text(HEADER + "See [[../build.md#usage]].")
    (memory / "build.md").write_text(HEADER + "See [[nested/read me]]. Example: `[[placeholder]]`.\n")
    result = audit(memory, resume)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_reports_independent_findings_in_stable_order_without_edits(notes):
    memory, resume = notes
    index = memory / "MEMORY.md"
    index.write_text("- [Missing](missing.md)\n" + "x" * 151 + "\n")
    orphan = memory / "orphan.md"
    orphan.write_text("No metadata. See [[gone|alias]].\n")
    resume.write_text("current\n" * 101)
    before = {p: p.read_bytes() for p in (index, orphan, resume)}
    result = audit(memory, resume)
    assert result.returncode == 1
    for finding in ("missing.md", "orphan.md: not indexed", "orphan.md: bad front matter",
                    "orphan.md:1", "gone", "MEMORY.md:2", "151", "101"):
        assert finding in result.stdout
    assert audit(memory, resume).stdout == result.stdout
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize("header", [
    "---\nname: Build\n",
    HEADER.replace("type: project", "type: opinion"),
    HEADER.replace("name: Build", "name: ''"),
    HEADER.replace("type: project", "invalid yaml: ["),
    HEADER.replace("description: >\n  The build uses a local fixture.\n", ""),
])
def test_bad_front_matter(notes, header):
    memory, resume = notes
    (memory / "MEMORY.md").write_text("- [Build](build.md)")
    (memory / "build.md").write_text(header)
    result = audit(memory, resume)
    assert result.returncode == 1 and "build.md: bad front matter" in result.stdout


@pytest.mark.parametrize("type_field", ["type: project", "metadata:\n  type: project"])
def test_valid_front_matter_without_ruby(notes, monkeypatch, type_field):
    memory, resume = notes
    monkeypatch.setenv("PATH", str(memory))
    (memory / "MEMORY.md").write_text("- [[build]]\n")
    (memory / "build.md").write_text(HEADER.replace("type: project", type_field))
    result = audit(memory, resume)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_absent_index_and_resume(notes):
    memory, resume = notes
    resume.unlink()
    (memory / "build.md").write_text(HEADER)
    result = audit(memory, resume)
    assert result.returncode == 1
    assert all(s in result.stdout for s in ("MEMORY.md", "build.md: not indexed", resume.name))


def test_duplicate_index_pointers_and_links_in_metadata(notes):
    memory, resume = notes
    (memory / "MEMORY.md").write_text("- [Build](build.md)\n- [[build|Same topic]]\n")
    (memory / "build.md").write_text(HEADER.replace("local fixture", "local [[fixture]]"))
    result = audit(memory, resume)
    assert result.returncode == 1
    assert "MEMORY.md:2: duplicate" in result.stdout
    assert "build.md:4: missing target fixture.md" in result.stdout
