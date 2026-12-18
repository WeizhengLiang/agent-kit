"""Prepare the configured worker Codex home and print its one-time login command."""

import argparse
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

KIT = Path(__file__).resolve().parents[1]
STACK_PATH = KIT / "stack.toml"
LEGACY_WORKER_HOME = Path("/Volumes/DevSSD/dev/production/.codex-workers")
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
# home, and require_profiles_apply() in a checkout's config that the home lets Codex load.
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
}
# Top-level keys of a checkout's .codex/config.toml, which Codex loads when the home trusts the checkout, that keep a
# run from the kit's profiles, with the reason. A run's -c default_permissions outranks the checkout's own, not these.
CHECKOUT_KEYS = {
    "sandbox_mode": UNSET_KEYS["sandbox_mode"],
    "profile": "it selects a config profile, and a config profile's sandbox_mode makes Codex ignore the permission "
               "profiles",
}
# Codex looks for .codex folders up to the nearest folder that holds one of these, unless the home's config.toml sets
# project_root_markers, which setup keeps.
ROOT_MARKERS = [".git"]
# The largest checkout config that the check reads. The checkout controls the file.
CHECKOUT_CONFIG_MAX = 1 << 20
TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
# What toml_1_0() reads of TOML 1.1, which Codex reads, beyond the TOML 1.0 that tomllib reads. A string, from its
# opening quote to its end, or to the end of its line or the text when it has none:
TOML_STRING = re.compile("|".join([
    r'"""(?:[^"\\]|\\.|""?(?!"))*(?:"{3,})?',  # multi-line basic, which may end with up to 2 quotes of its own
    r"'''(?:[^']|''?(?!'))*(?:'{3,})?",  # multi-line literal, the same
    r'"(?:[^"\\\n]|\\[^\n])*"?',  # basic
    r"'[^'\n]*'?",  # literal
]), re.S)
TOML_ESCAPE = re.compile(r"\\(?:(e)|x([0-9A-Fa-f]{2})|.)", re.S)  # in a basic string: \e and \xHH, or another
TOML_TIME = re.compile(r"\d\d:\d\d(?![\d:.])")  # a time without seconds, after a character that is not of a time
TOML_PLAIN = re.compile(r"""[^"'#\r\n\[\]{},0-9]+|.""", re.S)  # a run that toml_1_0() copies, or a single character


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


def newest_model(home: Path, version: str) -> str:
    return listed_models(home, version)[0]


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
        problems = check_config(home, build, stack) + check_pstack(home, plugin["version"], deadline)
        if problems:
            raise ValueError("\n".join(problems))
    except (OSError, KeyError, ValueError) as exc:
        raise HomeNotReady(f"Worker Codex home is not ready: {exc}\n{setup}\n{login_command(home)}") from exc
    return home


def bypassing_keys(config: dict) -> dict[str, str]:
    """The keys of a checkout's Codex config that keep a run from the kit's permission profiles, with the reasons.

    A non-bare key is quoted, so no key can add a line to a message.
    """
    def key(name: str) -> str:
        return name if TOML_BARE_KEY.fullmatch(name) else json.dumps(name)
    found = {name: reason for name, reason in CHECKOUT_KEYS.items() if name in config}
    profiles = config.get("profiles")
    found |= {f"profiles.{key(name)}.sandbox_mode": f"a run that selects this config profile gets its sandbox_mode, "
                                                     f"and {UNSET_KEYS['sandbox_mode']}"
              for name, profile in (profiles.items() if isinstance(profiles, dict) else ())
              if isinstance(profile, dict) and "sandbox_mode" in profile}
    permissions = config.get("permissions")
    found |= {f"permissions.{name}": f"it changes the {name} permission profile of the worker home"
              for name in (PROFILE, REVIEW_PROFILE) if isinstance(permissions, dict) and name in permissions}
    return found


def checkout_root(folder: Path) -> Path | None:
    """The nearest folder at or above folder that holds .git: the checkout, whose main checkout's trust Codex takes."""
    return next((directory for directory in (folder, *folder.parents) if (directory / ".git").exists()), None)


def project_root(folder: Path, markers: list[str]) -> Path:
    """The folder at which Codex ends its search above folder for .codex folders: the nearest at or above folder that
    holds one of markers, or folder itself.

    os.path.exists() follows links, so where Codex could stop at a broken link, the check looks further up.
    """
    return next((directory for directory in (folder, *folder.parents)
                 if any(os.path.exists(directory / marker) for marker in markers)), folder)


