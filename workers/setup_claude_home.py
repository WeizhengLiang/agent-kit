"""Prepare the configured worker Claude home and print its one-time login command.

Claude workers run with CLAUDE_CONFIG_DIR set to this home, so the owner's ~/.claude settings,
plugins, skills and rules stay out of worker runs.
"""

import argparse
import errno
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from contextlib import contextmanager, suppress
from pathlib import Path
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
# `claude plugin` writes below these paths, so none of them may link out of the home.
ENTRIES = (".claude.json", "settings.json", "rules", "skills", "slots", f"plugins/cache/{MARKETPLACE}/pstack",
           f"plugins/marketplaces/{MARKETPLACE}", "plugins/known_marketplaces.json", "plugins/installed_plugins.json")
SLOT_POLL_S = 5.0
# A logged-in run with claude.ai skill sync on downloads the account's skills to skills/synced.
# With sync off, Claude Code moves them to skills/.trash and never loads them from there.
SYNCED_SKILLS, TRASH = "synced", ".trash"
REAL_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# What `claude auth status` reports for the worker home's own subscription login.
LOGIN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}
# Variables that would replace that login with other credentials or another provider.
AUTH_OVERRIDES = re.compile(r"ANTHROPIC_|CLAUDE_CODE_USE_|CLAUDE\w*(TOKEN|KEY|OAUTH|AUTH|CREDS)")
# The only launcher variables that a worker run gets. Any other one can carry a credential: Git settings such as
# an http.extraHeader in GIT_CONFIG_COUNT, GIT_CONFIG_KEY_<n> and GIT_CONFIG_VALUE_<n> or in GIT_CONFIG_PARAMETERS,
# the SSH agent's socket, a token, or another login or provider for Claude Code. The LC_ names are the locale
# categories, so a launcher variable such as LC_TOKEN stays out.
PASSED = re.compile(r"HOME|USER|LOGNAME|SHELL|PATH|TMPDIR|TERM|LANG|TZ|XDG_(CONFIG|CACHE|DATA|STATE)_HOME|UV_CACHE_DIR"
                    r"|LC_(ALL|COLLATE|CTYPE|MESSAGES|MONETARY|NUMERIC|TIME"
                    r"|ADDRESS|IDENTIFICATION|MEASUREMENT|NAME|PAPER|TELEPHONE)")
HOME_VARS = ("CLAUDE_CONFIG_DIR", "CMUX_CLAUDE_HOOKS_DISABLED")  # what environ() sets
# Credential stores under ~ that a worker must not read. The login keychain holds the gh token.
SECRET_DIRS = (".ssh", ".config/gh", "Library/Keychains", *stack_home.PERSONAL_HOMES)
SECRET_FILES = (".git-credentials", ".config/git/credentials", ".netrc", ".claude.json")
# A word of a credential helper command that the shell passes on once it removes quotes and backslashes: characters
# that are never shell syntax, backslash escapes, single quotes, and double quotes without $, ` or \ in them.
SHELL_WORD = re.compile(r"""(?:[\w@%+=:,./~-]|\\.|'[^']*'|"[^"$`\\]*")+""")
QUOTED = re.compile(r"""\\(.)|'([^']*)'|"([^"]*)"|([^\\'"])""", re.DOTALL)
# Why the kit refuses any other credential helper. It never quotes the helper, which can hold a token.
UNCLEAR_HELPER = ("the kit cannot tell where this credential helper keeps logins, such as a file of its own that a "
                  "worker could read. It knows only git's store as store --file <absolute path>, osxkeychain or "
                  "!gh auth git-credential, each as one command without git aliases or shell syntax other than quotes")
# Why the kit refuses an http.extraHeader in a file of git's settings. It never quotes the header.
HEADER_IN_FILE = ("git sends this header with each request, so it can hold a login, such as an Authorization header, "
                  "and a worker can read the file. Remove it and keep the login in a credential helper")
