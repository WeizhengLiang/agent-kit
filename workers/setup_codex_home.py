"""Prepare the configured worker Codex home and print its one-time login command."""

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

KIT = Path(__file__).resolve().parents[1]
STACK_PATH = KIT / "stack.toml"
MARKETPLACE = "cursor-plugins"
PSTACK = "pstack@" + MARKETPLACE
MODEL_KEYS = ("model", "model_reasoning_effort")
# A build model of "latest" is the newest model in the worker home's Codex model cache. Any other model is a slug.
LATEST = "latest"
MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*")
MODELS_CACHE = "models_cache.json"  # Codex writes it from the server's model list
BUILD_JOBS = ("build", "build-option")  # The build row's tool is the default worker engine.
ENTRIES = ("config.toml", "auth.json", MODELS_CACHE, "rules", f"plugins/cache/{MARKETPLACE}/pstack",
           f".tmp/marketplaces/{MARKETPLACE}")
PERSONAL_HOMES = (".claude", ".codex")  # the owner's own agent homes, under ~
WORKER_HOME_KEYS = ("worker_codex_home", "worker_claude_home")
PLUGIN_TIMEOUT = 120
# The permission profiles of Codex workers and Codex reviews. Each run selects its profile with -c
# default_permissions. Codex ignores every profile when a run passes --sandbox or a loaded config sets
# sandbox_mode, and then uses its older sandbox, which can read every file. The readiness check refuses it in the
# home, and require_profiles_apply() refuses a project's own config.
PROFILE = "agent-kit-worker"
REVIEW_PROFILE = "agent-kit-reviewer"
# Credential stores under ~ that no worker command may read. The login keychain holds the gh token.
SECRET_PATHS = (".ssh", ".config/gh", "Library/Keychains", *PERSONAL_HOMES,
                ".git-credentials", ".config/git/credentials", ".netrc", ".claude.json")
# The older workspace-write sandbox keeps these read-only in each writable root.
READ_ONLY_IN_ROOTS = (".git", ".agents", ".codex", ".aws")
# Top-level keys that setup removes and the readiness check refuses, with the reason. Setup keeps
# [sandbox_workspace_write], which only the older sandbox reads.
UNSET_KEYS = {
    "service_tier": "workers use the normal tier",  # so fast mode never spends the Plus limit
    "sandbox_mode": f"it makes Codex ignore the {PROFILE} and {REVIEW_PROFILE} permission profiles",
    # An earlier setup wrote a warning here while workers ran in the older sandbox. Every worker run gets the value.
    "developer_instructions": "workers take their instructions from the brief",
    "project_root_markers": "with it Codex could load a project config above the folder that holds .git",
}
TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


class HomeNotReady(ValueError):
    """The operator must prepare the worker home before dispatch."""


def load_stack() -> dict:
    return tomllib.loads(STACK_PATH.read_text(encoding="utf-8"))


def configured_home(stack: dict, key: str) -> Path:
    value = stack.get(key)
    path = Path(os.path.expanduser(value)) if isinstance(value, str) else None
    if path is None or not path.is_absolute():
        raise ValueError(f"{key} must be an absolute path")
    return path.resolve()


def worker_home(stack: dict | None = None, key: str = "worker_codex_home",
                entries: tuple[str, ...] = ENTRIES) -> Path:
    if stack is None:
        stack = load_stack()
    home = configured_home(stack, key)
    others = [(Path.home() / name).resolve() for name in PERSONAL_HOMES]
    others += [configured_home(stack, other) for other in WORKER_HOME_KEYS if other != key and other in stack]
    for other in others:
        if home.is_relative_to(other) or other.is_relative_to(home):
            raise ValueError(f"{key} must be separate from {other}")
    for directory in (home, *home.parents):
        if (directory / ".git").exists() or (
                (directory / "HEAD").is_file() and (directory / "objects").is_dir()):
            raise ValueError(f"{key} must be outside the repository at {directory}")
    for entry in entries:
        if not (home / entry).resolve().is_relative_to(home):
            raise ValueError(f"{entry} must stay inside {key} {home}")
    return home


def budget(deadline: float) -> float:
    """Seconds one readiness command may run: PLUGIN_TIMEOUT at most, and never past the deadline."""
    seconds = min(PLUGIN_TIMEOUT, deadline - monotonic())
    if seconds <= 0:
        raise subprocess.TimeoutExpired("readiness check", 0)
    return seconds