def main_checkout(root: Path) -> Path:
    """The main checkout of a linked worktree at root, whose .git file names its git folder in the main checkout's
    worktrees folder. root itself for any other checkout."""
    dot_git = root / ".git"
    if not dot_git.is_file():
        return root
    named = dot_git.read_text(encoding="utf-8").strip()
    if not named.startswith("gitdir:"):
        raise ValueError(f"{dot_git} names no git folder")
    gitdir = root / named.removeprefix("gitdir:").strip()
    if (gitdir / "commondir").is_file():
        gitdir /= (gitdir / "commondir").read_text(encoding="utf-8").strip()
    return gitdir.resolve().parent


def trust_entries(projects: object) -> dict[Path, tuple[str, bool]]:
    """The folders that the [projects] of a home's config.toml name, each with its key and whether it is trusted.
    Where several keys name one folder, a trusted one wins.

    Codex runs with a key that names no folder: ~user/folder for an account that does not exist, for which Path raises
    RuntimeError, or a path with a NUL, for which it raises ValueError. Such a key cannot name the run's folder.
    """
    entries: dict[Path, tuple[str, bool]] = {}
    for key, settings in (projects.items() if isinstance(projects, dict) else ()):
        level = settings.get("trust_level") if isinstance(settings, dict) else None
        if level not in ("trusted", "untrusted"):
            continue
        try:
            path = Path(key).expanduser()
            folder = path.resolve() if path.is_absolute() else None
        except (RuntimeError, ValueError):
            continue
        if folder is not None and not entries.get(folder, ("", False))[1]:
            entries[folder] = (key, level == "trusted")
    return entries


def trusting_key(entries: dict[Path, tuple[str, bool]], places: list[Path]) -> str | None:
    """The [projects] key that makes Codex trust a config in places[0], or None.

    places are the config's folder, the project root and the main checkout. Codex takes the first that the home names,
    trusted or not. Where it names none of them, the trust of the nearest named folder above one counts, so the check
    errs toward a refusal.
    """
    named = next((entries[place] for place in places if place in entries), None)
    if named is None:
        above = (next((entries[d] for d in place.parents if d in entries), None) for place in places)
        named = next((entry for entry in above if entry and entry[1]), None)
    return named[0] if named and named[1] else None


def loaded_configs(home_config: dict, folder: Path) -> list[tuple[Path, str]]:
    """The .codex/config.toml files that Codex loads for a run in folder under a home's config, each with the
    [projects] key that trusts it.

    Codex looks in each folder from the project root down to folder (project_root()), and trusts a config by its
    folder, the project root or the main checkout (trusting_key()).
    """
    markers = home_config.get("project_root_markers", ROOT_MARKERS)
    if not isinstance(markers, list) or not all(isinstance(marker, str) for marker in markers):
        raise ValueError("project_root_markers must be a list of strings")
    folder = folder.resolve()  # Codex looks above the run's real folder
    root = project_root(folder, markers)
    checkout = checkout_root(folder)
    main = [main_checkout(checkout).resolve()] if checkout else []
    entries = trust_entries(home_config.get("projects"))
    loaded = []
    for directory in reversed((folder, *folder.parents)):
        config = directory / ".codex/config.toml"
        if directory.is_relative_to(root) and os.path.lexists(config):
            if key := trusting_key(entries, [directory, root, *main]):
                loaded.append((config, key))
    return loaded