# What the path of a Read rule cannot hold as it is. Claude Code reads it as a gitignore pattern, in which * ? [ and \
# stand for other characters, and the Bash sandbox reads the same rules with its own patterns, which can add ] { and }.
# A rule ends at a parenthesis, and a pattern at a line break, and drops the spaces at its end.
UNRULY = re.compile(r"[*?\[\]{}\\()\x00-\x1f\x7f]|\s$")
SANDBOX = {
    "enabled": True,
    "failIfUnavailable": True,
    "autoAllowBashIfSandboxed": True,
    "allowUnsandboxedCommands": False,
    "network": {"allowedDomains": ["*"]},
}


def worker_home(stack: dict | None = None) -> Path:
    return stack_home.worker_home(stack, "worker_claude_home", ENTRIES)


def max_workers(stack: dict) -> int:
    value = stack.get("claude_max_workers")
    if type(value) is not int or value < 1:
        raise ValueError("claude_max_workers must be a positive integer")
    return value


def environ(home: Path) -> dict[str, str]:
    """The environment of a setup or readiness claude command in the worker home. Only the home's own login applies.

    These commands keep the rest of the launcher's environment, which fetching the marketplace can need.
    The cmux terminal's claude wrapper would otherwise merge its notification hooks into the run's settings.
    """
    env = {key: value for key, value in os.environ.items() if not AUTH_OVERRIDES.match(key)}
    return env | {"CLAUDE_CONFIG_DIR": str(home), "CMUX_CLAUDE_HOOKS_DISABLED": "1"}


def passed_environ() -> dict[str, str]:
    """The launcher variables that a worker run keeps. AUTH_OVERRIDES matches none of them."""
    return {key: value for key, value in os.environ.items() if PASSED.fullmatch(key)}


def run_environ(home: Path) -> dict[str, str]:
    """The environment of a worker run in the home: only the PASSED launcher variables and those environ() sets."""
    own = environ(home)
    return passed_environ() | {key: own[key] for key in HOME_VARS}


def git_config(folder: str | Path = "/", env: dict[str, str] | None = None,
               deadline: float = math.inf) -> list[tuple[str, str, str]]:
    """git's settings in folder, with env or else the launcher's environment, as (origin, key, value).

    Outside a repository they come from the system and global files, the files those include, and the environment.
    In a repository git adds the repository's own settings and the files that its conditional includes name.
    The origin is what `git config --show-origin` prints, such as file:<path> or command line:.
    The legacy GIT_CONFIG makes `git config` read only the file it names, but git's other commands, such as fetch,
    ignore it. So the query leaves it out.
    """
    env = {key: value for key, value in (os.environ if env is None else env).items() if key != "GIT_CONFIG"}
    try:
        listing = subprocess.run(["git", "config", "--null", "--list", "--show-origin"], cwd=folder, env=env,
                                 capture_output=True, check=True, timeout=stack_home.budget(deadline))
    except (OSError, subprocess.SubprocessError) as exc:
        stderr = os.fsdecode(getattr(exc, "stderr", None) or b"").strip()
        raise ValueError(f"cannot read git's settings: {stderr or exc}") from exc
    fields = os.fsdecode(listing.stdout).split("\0")
    return [(origin, *entry.partition("\n")[::2]) for origin, entry in zip(fields[::2], fields[1::2])]


def shell_words(command: str) -> list[tuple[str, str]] | None:
    """Each word of command, as written and as the shell passes it on.

    None when the shell would do more than split the command at spaces and tabs and remove quotes and backslashes:
    expand a variable, run another command, redirect, match file names and the like.
    """
    if "\n" in command or SHELL_WORD.sub("", command).strip(" \t"):
        return None
    return [(raw, "".join(next(part for part in match.groups() if part is not None) for match in QUOTED.finditer(raw)))
            for raw in SHELL_WORD.findall(command)]