def environ(home: Path) -> dict[str, str]:
    return dict(os.environ, CODEX_HOME=str(home))


def codex_plugin(home: Path, *args: str, deadline: float = math.inf) -> dict:
    result = subprocess.run(["codex", "plugin", *args, "--json"], cwd=home, env=environ(home), check=True,
                            capture_output=True, text=True, timeout=budget(deadline))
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


def listed_models(home: Path, version: str) -> list[str]:
    """Return the listed models in the home's Codex model cache, newest (lowest priority) first.

    The cache must come from the pinned CLI. A cache that is missing, unreadable, from another version or
    without a listed model raises ValueError with the commands that refresh it, so no run falls back to an
    older model. On equal priorities the first in the cache wins, as in Codex's own model list.
    """
    cache = home / MODELS_CACHE
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        listed = [(model["priority"], model["slug"]) for model in data["models"] if model.get("visibility") == "list"]
        if not all(type(priority) is int and isinstance(slug, str) for priority, slug in listed):
            raise TypeError("a listed model needs an integer priority and a string slug")
        cached = data.get("client_version")
    except FileNotFoundError:
        problem = f"{cache} is missing"
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        problem = f"cannot read {cache}: {type(exc).__name__}: {exc}"
    else:
        if cached != version.removeprefix("v"):
            problem = f"{cache} has client_version {cached!r}, but stack.toml pins Codex {version}"
        elif not listed:
            problem = f"{cache} lists no model"
        else:
            slugs = [slug for _, slug in sorted(listed, key=lambda model: model[0])]
            if MODEL_SLUG.fullmatch(slugs[0]):
                return slugs
            problem = f"{cache} lists the invalid model slug {slugs[0]!r}"
    # The refresh fetches the model list with the worker login.
    login = [] if (home / "auth.json").is_file() else [login_command(home)]
    refresh = f"CODEX_HOME={shlex.quote(str(home))} codex debug models >/dev/null"
    raise ValueError("\n".join([f'cannot resolve model "{LATEST}": {problem}. Refresh the Codex model cache:',
                                *login, refresh]))


def accepted_models(row: dict, home: Path) -> list[str]:
    """The models a Codex home may configure, with the one each run passes first.

    A pinned slug is the only one. For "latest" they are the listed models, newest first.
    """
    for key in MODEL_KEYS:
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError(f"build {key} must be a non-empty string")
    if not MODEL_SLUG.fullmatch(row["model"]):
        raise ValueError(f'build model must be "{LATEST}" or an exact model slug')
    if row["model"] != LATEST:
        return [row["model"]]
    if not isinstance(row.get("version"), str):
        raise ValueError(f'build model "{LATEST}" needs the pinned Codex version')
    return listed_models(home, row["version"])


def model_pins(row: dict, home: Path) -> dict[str, str]:
    """The model settings of Codex runs in this home, with "latest" resolved to the newest listed model."""
    newest = accepted_models(row, home)[0]  # validates the row's model keys first
    return {key: row[key] for key in MODEL_KEYS} | {"model": newest}


def run_model() -> str:
    """The model each Codex run passes. Resolved at launch, so a "latest" model follows the home's cache."""
    try:
        stack = load_stack()
        return model_pins(engine_row(stack, "codex"), worker_home(stack))["model"]
    except (OSError, ValueError) as exc:
        raise HomeNotReady(f"{exc}\n{setup_command()}") from exc


