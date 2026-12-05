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
MARKETPLACE = "cursor-plugins"
PSTACK = "pstack@" + MARKETPLACE


def worker_home(stack: dict | None = None) -> Path:
    if stack is None:
        stack = tomllib.loads(STACK_PATH.read_text(encoding="utf-8"))
    value = stack.get("worker_codex_home")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("worker_codex_home must be an absolute path")
    home = Path(value).resolve()
    owner = (Path.home() / ".codex").resolve()
    if home.is_relative_to(owner) or owner.is_relative_to(home):
        raise ValueError(f"worker_codex_home must be separate from {owner}")
    for directory in (home, *home.parents):
        if (directory / ".git").exists() or (
                (directory / "HEAD").is_file() and (directory / "objects").is_dir()):
            raise ValueError(f"worker_codex_home must be outside the repository at {directory}")
    for entry in ("config.toml", "auth.json", "rules", f"plugins/cache/{MARKETPLACE}/pstack",
                  f".tmp/marketplaces/{MARKETPLACE}"):
        if not (home / entry).resolve().is_relative_to(home):
            raise ValueError(f"{entry} must stay inside worker_codex_home {home}")
    return home


def codex_plugin(home: Path, *args: str) -> dict:
    result = subprocess.run(["codex", "plugin", *args, "--json"], cwd=home,
                            env=dict(os.environ, CODEX_HOME=str(home)), check=True,
                            capture_output=True, text=True, timeout=120)
    return json.loads(result.stdout)


def prepare(stack: dict) -> Path:
    home = worker_home(stack)
    plugins = [r for r in stack.get("row", []) if r.get("tool") == "pstack" and r.get("kind") == "plugin"]
    if len(plugins) != 1:
        raise ValueError("expected one pstack plugin row in the stack")
    row = plugins[0]
    ref, version = row["marketplace_ref"], row["version"]
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("pstack marketplace_ref must be a 40-character commit SHA")

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Codex requires removing the previous source before registering a different ref.
    config = home / "config.toml"
    if config.is_file():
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
    print(f"CODEX_HOME={shlex.quote(str(home))} codex login")
    return 0


if __name__ == "__main__":
    sys.exit(main())