def store_file(helper: str, aliases: set[str] = frozenset()) -> str | None:
    """The absolute path of the file that this credential helper value keeps logins in, when the settings must deny it.

    None for an empty value, which drops the helpers before it, for git's store without --file, which uses the
    default files that the settings always deny, and for the keychain helper and gh, whose stores the settings deny.
    git runs `git credential-<helper>`, the helper itself when it is an absolute path, or the command after a "!",
    through the shell. Raise ValueError for any other helper, which can keep logins in a file of its own:
    git-credential-netrc reads the file that its -f names, for example. Also raise it when the shell would do more
    than remove quotes and backslashes and expand a ~ that starts a word, when the helper runs one of git's aliases,
    or when the store's file cannot be told. The message never quotes the helper.
    """
    if not helper:
        return None
    command = helper[1:] if helper.startswith("!") else helper if helper.startswith("/") else f"git credential-{helper}"
    unclear = ValueError(UNCLEAR_HELPER)
    words = shell_words(command)
    if not words:
        raise unclear
    values = [value for _, value in words]
    program = Path(values[0]).name if "=" not in values[0] else ""  # a word with = can set a variable
    if program == "gh" and values[1:] == ["auth", "git-credential"]:
        return None
    if program == "git" and values[1:2] and values[1].startswith("credential-") and values[1].lower() not in aliases:
        name, args = values[1].removeprefix("credential-"), words[2:]  # an alias could run any command
    elif program.startswith("git-credential-"):
        name, args = program.removeprefix("git-credential-"), words[1:]
    else:
        raise unclear
    if name == "osxkeychain" and not args:
        return None
    if name != "store":
        raise unclear
    path = None
    while args:
        _, value = args.pop(0)
        if value == "--file" and args:
            raw, path = args.pop(0)
            if raw.startswith("~"):  # the shell expands a ~ alone or before a / at the start of a word
                if raw != "~" and not raw.startswith("~/"):
                    raise unclear
                path = os.path.expanduser(path)
        elif value.startswith("--file="):  # the shell leaves a ~ after = as it is
            path = value.removeprefix("--file=")
        else:
            raise unclear
    if path is not None and not os.path.isabs(path):  # relative to the repository that git runs in
        raise unclear
    return path


def credential_stores(folder: str | Path = "/", deadline: float = math.inf) -> list[str]:
    """The files of the stores that git's credential helpers name in folder, for github.com or any other host.

    Both the launcher's git and a worker run's git count. A worker run's git lacks the launcher's other variables,
    such as GIT_CONFIG_GLOBAL, so it can read other files. Raise ValueError for a helper that store_file() refuses,
    and for an http.extraHeader that a file of git's settings holds, for any host: a worker can read the file. A
    header that only the launcher's environment sets never reaches a worker run. The error names the setting and
    where git read it, but not its value.
    """
    files = []
    for env in (None, passed_environ()):
        entries = git_config(folder, env, deadline)
        aliases = {key.removeprefix("alias.") for _, key, _ in entries if key.startswith("alias.")}
        for origin, key, value in entries:
            # A URL in the key can hold a password too.
            setting = f"{re.sub(r'(?<=://)[^/@]*@', '…@', key)} ({origin.removesuffix(':')})"
            if key.startswith("http.") and key.endswith(".extraheader") and value and origin.startswith("file:"):
                raise ValueError(f"{setting}: {HEADER_IN_FILE}")  # an empty value drops the headers before it
            if key.startswith("credential.") and key.endswith(".helper"):
                try:
                    files.append(store_file(value, aliases))
                except ValueError as exc:
                    raise ValueError(f"{setting}: {exc}") from None
    return list(dict.fromkeys(file for file in files if file))


def rooted(path: str | Path) -> str:
    """The absolute path as the target of a Read rule, which starts it with //.

    Raise ValueError for a path that the rule cannot hold as it is. Claude Code's file tools and the Bash sandbox
    read the rule's path as a pattern, so the kit refuses it rather than write escapes that one of them could read
    in another way.
    """
    absolute = str(Path(path).expanduser().absolute())
    if UNRULY.search(absolute):
        raise ValueError(f"a Read rule cannot name {absolute!r} as it is: its characters * ? [ ] {{ }} \\ ( ), a "
                         "control character or a space at its end could make the rule miss it. Use a path without them")
    return f"/{absolute}"


