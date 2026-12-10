"""Prepare the configured worker Claude home and print its one-time login command.

Claude workers run with CLAUDE_CONFIG_DIR set to this home, so the owner's ~/.claude settings,
plugins, skills and rules stay out of worker runs.
"""

import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

if __package__:
    from . import setup_codex_home as stack_home
else:
    import setup_codex_home as stack_home

HomeNotReady = stack_home.HomeNotReady
KIT = stack_home.KIT
MARKETPLACE, PSTACK = stack_home.MARKETPLACE, stack_home.PSTACK
MODEL_KEYS = ("model", "effort")
RULE = Path("rules/pstack-models.md")
TEMPLATE = KIT / "templates/claude-workers/pstack-models.md"
GUARD = KIT / "hooks/codex-guard.rules"
ENTRIES = (".claude.json", "settings.json", "rules", "plugins", "skills", "slots")
CLI_TIMEOUT = 120
SLOT_POLL_S = 5.0
SANDBOX = {
    "enabled": True,
    "failIfUnavailable": True,
    "autoAllowBashIfSandboxed": True,
    "allowUnsandboxedCommands": False,
    "network": {"allowedDomains": ["*"]},
}


def worker_home(stack: dict | None = None) -> Path:
    return stack_home.worker_home(stack, "worker_claude_home", ".claude", ENTRIES)


def max_workers(stack: dict) -> int:
    value = stack.get("claude_max_workers")
    if type(value) is not int or value < 1:
        raise ValueError("claude_max_workers must be a positive integer")
    return value


def guard_denies() -> list[str]:
    """Deny the commands that the Codex guard forbids, with and without arguments."""
    patterns = re.findall(r'prefix_rule\(pattern=(\[[^]]*\]), decision="forbidden"\)',
                          GUARD.read_text(encoding="utf-8"))
    return [rule for words in patterns for prefix in [" ".join(json.loads(words))]
            for rule in (f"Bash({prefix})", f"Bash({prefix} *)")]


def policy() -> dict:
    """Settings the kit owns in the worker home. Workers run Bash in the sandbox without prompts."""
    return {
        "sandbox": SANDBOX,
        "permissions": {"defaultMode": "acceptEdits", "allow": ["Bash"], "deny": guard_denies()},
        "autoMemoryEnabled": False,
    }


def claude_cli(home: Path, *args: str, check: bool = True, timeout: float = CLI_TIMEOUT) -> str:
    result = subprocess.run(["claude", *args], cwd=home, env=dict(os.environ, CLAUDE_CONFIG_DIR=str(home)),
                            check=check, capture_output=True, text=True, timeout=min(CLI_TIMEOUT, timeout))
    return result.stdout


def check_plugins(home: Path, version: str, timeout: float = CLI_TIMEOUT) -> list[str]:
    try:
        plugins = json.loads(claude_cli(home, "plugin", "list", "--json", timeout=timeout))
        enabled = {p["id"]: p.get("version") for p in plugins if p.get("enabled")}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, ValueError) as exc:
        return [f"pstack: cannot check installation in {home}: {exc}"]
    problems = [] if enabled.get(PSTACK) == version else [
        f"pstack: pinned {version}, active in {home}: {enabled.get(PSTACK) or 'none'}"]
    problems += [f"plugin {name} is enabled; the worker home holds only pstack"
                 for name in sorted(enabled) if name != PSTACK and not name.endswith("@builtin")]
    skills = home / "skills"
    if skills.is_dir() and any(skills.iterdir()):
        problems.append(f"{skills} holds user skills; the worker home holds only pstack")
    return problems


def check_files(home: Path) -> list[str]:
    problems, expected = [], policy()
    try:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
        current = {key: settings.get(key) for key in expected}
        current["permissions"] = {key: value for key, value in (current["permissions"] or {}).items()
                                  if key != "additionalDirectories"}
        if current != expected:
            problems.append(f"{home / 'settings.json'}: sandbox and permission settings differ from the kit")
    except (OSError, ValueError, AttributeError) as exc:
        problems.append(f"cannot read {home / 'settings.json'}: {exc}")
    try:
        if (home / RULE).read_bytes() != TEMPLATE.read_bytes():
            problems.append(f"{home / RULE} differs from {TEMPLATE}")
    except OSError as exc:
        problems.append(f"cannot read {home / RULE}: {exc}")
    return problems


