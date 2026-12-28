"""Tests for checks/stack_check.py. Each rule has one passing and one failing case."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import stack_check  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SHA = "0123456789abcdef0123456789abcdef01234567"


def cli_row(**over: object) -> dict:
    row = {
        "job": "test-cli",
        "tool": "codex",
        "kind": "cli",
        "version": "1.2.3",
        "version_cmd": "codex --version",
        "source": "https://github.com/openai/codex",
        "why": "Builds one issue per branch.",
        "conflicts": [],
    }
    return row | over


def dump(rows: list[dict], schema: int = 1) -> str:
    lines = [f"schema = {schema}"]
    for row in rows:
        lines.append("\n[[row]]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in row.items()]
    return "\n".join(lines) + "\n"


def kit(tmp_path: Path, rows: list[dict]) -> Path:
    (tmp_path / "stack.toml").write_text(dump(rows))
    return tmp_path / "stack.toml"


def problems(rows: list[dict], schema: int = 1, **top: object) -> list[str]:
    import tomllib

    return stack_check.check_rows(tomllib.loads(dump(rows, schema)) | top)


CLAUDE_KEYS = {"worker_claude_home": "~/.claude-workers", "claude_max_workers": 2}


def claude_row(**over: object) -> dict:
    return cli_row(job="build", tool="claude-code", version_cmd="claude --version", model="opus",
                   effort="xhigh") | over


# --- the real file -------------------------------------------------------------


def test_repo_stack_toml_passes():
    assert stack_check.main([str(REPO / "stack.toml")]) == 0


# --- rows ----------------------------------------------------------------------


def test_valid_rows_pass():
    assert problems([cli_row(), pstack_row()]) == []


def test_wrong_schema_fails():
    assert any("schema" in p for p in problems([cli_row()], schema=2))


def test_no_rows_fails():
    assert stack_check.check_rows({"schema": 1}) == ["stack.toml needs at least one [[row]]"]


def test_duplicate_job_fails():
    found = problems([cli_row(), cli_row(tool="other", version_cmd="other --version")])
    assert any("one tool per job" in p for p in found)


def test_missing_field_fails():
    row = cli_row()
    del row["why"]
    assert any("missing field 'why'" in p for p in problems([row]))


def test_wrong_field_type_fails():
    assert any("'conflicts' must be list" in p for p in problems([cli_row(conflicts="none")]))


def test_unknown_field_fails():
    assert any("unknown field 'verison'" in p for p in problems([cli_row(verison="1")]))


def test_field_of_other_kind_fails():
    assert any("unknown field 'marketplace_ref'" in p for p in problems([cli_row(marketplace_ref=SHA)]))


@pytest.mark.parametrize("kind", ["extension", "skill", "hook", "action"])
def test_bad_kind_fails(kind: str):
    assert any("kind must be one of ['cli', 'plugin']" in p for p in problems([cli_row(kind=kind)]))


@pytest.mark.parametrize("version", ["", "latest", "^1.2.3", "~1.2", ">=1.0", "1.x", "1"])
def test_loose_cli_pin_fails(version: str):
    assert any("not an exact pin" in p for p in problems([cli_row(version=version)]))


@pytest.mark.parametrize("version", ["1.2.3", "v4.2.1", "0.13.13", "1.0.0-rc.1", SHA])
def test_exact_cli_pin_passes(version: str):
    assert problems([cli_row(version=version)]) == []


def test_http_source_fails():
    assert any("https" in p for p in problems([cli_row(source="http://example.com")]))


def test_multi_line_why_fails():
    assert any("one non-empty line" in p for p in problems([cli_row(why="one\ntwo")]))


def test_empty_why_fails():
    assert any("one non-empty line" in p for p in problems([cli_row(why="  ")]))


def test_long_why_fails():
    assert any("max 120" in p for p in problems([cli_row(why="x" * 121)]))


def test_conflict_with_tool_in_stack_fails():
    rows = [cli_row(conflicts=["pstack"]), pstack_row()]
    assert any("conflicts with 'pstack'" in p for p in problems(rows))


def test_conflict_with_tool_not_in_stack_passes():
    assert problems([cli_row(conflicts=["pstack"])]) == []


# --- tree ----------------------------------------------------------------------


@pytest.mark.parametrize("guide", ["AGENTS.md", "workers/CLAUDE.md", ".cursor/rules/worker.mdc", ".claude/rules/api/worker.md",
                                   ".cursor/skills/team/SKILL.md"])
def test_agent_guides_belong_in_skills(tmp_path, guide):
    path = tmp_path / guide
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("Read the task before starting.\n")
    assert stack_check.check_tree(tmp_path) == [f"{guide}: move agent guidance to skills/<tool>/SKILL.md"]


@pytest.mark.parametrize(
    ("name", "content", "mode"),
    [("hook.sh", "echo hi\n", 0o644), ("run", "#!/bin/sh\necho hi\n", 0o644), ("tool", "x\n", 0o755)],
)
def test_code_in_skills_fails(tmp_path: Path, name: str, content: str, mode: int):
    code = tmp_path / "skills" / "tdd" / name
    code.parent.mkdir(parents=True)
    code.write_text(content)
    code.chmod(mode)
    assert stack_check.check_tree(tmp_path) == [
        f"skills/tdd/{name}: executable code is not allowed in skills/"
    ]


def test_new_project_runner_is_allowed_only_at_its_source_path(tmp_path):
    skill = tmp_path / "skills/new-project"
    skill.mkdir(parents=True)
    runner = skill / "run.py"
    runner.touch()
    assert stack_check.check_tree(tmp_path) == []
    runner.rename(skill / "other.py")
    assert stack_check.check_tree(tmp_path)


@pytest.mark.parametrize("folder", ["checks", "hooks", "workers"])
def test_code_without_test_fails(tmp_path: Path, folder: str):
    (tmp_path / folder).mkdir()
    (tmp_path / folder / "guard.py").write_text("x = 1\n")
    assert stack_check.check_tree(tmp_path) == [
        f"{folder}/guard.py: no test file test_guard.py beside it"
    ]


def test_code_with_test_passes(tmp_path: Path):
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "guard.sh").write_text("#!/bin/sh\n")
    (tmp_path / "hooks" / "test_guard.py").write_text("def test_x(): pass\n")
    assert stack_check.check_tree(tmp_path) == []


# --- installed -----------------------------------------------------------------


def fake(output: str):
    return lambda argv: output


def test_installed_version_matches():
    assert stack_check.check_installed([cli_row()], fake("codex-cli 1.2.3\n")) == []


def test_installed_v_prefix_matches():
    assert stack_check.check_installed([cli_row(version="v1.2.3")], fake("tool 1.2.3")) == []


def test_installed_version_differs():
    found = stack_check.check_installed([cli_row()], fake("codex-cli 1.2.4\n"))
    assert found == ["codex: pinned 1.2.3, installed 'codex-cli 1.2.4'"]


def test_installed_version_is_not_a_substring_match():
    found = stack_check.check_installed([cli_row(version="2.1.33")], fake("2.1.337 (Claude Code)"))
    assert len(found) == 1


def test_installed_tool_missing():
    def missing(argv: list[str]) -> str:
        raise FileNotFoundError(argv[0])

    assert "failed" in stack_check.check_installed([cli_row()], missing)[0]


def test_installed_command_exits_nonzero():
    def broken(argv: list[str]) -> str:
        raise subprocess.CalledProcessError(1, argv)

    assert "failed" in stack_check.check_installed([cli_row()], broken)[0]


# --- main ----------------------------------------------------------------------


def test_main_reports_and_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    path = kit(tmp_path, [cli_row(), cli_row()])
    assert stack_check.main([str(path)]) == 1
    assert "one tool per job" in capsys.readouterr().out


def test_main_installed_uses_runner(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    path = kit(tmp_path, [cli_row()])
    assert stack_check.main([str(path), "--installed"], fake("codex-cli 1.2.3")) == 0
    assert "ok (1 rows, installed)" in capsys.readouterr().out


def test_main_installed_runs_only_the_version_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = kit(tmp_path, [cli_row(job="build", model="latest", model_reasoning_effort="high"), pstack_row()])
    path.write_text(f'worker_codex_home = "{tmp_path / "missing"}"\n' + path.read_text())
    ran = []

    def run(cmd, **kw):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 1.2.3", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    assert stack_check.main([str(path), "--installed"]) == 0
    assert ran == [["codex", "--version"]]


def test_main_bad_toml_exits_1(tmp_path: Path):
    (tmp_path / "stack.toml").write_text("schema = = 1\n")
    assert stack_check.main([str(tmp_path / "stack.toml")]) == 1


def test_main_missing_file_exits_1(tmp_path: Path):
    assert stack_check.main([str(tmp_path / "nope.toml")]) == 1


def test_rows_that_are_not_tables_fail(tmp_path: Path):
    (tmp_path / "stack.toml").write_text('schema = 1\nrow = ["x"]\n')
    assert stack_check.main([str(tmp_path / "stack.toml")]) == 1


def pstack_row():
    row = cli_row(job="method", tool="pstack", kind="plugin", version="0.15.51", marketplace_ref=SHA)
    del row["version_cmd"]
    return row


def test_plugin_row_needs_an_exact_pin():
    row = pstack_row()
    assert problems([row]) == []
    assert any("not an exact pin" in p for p in problems([row | {"version": "latest"}]))
    assert any("marketplace_ref" in p for p in problems([row | {"marketplace_ref": "main"}]))


@pytest.mark.parametrize("field", ["model", "model_reasoning_effort"])
def test_build_row_requires_nonempty_model_pins(field):
    row = cli_row(job="build", model="test-model", model_reasoning_effort="high")
    assert problems([row]) == []
    del row[field]
    assert any(field in p for p in problems([row]))
    assert any(field in p for p in problems([row | {field: " "}]))


@pytest.mark.parametrize("job", ["build", "build-option"])
@pytest.mark.parametrize(("tool", "fields", "foreign"), [
    ("codex", ("model", "model_reasoning_effort"), "effort"),
    ("claude-code", ("model", "effort"), "model_reasoning_effort"),
])
def test_engine_rows_require_their_own_model_settings(tmp_path, monkeypatch, job, tool, fields, foreign):
    monkeypatch.setenv("HOME", str(tmp_path))
    row = cli_row(job=job, tool=tool, **dict.fromkeys(fields, "high"))
    top = CLAUDE_KEYS if tool == "claude-code" else {}
    assert problems([row], **top) == []
    for field in fields:
        assert any(field in p for p in problems([{k: v for k, v in row.items() if k != field}], **top))
        assert any(field in p for p in problems([row | {field: " "}], **top))
    assert any(f"unknown field '{foreign}'" in p for p in problems([row | {foreign: "high"}], **top))


@pytest.mark.parametrize(("model", "valid"), [
    ("latest", True), ("gpt-6.3-astra", True), ("o3", True),
    ("latest ", False), ("gpt 6", False), ("gpt-*", False), ('"latest"', False),
])
def test_codex_build_model_is_latest_or_an_exact_slug(model, valid):
    found = problems([cli_row(job="build-option", model=model, model_reasoning_effort="xhigh")])
    assert (found == []) == valid
    assert all("'model' must be \"latest\" or an exact model slug" in p for p in found)


def test_build_tool_must_be_a_worker_engine():
    assert any("build tool must be one of" in p for p in problems([cli_row(job="build", tool="gh")]))


@pytest.mark.parametrize("job", ["build", "build-option"])
@pytest.mark.parametrize("missing", sorted(CLAUDE_KEYS))
def test_claude_engine_needs_its_worker_home_and_cap(tmp_path, monkeypatch, job, missing):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert problems([claude_row(job=job)], **CLAUDE_KEYS) == []
    found = problems([claude_row(job=job)], **{k: v for k, v in CLAUDE_KEYS.items() if k != missing})
    assert found and all(missing in p for p in found)


def test_build_jobs_name_different_engines(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    codex = cli_row(job="build-option", model="test-model", model_reasoning_effort="high")
    assert problems([claude_row(), codex], **CLAUDE_KEYS) == []
    found = problems([claude_row(), claude_row(job="build-option")], **CLAUDE_KEYS)
    assert found and all("different engines" in p for p in found)


@pytest.mark.parametrize(("key", "value", "valid"), [
    ("claude_max_workers", 2, True), ("claude_max_workers", 0, False), ("claude_max_workers", "2", False),
    ("worker_claude_home", "~/.claude-workers", True), ("worker_claude_home", "~/.claude/workers", False),
    ("worker_claude_home", "relative", False),
])
def test_worker_claude_settings(tmp_path, monkeypatch, key, value, valid):
    monkeypatch.setenv("HOME", str(tmp_path))
    found = stack_check.check_rows({"schema": 1, key: value, "row": [cli_row()]})
    assert (found == []) == valid
    assert all(key in p for p in found)


def test_installer_templates_are_allowed_only_at_their_source_paths(tmp_path):
    def add(guide):
        path = tmp_path / guide
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    for guide in ("templates/hub/CLAUDE.md", "templates/github/AGENTS.md", "templates/github/CLAUDE.md"):
        add(guide)
    assert stack_check.check_tree(tmp_path) == []
    others = ["templates/claude-workers/AGENTS.md", "templates/claude-workers/CLAUDE.md",
              "templates/github/AGENTS.override.md", "templates/github/workflows/AGENTS.md", "templates/hub/AGENTS.md"]
    for guide in others:
        add(guide)
    assert stack_check.check_tree(tmp_path) == [
        f"{guide}: move agent guidance to skills/<tool>/SKILL.md" for guide in others]