def require_denied_stores(*folders: Path, deadline: float = math.inf) -> None:
    """Refuse a worker run when git in one of folders names a credential store that the worker home does not deny, or
    reads an extra header from a file (credential_stores()).

    The folders are the run's own and the checkout in which the coordinator fetches. The home's settings deny the
    stores that git names outside any repository. In a folder git also reads the repository's own settings and the
    files that its conditional includes name, such as includeIf "gitdir:…" or "onbranch:…". A linked worktree has
    its own branch and git folder, so they can differ from the checkout's.
    """
    for folder in folders:
        try:
            settings = json.loads((worker_home() / "settings.json").read_text(encoding="utf-8"))
            denied = set(settings["permissions"]["deny"])
            readable = [store for store in credential_stores(folder, deadline)
                        if f"Read({rooted(store)})" not in denied]
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise HomeNotReady(f"cannot check git's credential stores in {folder}: {exc}\n{setup_command()}") from exc
        if readable:
            raise HomeNotReady(f"git in {folder} names credential stores that the worker Claude home does not deny: "
                               f"{readable}. Name them in git's global settings and run setup again, or remove them."
                               f"\n{setup_command()}")


def guard_denies() -> list[str]:
    """Deny the commands that the Codex guard forbids, with and without arguments."""
    patterns = re.findall(r'prefix_rule\(pattern=(\[[^]]*\]), decision="forbidden"\)',
                          GUARD.read_text(encoding="utf-8"))
    return [rule for words in patterns for prefix in [" ".join(json.loads(words))]
            for rule in (f"Bash({prefix})", f"Bash({prefix} *)")]


def read_denies(stack: dict, deadline: float = math.inf) -> list[str]:
    """Read rules cover Claude's file tools and the Bash sandbox alike. A `//` rule is an absolute path.

    git and gh look for their stores under XDG_CONFIG_HOME and GH_CONFIG_DIR when the launcher sets them, and
    git's store helper keeps logins in the file that its --file names. So a home set up under other values or
    other git settings fails the readiness check. require_denied_stores() checks a run's folder.
    """
    rooted("~")  # Claude Code puts HOME in place of the ~ that starts a rule
    folders = [f"~/{name}" for name in SECRET_DIRS]
    files = [f"~/{name}" for name in SECRET_FILES]
    if config := os.environ.get("XDG_CONFIG_HOME"):
        folders.append(f"{rooted(config)}/gh")
        files.append(f"{rooted(config)}/git/credentials")
    if gh := os.environ.get("GH_CONFIG_DIR"):
        folders.append(rooted(gh))
    if "worker_codex_home" in stack:
        folders.append(rooted(stack_home.worker_home(stack)))
    files += [rooted(store) for store in credential_stores(deadline=deadline)]
    return [f"Read({folder}/**)" for folder in folders] + [f"Read({name})" for name in files]


def policy(stack: dict, deadline: float = math.inf) -> dict:
    """The worker home's whole settings.json. Workers run Bash in the sandbox without prompts.

    The run adds the worktree and the uv cache at launch, so the home grants no other directory.
    `claude plugin` writes the two plugin keys for the pinned pstack. Any other key, such as env or hooks,
    could restore a credential or run a command, so the readiness check refuses it.
    """
    row = stack_home.pinned_row(stack, tool="pstack", kind="plugin")
    return {
        "sandbox": SANDBOX,
        "permissions": {"defaultMode": "acceptEdits", "allow": ["Bash"],
                        "deny": guard_denies() + read_denies(stack, deadline)},
        "autoMemoryEnabled": False,
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        "enabledPlugins": {PSTACK: True},
        "extraKnownMarketplaces": {
            MARKETPLACE: {"source": {"source": "git", "url": row["source"], "ref": row["marketplace_ref"]}}},
    }


