"""Prepare the configured worker Codex home and print its one-time login command."""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

KIT = Path(__file__).resolve().parents[1]
STACK_PATH = KIT / "stack.toml"
LEGACY_WORKER_HOME = Path("/Volumes/DevSSD/dev/production/.codex-workers")
MARKETPLACE = "cursor-plugins"
PSTACK = "pstack@" + MARKETPLACE
MODEL_KEYS = ("model", "model_reasoning_effort")
BUILD_JOBS = ("build", "build-option")  # The build row's tool is the default worker engine.
ENTRIES = ("config.toml", "auth.json", "rules", f"plugins/cache/{MARKETPLACE}/pstack",
           f".tmp/marketplaces/{MARKETPLACE}")
PLUGIN_TIMEOUT = 120


class HomeNotReady(ValueError):
    """The operator must prepare the worker home before dispatch."""


def load_stack() -> dict:
    return tomllib.loads(STACK_PATH.read_text(encoding="utf-8"))


def worker_home(stack: dict | None = None, key: str = "worker_codex_home", owner: str = ".codex",
                entries: tuple[str, ...] = ENTRIES) -> Path:
    if stack is None:
        stack = load_stack()
    value = stack.get(key)
    path = Path(os.path.expanduser(value)) if isinstance(value, str) else None
    if path is None or not path.is_absolute():
        raise ValueError(f"{key} must be an absolute path")
    home = path.resolve()
    personal = (Path.home() / owner).resolve()
    if home.is_relative_to(personal) or personal.is_relative_to(home):
        raise ValueError(f"{key} must be separate from {personal}")
    for directory in (home, *home.parents):
        if (directory / ".git").exists() or (
                (directory / "HEAD").is_file() and (directory / "objects").is_dir()):
            raise ValueError(f"{key} must be outside the repository at {directory}")
    for entry in entries:
        if not (home / entry).resolve().is_relative_to(home):
            raise ValueError(f"{entry} must stay inside {key} {home}")
    return home


def codex_plugin(home: Path, *args: str, timeout: float = PLUGIN_TIMEOUT) -> dict:
    result = subprocess.run(["codex", "plugin", *args, "--json"], cwd=home,
                            env=dict(os.environ, CODEX_HOME=str(home)), check=True,
                            capture_output=True, text=True, timeout=min(PLUGIN_TIMEOUT, timeout))
    return json.loads(result.stdout)


def pinned_row(stack: dict, **fields: str) -> dict:
    rows = [row for row in stack.get("row", []) if isinstance(row, dict)
            and all(row.get(k) == v for k, v in fields.items())]
    if len(rows) != 1:
        raise ValueError(f"expected one {' '.join(fields.values())} row in the stack")
    return rows[0]


def engine_row(stack: dict, tool: str) -> dict:
    rows = [row for row in stack.get("row", []) if isinstance(row, dict) and row.get("job") in BUILD_JOBS
            and row.get("tool") == tool and row.get("kind") == "cli"]
    if len(rows) != 1:
        raise ValueError(f"expected one {tool} row among the {', '.join(BUILD_JOBS)} jobs in the stack")
    return rows[0]


def model_pins(row: dict) -> dict[str, str]:
    for key in MODEL_KEYS:
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError(f"build {key} must be a non-empty string")
    return {key: row[key] for key in MODEL_KEYS}


def write_model_pins(config: Path, pins: dict[str, str]) -> None:
    original = config.read_text(encoding="utf-8") if config.exists() else ""
    current = tomllib.loads(original)
    if all(current.get(k) == v for k, v in pins.items()):
        return
    lines = original.splitlines(keepends=True)
    output = [f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in pins.items()]
    # Consume whole top-level TOML statements so multiline strings, arrays and
    # profile/plugin tables survive replacing existing pins.
    statement = ""
    for index, line in enumerate(lines):
        if not statement and line.lstrip().startswith("["):
            output.extend(lines[index:])
            break
        statement += line
        try:
            fields = tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            continue  # The complete document was validated above.
        if pins.keys().isdisjoint(fields):
            output.append(statement)
        statement = ""
    updated = "".join(output)
    tomllib.loads(updated)
    with TemporaryDirectory(dir=config.parent) as tmp:
        staged = Path(tmp) / config.name
        staged.write_text(updated, encoding="utf-8")
        staged.chmod(0o600)
        staged.replace(config)