def toml_1_0(text: str) -> str:
    """text, a TOML 1.1 document, as the TOML 1.0 document with the same content, which tomllib reads.

    TOML 1.1 adds newlines, comments and a comma after the last pair in an inline table, the escapes \\e and \\xHH in
    a basic string, and times without seconds. An inline table's newlines move to the end of its line, so the lines
    after it keep their numbers. Each quote, bracket and brace stays. Where the result reads but Codex refuses the
    text, such as for a control character in a comment in an inline table, Codex does not start.
    """
    def escape(match: re.Match) -> str:
        return "\\u001b" if match[1] else f"\\u00{match[2]}" if match[2] else match[0]

    def before(k: int) -> int:
        """The index of the last element of out before k that is not a space or tab."""
        k -= 1
        while k >= 0 and not out[k].strip(" \t"):
            k -= 1
        return k

    out: list[str] = []
    brackets: list[str] = []  # the open arrays and inline tables, innermost last
    tables = moved = 0  # the open inline tables, and the newlines taken from them on the current line
    i = 0
    while i < len(text):
        c = text[i]
        if c in "\"'":
            end = TOML_STRING.match(text, i).end()
            out.append(TOML_ESCAPE.sub(escape, text[i:end]) if c == '"' else text[i:end])
        elif c == "#":
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            if not tables:
                out.append(text[i:end])
        elif c == "\n" or text.startswith("\r\n", i):
            end = i + 1 + (c == "\r")
            if tables:
                out.append(" ")
                moved += 1
            else:
                out.append(text[i:end] + "\n" * moved)
                moved = 0
        elif c in "[{":
            end = i + 1
            brackets.append(c)
            tables += c == "{"
            out.append(c)
        elif c in "]}":
            end = i + 1
            if brackets and brackets.pop() == "{":
                tables -= 1
                comma = before(len(out))
                if c == "}" and out[comma] == "," and out[before(comma)] not in ("{", ","):
                    out[comma] = ""
            out.append(c)
        elif (time := TOML_TIME.match(text, i)) and (i == 0 or text[i - 1] not in "0123456789:+-"):
            end = time.end()
            out.append(time[0] + ":00")
        else:
            end = TOML_PLAIN.match(text, i).end()
            out.append(text[i:end])
        i = end
    return "".join(out) + "\n" * moved


def loads_toml_1_1(text: str) -> dict:
    """Parse TOML 1.1, which Codex reads. tomllib reads TOML 1.0, so text that it refuses it reads again as
    toml_1_0() gives it, and an error is then that of the converted text."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return tomllib.loads(toml_1_0(text))


def read_checkout_config(config: Path) -> dict:
    """Parse a .codex/config.toml that a checkout controls, without reading a file outside the checkout or more than
    CHECKOUT_CONFIG_MAX bytes.

    The coordinator runs outside any sandbox. A PR can make .codex or the file a link to any file of the machine, whose
    keys would reach the refusal, or to a pipe, whose read could wait forever. Raise ValueError, naming none of the
    content, for a link, a file that is not regular, a larger one, or one that nests too deeply to parse.
    """
    if config.parent.is_symlink() or config.is_symlink():
        raise ValueError("it is a symbolic link")
    # Opening a pipe without O_NONBLOCK waits for a writer.
    with open(os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("it is not a regular file")
        data = file.read(CHECKOUT_CONFIG_MAX + 1)
    if len(data) > CHECKOUT_CONFIG_MAX:
        raise ValueError(f"it is larger than {CHECKOUT_CONFIG_MAX} bytes")
    try:
        return loads_toml_1_1(data.decode("utf-8"))
    except RecursionError as exc:  # tomllib recurses once for each nested array or inline table
        raise ValueError("it nests too deeply to parse") from exc


def require_profiles_apply(folder: Path, *checkouts: Path, home: Path | None = None) -> None:
    """Refuse a Codex run in folder when a .codex/config.toml that Codex loads for it, under the worker home that the
    run uses, sets a key of bypassing_keys(). The message names each file and key, and no value.

    folder is the worktree of a launch or fix round or the clone of a review. checkouts are the folders in which the
    coordinator runs git: Codex loads nothing there. Without home, the check reads the home that stack.toml names.
    """
    try:
        home = worker_home() if home is None else home
        loaded = loaded_configs(tomllib.loads((home / "config.toml").read_text(encoding="utf-8")), folder)
    # RuntimeError holds tomllib's RecursionError and, before Python 3.13, Path.resolve()'s error for a link loop. A
    # launch removes its new worktree on HomeNotReady alone.
    except (OSError, ValueError, RuntimeError) as exc:
        raise HomeNotReady(f"cannot check which configs the worker Codex home lets Codex load for a run in {folder}: "
                           f"{exc}\n{setup_command()}") from exc
    problems = []
    for config, project in loaded:
        trusted = f"trusted by [projects.{json.dumps(project)}]"
        try:
            found = bypassing_keys(read_checkout_config(config))
        except (OSError, ValueError) as exc:
            problems.append(f"cannot read {config}, {trusted}: {exc}")
            continue
        if found:
            problems += [f"{config}, {trusted}, sets:", *(f"{key}: {reason}" for key, reason in found.items())]
    if problems:
        raise HomeNotReady("\n".join([
            f"The worker Codex home's {home / 'config.toml'} lets Codex load these configs for a run in {folder}. "
            f"They must not keep the run from the {PROFILE} and {REVIEW_PROFILE} permission profiles.",
            *problems,
            "Remove these keys or files, or the trust from the worker home's config.toml."]))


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