def worker_permissions(stack: dict, home: Path) -> dict:
    """The config.toml keys that hold the worker and review permission profiles and select the worker profile.

    Both profiles deny reads of the credential stores, which Codex's older sandbox cannot do. The worker profile
    extends Codex's :workspace profile, which writes the run's folder and its --add-dir folders and, with network
    on, reaches the network as -s workspace-write does. The review profile extends :read-only without network, as
    -s read-only does: a review reads PR content that workers wrote, and could quote a credential in its comment.
    git and gh look for their stores under XDG_CONFIG_HOME and GH_CONFIG_DIR when the launcher sets them. The
    profiles deny those that exist, so a home set up under other values, or before such a store appeared, fails the
    readiness check. Runs keep reading the rest of the home, which holds pstack.
    """
    def absolute(value: str) -> Path:
        return Path(value).expanduser().absolute()
    denied = [f"~/{name}" for name in SECRET_PATHS]
    stores = []
    if config := os.environ.get("XDG_CONFIG_HOME"):
        stores += [absolute(config) / "gh", absolute(config) / "git/credentials"]
    if gh := os.environ.get("GH_CONFIG_DIR"):
        stores.append(absolute(gh))
    denied += [str(store) for store in stores if store.exists()]
    if "worker_claude_home" in stack:
        denied.append(str(configured_home(stack, "worker_claude_home")))
    denied.append(str(home / "auth.json"))  # Codex itself reads its login outside the sandbox.
    filesystem = dict.fromkeys(denied, "deny")
    worker = {
        "extends": ":workspace",
        "filesystem": filesystem | {":workspace_roots": dict.fromkeys(READ_ONLY_IN_ROOTS, "read")},
        "network": {"enabled": True},
    }
    review = {"extends": ":read-only", "filesystem": filesystem, "network": {"enabled": False}}
    return {"default_permissions": PROFILE, "permissions": {PROFILE: worker, REVIEW_PROFILE: review}}