def claude_cli(home: Path, *args: str, check: bool = True, deadline: float = math.inf) -> str:
    result = subprocess.run(["claude", *args], cwd=home, env=environ(home), check=check,
                            capture_output=True, text=True, timeout=stack_home.budget(deadline))
    return result.stdout


def check_plugins(home: Path, version: str, deadline: float = math.inf) -> list[str]:
    try:
        plugins = json.loads(claude_cli(home, "plugin", "list", "--json", deadline=deadline))
        enabled = {p["id"]: p.get("version") for p in plugins if p.get("enabled")}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, ValueError) as exc:
        return [f"pstack: cannot check installation in {home}: {exc}"]
    problems = [] if enabled.get(PSTACK) == version else [
        f"pstack: pinned {version}, active in {home}: {enabled.get(PSTACK) or 'none'}"]
    problems += [f"plugin {name} is enabled in {home}; the worker home holds only pstack"
                 for name in sorted(enabled) if name != PSTACK and not name.endswith("@builtin")]
    with opened(home) as home_fd:
        return problems + check_skills(home, home_fd)


@contextmanager
def opened(path: Path, folder: int | None = None):
    """Yield a descriptor of a real folder. Work relative to it stays in this folder when a parent folder is replaced."""
    fd = os.open(path, REAL_FOLDER, dir_fd=folder)
    try:
        yield fd
    finally:
        os.close(fd)


def check_skills(home: Path, home_fd: int, remove: tuple[str, ...] = ()) -> list[str]:
    """The one rule for the home's skills path in readiness and setup. Setup first removes the real folders in remove.

    A missing path is fine. Claude Code makes a real folder and loads each entry in it except a real .trash folder.
    A file or a link in its place is not Claude Code's, even a link inside the home. Names must match exactly:
    on a case-insensitive file system, a lookup of synced also finds Synced.
    """
    try:
        skills = os.open("skills", REAL_FOLDER, dir_fd=home_fd)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno not in (errno.ENOTDIR, errno.ELOOP):  # what a file or a link gives
            raise
        return [f"{home / 'skills'} must be a real folder, not a link or a file"]
    try:
        with os.scandir(skills) as entries:
            folders = {entry.name: entry.is_dir(follow_symlinks=False) for entry in entries}
        for name in remove:
            if folders.get(name):
                shutil.rmtree(name, dir_fd=skills)
                del folders[name]
    finally:
        os.close(skills)
    loaded = sorted(name for name, folder in folders.items() if not (name == TRASH and folder))
    return [f"{home / 'skills'} holds user skills {loaded}; the worker home holds only pstack"] if loaded else []


def check_files(home: Path, stack: dict, deadline: float = math.inf) -> list[str]:
    problems, expected = [], policy(stack, deadline)
    try:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
        # Compare as JSON text. In Python 0 == False and 1 == True, but Claude Code reads the JSON types.
        if json.dumps(settings, sort_keys=True) != json.dumps(expected, sort_keys=True):
            extra = sorted(set(settings) - set(expected)) if isinstance(settings, dict) else []
            try:
                denied = set(settings["permissions"]["deny"])
            except (TypeError, KeyError):
                denied = set()
            missing = [rule for rule in expected["permissions"]["deny"] if rule not in denied]
            problems.append(f"{home / 'settings.json'}: differs from the kit's settings"
                            + (f", unexpected keys {extra}" if extra else "")
                            + (f", lacks deny rules {missing}" if missing else ""))
    except (OSError, ValueError) as exc:
        problems.append(f"cannot read {home / 'settings.json'}: {exc}")
    try:
        if (home / RULE).read_bytes() != TEMPLATE.read_bytes():
            problems.append(f"{home / RULE} differs from {TEMPLATE}")
    except OSError as exc:
        problems.append(f"cannot read {home / RULE}: {exc}")
    return problems