def check_login(home: Path, timeout: float = CLI_TIMEOUT) -> list[str]:
    try:
        status = json.loads(claude_cli(home, "auth", "status", "--json", check=False, timeout=timeout))
        if status.get("loggedIn") is True:
            return []
    except (OSError, subprocess.SubprocessError, AttributeError, ValueError) as exc:
        return [f"cannot check the login in {home}: {exc}"]
    return [f"not logged in to {home}"]


def login_command(home: Path) -> str:
    return f"CLAUDE_CONFIG_DIR={shlex.quote(str(home))} claude auth login"


def require_ready_home(*, timeout: float = CLI_TIMEOUT) -> Path:
    setup = f"cd {shlex.quote(str(KIT))} && uv run python workers/setup_claude_home.py"
    try:
        stack = stack_home.load_stack()
        home = worker_home(stack)
    except (OSError, ValueError) as exc:
        raise HomeNotReady(f"{exc}\n{setup}\nUse the worker login command printed by setup.") from exc
    try:
        if not home.is_dir():
            raise ValueError(f"missing {home}")
        version = stack_home.pinned_row(stack, tool="pstack", kind="plugin")["version"]
        problems = check_files(home) + check_plugins(home, version, timeout) + check_login(home, timeout)
        if problems:
            raise ValueError("\n".join(problems))
    except (OSError, KeyError, ValueError) as exc:
        raise HomeNotReady(f"Worker Claude home is not ready: {exc}\n{setup}\n{login_command(home)}") from exc
    return home


@contextmanager
def slot():
    """Hold one of claude_max_workers slots. Every hub shares them through the worker home.

    Yields the lock descriptor so the claude process can keep the slot if the launcher dies.
    """
    stack = stack_home.load_stack()
    home, cap = worker_home(stack), max_workers(stack)
    folder = home / "slots"
    folder.mkdir(mode=0o700, exist_ok=True)
    waiting = False
    while True:
        for index in range(cap):
            fd = os.open(folder / f"{index}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            try:
                yield (fd,)
            finally:
                os.close(fd)
            return
        if not waiting:
            print(f"waiting for a free Claude worker slot ({cap} in use)", file=sys.stderr, flush=True)
            waiting = True
        sleep(SLOT_POLL_S)


def write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_bytes(content)
        staged.chmod(0o600)
        staged.replace(path)


def prepare(stack: dict) -> Path:
    home = worker_home(stack)
    row = stack_home.pinned_row(stack, tool="pstack", kind="plugin")
    source, ref, version = row["source"], row["marketplace_ref"], row["version"]
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("pstack marketplace_ref must be a 40-character commit SHA")
    uv_cache = subprocess.run(["uv", "cache", "dir"], check=True, capture_output=True, text=True).stdout.strip()

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    markets = {m["name"]: m for m in json.loads(claude_cli(home, "plugin", "marketplace", "list", "--json"))}
    previous = markets.get(MARKETPLACE)
    # Claude Code refuses to register a marketplace again from a different ref.
    if previous and (previous.get("url"), previous.get("ref")) != (source, ref):
        claude_cli(home, "plugin", "marketplace", "remove", MARKETPLACE, "--json")
    claude_cli(home, "plugin", "marketplace", "add", f"{source}#{ref}", "--json")
    markets = {m["name"]: m for m in json.loads(claude_cli(home, "plugin", "marketplace", "list", "--json"))}
    manifest = Path(markets[MARKETPLACE]["installLocation"]) / "harness/pstack/claude-code/.claude-plugin/plugin.json"
    available = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    if available != version:
        raise ValueError(f"pstack: pinned {version}, marketplace provides {available}")
    claude_cli(home, "plugin", "install", PSTACK, "--json")
    problems = check_plugins(home, version)
    if problems:
        raise ValueError("\n".join(problems))

    write_atomic(home / RULE, TEMPLATE.read_bytes())
    path = home / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    settings |= policy()
    settings["permissions"]["additionalDirectories"] = [uv_cache]
    write_atomic(path, (json.dumps(settings, indent=2) + "\n").encode())
    return home


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", type=Path, default=stack_home.STACK_PATH, help="kit stack.toml")
    args = parser.parse_args(argv)
    try:
        home = prepare(tomllib.loads(args.stack.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"setup_claude_home: {getattr(exc, 'stderr', None) or exc}", file=sys.stderr)
        return 1
    print(login_command(home))
    return 0


if __name__ == "__main__":
    sys.exit(main())