def toml_lines(settings: dict, path: tuple[str, ...] = ()) -> list[str]:
    """TOML for strings, booleans and tables: the values first, then each table under its own header."""
    def key(name: str) -> str:
        return name if TOML_BARE_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False)
    tables = {k: v for k, v in settings.items() if isinstance(v, dict)}
    values = [f"{key(k)} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in settings.items() if k not in tables]
    header = [f"[{'.'.join(map(key, path))}]\n"] if path and (values or not tables) else []
    return header + values + [line for k, v in tables.items() for line in toml_lines(v, (*path, k))]


def write_config(config: Path, settings: dict) -> None:
    """Set the top-level settings and drop UNSET_KEYS, keeping every other statement and table.

    A table setting replaces that whole table and its subtables.
    """
    original = config.read_text(encoding="utf-8") if config.exists() else ""
    current = tomllib.loads(original)
    if all(current.get(k) == v for k, v in settings.items()) and current.keys().isdisjoint(UNSET_KEYS):
        return
    replaced = settings.keys() | UNSET_KEYS.keys()
    output = toml_lines({k: v for k, v in settings.items() if not isinstance(v, dict)})
    # Consume whole TOML statements so multiline strings and arrays survive. A statement belongs to the
    # top level until the first table header, then to the table of the header above it.
    statement, kept_table = "", None  # None until the first table header
    for line in original.splitlines(keepends=True):
        statement += line
        try:
            fields = tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            continue  # The complete document was validated above.
        if statement.lstrip().startswith("["):
            kept_table = replaced.isdisjoint(fields)
        if replaced.isdisjoint(fields) if kept_table is None else kept_table:
            output.append(statement)
        statement = ""
    if output and not output[-1].endswith("\n"):  # a file can end without a newline
        output.append("\n")
    output += toml_lines({k: v for k, v in settings.items() if isinstance(v, dict)})
    updated = "".join(output)
    tomllib.loads(updated)
    with TemporaryDirectory(dir=config.parent) as tmp:
        staged = Path(tmp) / config.name
        staged.write_text(updated, encoding="utf-8")
        staged.chmod(0o600)
        staged.replace(config)


def check_config(home: Path, row: dict, stack: dict | None = None) -> list[str]:
    """Problems with the home's config.toml. With the stack, the home must also hold the permission profiles."""
    config = home / "config.toml"
    try:
        current = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    except (OSError, ValueError) as exc:
        return [f"cannot read {config}: {exc}"]
    try:
        models = accepted_models(row, home)
    except ValueError as exc:
        return [str(exc)]
    # Codex reviews read the model from this config. Codex refreshes its model cache during runs, so an older
    # model stays accepted while it is listed: a model release must not stop running work. Setup moves the
    # home to the newest, and each launch passes the newest with -c model=.
    problems = []
    if current.get("model") not in models:
        source, note = ("newest listed", ", which is not listed") if row["model"] == LATEST else ("pinned", "")
        configured = f"{current['model']}{note}" if "model" in current else "missing"
        problems.append(f"model: {source} {models[0]}, configured in {config}: {configured}")
    problems += [f"{key}: pinned {row[key]}, configured in {config}: {current.get(key, 'missing')}"
                 for key in MODEL_KEYS if key != "model" and current.get(key) != row[key]]
    problems += [f"{key}: {reason}, remove it from {config}" for key, reason in UNSET_KEYS.items() if key in current]
    if stack is None:
        return problems
    if current.get("default_permissions") != PROFILE:
        problems.append(f"default_permissions: setup selects {PROFILE}, configured in {config}: "
                        f"{current.get('default_permissions', 'missing')}")
    expected = worker_permissions(stack, home)["permissions"]
    found = current.get("permissions")
    found = found if isinstance(found, dict) else {}
    problems += [f"permissions: {config} differs from the {name} profile that setup writes"
                 for name, profile in expected.items() if without_extra_denies(found.get(name), profile) != profile]
    if extra := sorted(found.keys() - expected.keys()):
        problems.append(f"permissions: {config} holds profiles that setup does not write: {extra}")
    return problems


def without_extra_denies(profile: object, expected: dict) -> object:
    """The profile without the deny entries that the expected profile lacks.

    Such an entry only restricts runs further, as a deny for a store that the environment no longer names.
    """
    try:
        kept = {path: access for path, access in profile["filesystem"].items()
                if access != "deny" or path in expected["filesystem"]}
        return profile | {"filesystem": kept}
    except (KeyError, TypeError, AttributeError):
        return profile


def check_pstack(home: Path, version: str, deadline: float = math.inf) -> list[str]:
    try:
        installed = codex_plugin(home, "list", "--marketplace", MARKETPLACE, deadline=deadline)["installed"]
        active = next((p["version"] for p in installed if p["pluginId"] == PSTACK and p["enabled"]), None)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        return [f"pstack: cannot check installation in {home}: {exc}"]
    if active != version:
        return [f"pstack: pinned {version}, active in {home}: {active or 'none'}"]
    return []


def login_command(home: Path) -> str:
    return f"CODEX_HOME={shlex.quote(str(home))} codex login"


def setup_command() -> str:
    return f"cd {shlex.quote(str(KIT))} && uv run python workers/setup_codex_home.py"


def require_ready_home(stack: dict | None = None, *, deadline: float = math.inf) -> Path:
    """Return the worker home of the stack, by default the kit's, or raise HomeNotReady with the commands that fix it.

    Each launch, fix round and review runs this check, and setup ends with it.
    """
    setup = setup_command()
    try:
        if stack is None:
            stack = load_stack()
        home = worker_home(stack)
    except (OSError, ValueError) as exc:
        raise HomeNotReady(f"{exc}\n{setup}\nUse the worker login command printed by setup.") from exc
    try:
        if not (home / "auth.json").is_file():
            raise ValueError(f"missing {home / 'auth.json'}")
        build = engine_row(stack, "codex")
        plugin = pinned_row(stack, tool="pstack", kind="plugin")
        problems = check_config(home, build, stack) + check_pstack(home, plugin["version"], deadline)
        if problems:
            raise ValueError("\n".join(problems))
    except (OSError, KeyError, ValueError) as exc:
        raise HomeNotReady(f"Worker Codex home is not ready: {exc}\n{setup}\n{login_command(home)}") from exc
    return home


def require_profiles_apply(folder: Path, *checkouts: Path) -> None:
    """Refuse a Codex run in folder when the project has its own .codex/config.toml, which can keep the run from the
    kit's permission profiles.

    Codex looks for it in folder and in each folder above, up to the nearest that holds .git. The check does not open
    it: a PR can make it a link to any file. checkouts are the folders in which the coordinator runs git: Codex loads
    nothing there.
    """
    folder = folder.resolve()  # Codex looks above the run's real folder
    for directory in (folder, *folder.parents):
        config = directory / ".codex/config.toml"
        if os.path.lexists(config):
            raise HomeNotReady(f"{config} can keep a Codex run from the {PROFILE} and {REVIEW_PROFILE} permission "
                               "profiles. Remove it from the project.")
        if (directory / ".git").exists():
            return


def prepare(stack: dict) -> Path:
    home = worker_home(stack)
    build = engine_row(stack, "codex")
    row = pinned_row(stack, tool="pstack", kind="plugin")
    ref, version = row["marketplace_ref"], row["version"]
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("pstack marketplace_ref must be a 40-character commit SHA")

    # Codex refuses a CODEX_HOME that does not exist, so create it before the login or cache refresh.
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = home / "config.toml"
    write_config(config, model_pins(build, home) | worker_permissions(stack, home))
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
    # The Codex commands above can change the config, and the home needs a login. Report what a launch would refuse.
    return require_ready_home(stack)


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
