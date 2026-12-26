"""Check stack.toml and the kit folders it governs.

Usage: python checks/stack_check.py [path/to/stack.toml] [--installed]
Exit 0 when clean. Exit 1 and print one line per problem otherwise.
--installed checks CLI versions, pstack in both worker homes and the worker Codex home's build settings.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Callable
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workers"))
import setup_claude_home
from setup_codex_home import BUILD_JOBS, MODEL_KEYS, MODEL_SLUG, check_config, check_pstack, worker_home

SCHEMA = 1
# Each worker engine's build row pins its model settings. The keys follow each CLI's own names.
ENGINE_KEYS = {"codex": MODEL_KEYS, "claude-code": setup_claude_home.MODEL_KEYS}
MODEL_FIELDS = {key for keys in ENGINE_KEYS.values() for key in keys}
HOME_KEYS = {
    "worker_codex_home": worker_home,
    "worker_claude_home": setup_claude_home.worker_home,
    "claude_max_workers": setup_claude_home.max_workers,
}
# Top-level settings that an engine's runs need. Without them, a launch fails only at dispatch.
ENGINE_SETTINGS = {"claude-code": ("worker_claude_home", "claude_max_workers")}
KINDS = {"cli", "skill", "hook", "action", "plugin"}
REQUIRED: dict[str, type] = {
    "job": str,
    "tool": str,
    "kind": str,
    "version": str,
    "source": str,
    "why": str,
    "conflicts": list,
}
EXTRA_BY_KIND: dict[str, dict[str, type]] = {
    "cli": {"version_cmd": str},
    "skill": {"trigger": list},
    "hook": {},
    "action": {},
    "plugin": {},
}
SHA = re.compile(r"[0-9a-f]{40}")
SEMVER = re.compile(r"v?\d+(\.\d+){1,3}([-+][0-9A-Za-z.-]+)?")
WHY_MAX = 120
CODE_SUFFIXES = {
    ".sh", ".bash", ".zsh", ".fish", ".py", ".js", ".mjs", ".cjs", ".ts",
    ".rb", ".pl", ".ps1", ".bat", ".cmd", ".exe",
}
TESTED_DIRS = ("checks", "hooks", "workers")
SKIP_PARTS = {"__pycache__", ".pytest_cache"}
AGENT_GUIDES = {"AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "SKILL.md"}
# The installer writes these guides outside the kit: into a hub, and into a new product repo.
GUIDE_TEMPLATES = {Path("templates/hub/CLAUDE.md"), Path("templates/github/AGENTS.md"),
                   Path("templates/github/CLAUDE.md")}

Runner = Callable[[list[str]], str]


def check_rows(data: dict) -> list[str]:
    """Check the parsed stack.toml for schema, pins, uniqueness and conflicts."""
    problems: list[str] = []
    if data.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA}")
    unknown_top = set(data) - {"schema", "row", *HOME_KEYS}
    if unknown_top:
        problems.append(f"unknown top-level keys: {sorted(unknown_top)}")
    for key, check in HOME_KEYS.items():
        if key in data:
            try:
                check(data)
            except ValueError as exc:
                problems.append(str(exc))
    rows = data.get("row", [])
    if not isinstance(rows, list) or not rows:
        return problems + ["stack.toml needs at least one [[row]]"]
    if not all(isinstance(row, dict) for row in rows):
        return problems + ["every row must be a [[row]] table"]

    jobs: dict[str, int] = {}
    triggers: dict[str, str] = {}
    for i, row in enumerate(rows, start=1):
        where = f"row {i} ({row.get('job', '?')})"
        kind = row.get("kind")
        extra = EXTRA_BY_KIND.get(kind, {}) if isinstance(kind, str) else {}
        if row.get("job") in BUILD_JOBS and kind == "cli":
            if row.get("tool") in ENGINE_KEYS:
                extra = extra | dict.fromkeys(ENGINE_KEYS[row["tool"]], str)
            else:
                problems.append(f"{where}: build tool must be one of {sorted(ENGINE_KEYS)}")
        if kind == "plugin" and row.get("tool") == "pstack":
            extra = {"marketplace_ref": str}
            ref = row.get("marketplace_ref")
            if isinstance(ref, str) and not SHA.fullmatch(ref):
                problems.append(f"{where}: marketplace_ref must be a 40-char commit sha")
        allowed = REQUIRED | extra
        for field, ftype in allowed.items():
            if field not in row:
                problems.append(f"{where}: missing field '{field}'")
            elif not isinstance(row[field], ftype):
                problems.append(f"{where}: '{field}' must be {ftype.__name__}")
            elif field in MODEL_FIELDS and not row[field].strip():
                problems.append(f"{where}: '{field}' must be a non-empty string")
            elif field == "model" and row.get("tool") == "codex" and not MODEL_SLUG.fullmatch(row[field]):
                problems.append(f"{where}: 'model' must be \"latest\" or an exact model slug")
        for field in sorted(set(row) - set(allowed)):
            problems.append(f"{where}: unknown field '{field}' for kind '{kind}'")
        if kind not in KINDS:
            problems.append(f"{where}: kind must be one of {sorted(KINDS)}")

        job = row.get("job")
        if isinstance(job, str):
            if job in jobs:
                problems.append(f"{where}: job '{job}' already in row {jobs[job]} (one tool per job)")
            jobs.setdefault(job, i)

        problems += _check_pin(where, kind, row.get("version"))

        source = row.get("source")
        if isinstance(source, str) and not source.startswith("https://"):
            problems.append(f"{where}: source must be an https URL")

        why = row.get("why")
        if isinstance(why, str):
            if not why.strip() or "\n" in why:
                problems.append(f"{where}: why must be one non-empty line")
            elif len(why) > WHY_MAX:
                problems.append(f"{where}: why is {len(why)} chars, max {WHY_MAX}")

        for trig in row.get("trigger", []) if kind == "skill" else []:
            key = str(trig).strip().lower()
            if key in triggers:
                problems.append(f"{where}: trigger '{trig}' already used by skill '{triggers[key]}'")
            triggers.setdefault(key, str(row.get("tool")))

    # The launcher finds each engine's row by its tool, so the two build rows must name different engines.
    engines = [row.get("tool") for row in rows if row.get("job") in BUILD_JOBS and row.get("kind") == "cli"]
    if len(engines) != len(set(engines)):
        problems.append(f"the {' and '.join(BUILD_JOBS)} rows must name different engines")
    for tool in dict.fromkeys(engines):
        problems += [f"{key} is required: a build row uses {tool}"
                     for key in ENGINE_SETTINGS.get(tool, ()) if key not in data]

    tools = {row.get("tool"): row.get("job") for row in rows}
    for i, row in enumerate(rows, start=1):
        for other in row.get("conflicts", []) if isinstance(row.get("conflicts"), list) else []:
            if other in tools and other != row.get("tool"):
                problems.append(
                    f"row {i} ({row.get('job')}): conflicts with '{other}', "
                    f"which is in the stack for job '{tools[other]}'"
                )
    return problems


def _check_pin(where: str, kind: object, version: object) -> list[str]:
    if not isinstance(version, str):
        return []
    if kind in {"skill", "hook"}:
        if not SHA.fullmatch(version):
            return [f"{where}: version must be a 40-char commit sha for kind '{kind}'"]
    elif not (SEMVER.fullmatch(version) or SHA.fullmatch(version)):
        return [f"{where}: version '{version}' is not an exact pin"]
    return []


def check_tree(root: Path, rows: list[dict]) -> list[str]:
    """Check vendored skills, skill code placement and tests for kit tools."""
    problems: list[str] = []
    for folder, dirs, files in os.walk(root):
        base = Path(folder).relative_to(root)
        dirs[:] = sorted(set(dirs) - SKIP_PARTS - {".git", ".venv", "node_modules"})
        if base == Path(".") and "skills" in dirs:
            dirs.remove("skills")
        rule_folder = any(p.name == "rules" and p.parent.name in {".cursor", ".claude"}
                          for p in (base, *base.parents))
        for name in sorted(files):
            path = base / name
            if path in GUIDE_TEMPLATES:
                continue
            if name in AGENT_GUIDES or (rule_folder and path.suffix in {".md", ".mdc"}):
                problems.append(f"{path}: move agent guidance to skills/<tool>/SKILL.md")
    for row in rows:
        if row.get("kind") == "skill":
            skill_md = root / "skills" / str(row.get("tool")) / "SKILL.md"
            if not skill_md.is_file():
                problems.append(f"skill '{row.get('tool')}': missing {skill_md.relative_to(root)}")

    for path in _files(root / "skills"):
        if path != root / "skills/new-project/run.py" and _is_code(path):
            problems.append(f"{path.relative_to(root)}: executable code is not allowed in skills/")

    for dirname in TESTED_DIRS:
        for path in _files(root / dirname):
            if path.name.startswith("test_") or path.name in {"conftest.py", "__init__.py"}:
                continue
            if _is_code(path) and not (path.parent / f"test_{path.stem}.py").is_file():
                problems.append(f"{path.relative_to(root)}: no test file test_{path.stem}.py beside it")
    return problems


def _files(base: Path) -> list[Path]:
    if not base.is_dir():
        return []
    return sorted(
        p for p in base.rglob("*") if p.is_file() and not SKIP_PARTS.intersection(p.parts)
    )


def _is_code(path: Path) -> bool:
    if path.suffix.lower() in CODE_SUFFIXES or path.stat().st_mode & 0o111:
        return True
    with path.open("rb") as handle:
        return handle.read(2) == b"#!"


def check_installed(rows: list[dict], run: Runner | None = None, home: Path | None = None,
                    claude_home: Path | None = None) -> list[str]:
    home = home or worker_home()
    run = run or partial(_run, home=home)
    problems: list[str] = []
    for row in rows:
        if row.get("kind") == "plugin" and row.get("tool") == "pstack":
            problems.extend(check_pstack(home, row["version"]))
            if claude_home:
                problems.extend(setup_claude_home.check_plugins(claude_home, row["version"]))
            continue
        if row.get("job") in BUILD_JOBS and row.get("tool") == "codex" and row.get("kind") == "cli":
            problems.extend(check_config(home, row))
        cmd = row.get("version_cmd")
        if row.get("kind") != "cli" or not isinstance(cmd, str):
            continue
        want = str(row.get("version", "")).removeprefix("v")
        try:
            output = run(shlex.split(cmd))
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"{row.get('tool')}: '{cmd}' failed: {exc}")
            continue
        tokens = {t.removeprefix("v") for t in re.split(r"[\s(),;]+", output) if t}
        if want not in tokens:
            first = output.strip().splitlines()[0] if output.strip() else "no output"
            problems.append(f"{row.get('tool')}: pinned {want}, installed '{first}'")
    return problems


def _run(argv: list[str], home: Path) -> str:
    env = dict(os.environ, CODEX_HOME=str(home)) if Path(argv[0]).name == "codex" else None
    done = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=True, env=env)
    return done.stdout + done.stderr


def main(argv: list[str] | None = None, run: Runner | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check stack.toml and the kit folders.")
    parser.add_argument("path", nargs="?", default="stack.toml", type=Path)
    parser.add_argument("--installed", action="store_true", help="also check local tool versions")
    args = parser.parse_args(argv)

    try:
        data = tomllib.loads(args.path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"stack_check: cannot read {args.path}: {exc}")
        return 1

    rows = [r for r in data.get("row", []) if isinstance(r, dict)] if isinstance(data.get("row"), list) else []
    problems = check_rows(data) + check_tree(args.path.resolve().parent, rows)
    if args.installed and not problems:
        home = worker_home(data) if "worker_codex_home" in data else worker_home()
        claude_home = setup_claude_home.worker_home(data) if "worker_claude_home" in data else None
        problems += check_installed(rows, run, home, claude_home)
    for problem in problems:
        print(f"stack_check: {problem}")
    if problems:
        return 1
    print(f"stack_check: ok ({len(rows)} rows{', installed' if args.installed else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