def check_model_pins(home: Path, row: dict) -> list[str]:
    config = home / "config.toml"
    try:
        current = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    except (OSError, ValueError) as exc:
        return [f"cannot read {config}: {exc}"]
    return [f"{key}: pinned {value}, configured in {config}: {current.get(key, 'missing')}"
            for key, value in model_pins(row).items() if current.get(key) != value]


def check_pstack(home: Path, version: str, timeout: float = PLUGIN_TIMEOUT) -> list[str]:
    try:
        installed = codex_plugin(home, "list", "--marketplace", MARKETPLACE, timeout=timeout)["installed"]
        active = next((p["version"] for p in installed if p["pluginId"] == PSTACK and p["enabled"]), None)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        return [f"pstack: cannot check installation in {home}: {exc}"]
    if active != version:
        return [f"pstack: pinned {version}, active in {home}: {active or 'none'}"]
    return []


def login_command(home: Path) -> str:
    return f"CODEX_HOME={shlex.quote(str(home))} codex login"


def require_ready_home(*, timeout: float = PLUGIN_TIMEOUT) -> Path:
    setup = f"cd {shlex.quote(str(KIT))} && uv run python workers/setup_codex_home.py"
    try:
        stack = load_stack()
        home = worker_home(stack)
        needs_move = not home.exists() and LEGACY_WORKER_HOME.is_dir()
    except (OSError, ValueError) as exc:
        raise HomeNotReady(f"{exc}\n{setup}\nUse the worker login command printed by setup.") from exc
    if needs_move:
        move = shlex.join(["mv", str(LEGACY_WORKER_HOME), str(home)])
        raise HomeNotReady(f"Missing worker Codex home at {home}. Move the existing home with this command.\n{move}")
    try:
        if not (home / "auth.json").is_file():
            raise ValueError(f"missing {home / 'auth.json'}")
        build = engine_row(stack, "codex")
        plugin = pinned_row(stack, tool="pstack", kind="plugin")
        problems = check_model_pins(home, build) + check_pstack(home, plugin["version"], timeout)
        if problems:
            raise ValueError("\n".join(problems))
    except (OSError, KeyError, ValueError) as exc:
        raise HomeNotReady(f"Worker Codex home is not ready: {exc}\n{setup}\n{login_command(home)}") from exc
    return home


def prepare(stack: dict) -> Path:
    home = worker_home(stack)
    pins = model_pins(engine_row(stack, "codex"))
    row = pinned_row(stack, tool="pstack", kind="plugin")
    ref, version = row["marketplace_ref"], row["version"]
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("pstack marketplace_ref must be a 40-character commit SHA")

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = home / "config.toml"
    write_model_pins(config, pins)
    # Codex requires removing the previous source before registering a different ref.
    previous = tomllib.loads(config.read_text(encoding="utf-8")).get("marketplaces", {}).get(MARKETPLACE, {})
    if previous.get("source") == row["source"] and previous.get("ref") != ref:
        codex_plugin(home, "marketplace", "remove", MARKETPLACE)
    market = codex_plugin(home, "marketplace", "add", row["source"], "--ref", ref)
    manifest = Path(market["installedRoot"]) / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    available = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    if available != version:
        raise ValueError(f"pstack: pinned {version}, marketplace provides {available}")
    installed = codex_plugin(home, "add", PSTACK)["version"]
    if installed != version:
        raise ValueError(f"pstack: pinned {version}, installed {installed}")

    rules = home / "rules"
    rules.mkdir(exist_ok=True)
    guard = KIT / "hooks/codex-guard.rules"
    with TemporaryDirectory(dir=rules) as tmp:
        staged = Path(tmp) / guard.name
        shutil.copyfile(guard, staged)
        staged.replace(rules / guard.name)
    return home


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", type=Path, default=STACK_PATH, help="kit stack.toml")
    args = parser.parse_args(argv)
    try:
        home = prepare(tomllib.loads(args.stack.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"setup_codex_home: {getattr(exc, 'stderr', None) or exc}", file=sys.stderr)
        return 1
    print(login_command(home))
    return 0


if __name__ == "__main__":
    sys.exit(main())