def check_login(home: Path, deadline: float = math.inf) -> list[str]:
    try:
        status = json.loads(claude_cli(home, "auth", "status", "--json", check=False, deadline=deadline))
        found = {key: status.get(key) for key in LOGIN}
    except (OSError, subprocess.SubprocessError, AttributeError, ValueError) as exc:
        return [f"cannot check the login in {home}: {exc}"]
    if found == LOGIN:
        return []
    if found["loggedIn"] is not True:
        return [f"not logged in to {home}"]
    return [f"{home} must use its own claude.ai login, not authMethod {found['authMethod']} "
            f"with apiProvider {found['apiProvider']}"]


def login_command(home: Path) -> str:
    return f"CLAUDE_CONFIG_DIR={shlex.quote(str(home))} claude auth login"


def setup_command() -> str:
    return f"cd {shlex.quote(str(KIT))} && uv run python workers/setup_claude_home.py"


def require_ready_home(*, deadline: float = math.inf) -> Path:
    setup = setup_command()
    try:
        stack = stack_home.load_stack()
        home = worker_home(stack)
    except (OSError, ValueError) as exc:
        raise HomeNotReady(f"{exc}\n{setup}\nUse the worker login command printed by setup.") from exc
    try:
        if not home.is_dir():
            raise ValueError(f"missing {home}")
        version = stack_home.pinned_row(stack, tool="pstack", kind="plugin")["version"]
        problems = (check_files(home, stack, deadline) + check_plugins(home, version, deadline)
                    + check_login(home, deadline))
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


def write_atomic(folder: int, name: str, content: bytes) -> None:
    """Replace the file name in the folder that this descriptor holds in one step."""
    staged = f".{name}.{os.urandom(8).hex()}"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
        os.replace(staged, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(staged, dir_fd=folder)
        raise


def prepare(stack: dict) -> Path:
    home = worker_home(stack)
    row = stack_home.pinned_row(stack, tool="pstack", kind="plugin")
    source, ref, version = row["source"], row["marketplace_ref"], row["version"]
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{40}", ref):
        raise ValueError("pstack marketplace_ref must be a 40-character commit SHA")

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A claude command can replace the home or a parent folder after worker_home() checked them.
    # The writes and the skill removal work in the home that this descriptor holds.
    with opened(home) as home_fd:
        markets = {m["name"]: m for m in json.loads(claude_cli(home, "plugin", "marketplace", "list", "--json"))}
        previous = markets.get(MARKETPLACE)
        # Claude Code refuses to register a marketplace again from a different ref.
        if previous and (previous.get("url"), previous.get("ref")) != (source, ref):
            claude_cli(home, "plugin", "marketplace", "remove", MARKETPLACE, "--json")
        claude_cli(home, "plugin", "marketplace", "add", f"{source}#{ref}", "--json")
        markets = {m["name"]: m for m in json.loads(claude_cli(home, "plugin", "marketplace", "list", "--json"))}
        manifest = (Path(markets[MARKETPLACE]["installLocation"])
                    / "harness/pstack/claude-code/.claude-plugin/plugin.json")
        available = json.loads(manifest.read_text(encoding="utf-8"))["version"]
        if available != version:
            raise ValueError(f"pstack: pinned {version}, marketplace provides {available}")
        claude_cli(home, "plugin", "install", PSTACK, "--json")
        # With the policy in place, Claude Code no longer enables the claude.ai plugins that an earlier run synced.
        with suppress(FileExistsError):
            os.mkdir(RULE.parent, 0o700, dir_fd=home_fd)
        with opened(RULE.parent, home_fd) as rules:
            write_atomic(rules, RULE.name, TEMPLATE.read_bytes())
        write_atomic(home_fd, "settings.json", (json.dumps(policy(stack), indent=2) + "\n").encode())
        # check_plugins checks the skills path again, so it runs only when the skills pass.
        problems = check_skills(home, home_fd, remove=(SYNCED_SKILLS, TRASH)) or check_plugins(home, version)
    if problems:
        raise ValueError("\n".join(problems))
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
