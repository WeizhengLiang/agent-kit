"""Set up agent-kit on this machine and print one checklist line per item.

`/agent-kit:setup` runs this file from the plugin. Every hub records the kit's path, so the kit lives in a
stable checkout that setup clones once and then pulls. The plugin's copy hands over to the checkout's copy,
so the steps always match the kit's own scripts. Setup runs each step that needs no person and stops at the
first item that needs the person: an answer, a login or a fix.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

KIT_URL = "https://github.com/WeizhengLiang/agent-kit.git"
KIT = Path.home() / ".agent-kit/agent-kit"
ANSWERS = KIT.parent / "setup.json"  # workers/new_hub.py reads the engines, and /new-project the hub folder
ENGINES = ("claude", "claude,codex")
VISIBILITIES = ("public", "private")
QUESTIONS = {
    "hubs": "--hubs DIR (default ~/dev)",
    "engines": "--engines claude|claude,codex (default claude)",
    "repo": "--repo OWNER/NAME (default {owner}/my-project)",
    "visibility": "--visibility public|private (default public)",
}
MINIMUMS = {"python3": "3.11", "git": "2.38"}  # the hub commands run these by name from the person's shell
SHELL_PATH = os.environ.get("AGENT_KIT_SHELL_PATH")  # the shell's PATH, before `uv run` put its Python first
SELF_UPDATING = {"claude-code"}  # Claude Code updates itself, so a version at or above its pin is done.
INSTALL = {
    "claude-code": "claude install {version}",
    "codex": "npm install -g @openai/codex@{version}",
    "uv": "curl -LsSf https://astral.sh/uv/{version}/install.sh | sh",
    "python3": "uv python install --default",
    "git": "install git from https://git-scm.com/downloads",
}
ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError)
UPDATED = "AGENT_KIT_UPDATE_STATUS"  # how update_kit.py ended in this run, also for the copy that hand_over() starts


@dataclass
class Item:
    label: str
    check: Callable[[], str | None]  # the problem, or None when done
    fix: Callable[[], None] | None = None  # the repair that needs no person
    command: str | None = None  # the one command that only the person may run, such as a login. It fixes a
    # problem that `check` returns. A check or fix that raises needs another fix, so setup shows the error instead.
    ask: str | None = None  # the answers this item waits for
    blocks: bool = True  # a tool at another version is reported but does not stop the steps after it


class Failed(str):
    """The error of a step that raised, which the item's command does not fix."""


def run(*args, cwd=None, env=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True,
                          env=os.environ | {"GIT_TERMINAL_PROMPT": "0"} | (env or {})).stdout


def detail(exc):
    if isinstance(exc, subprocess.CalledProcessError):
        return (exc.stderr or exc.stdout or "").strip() or f"{shlex.join(map(str, exc.cmd))} exited {exc.returncode}"
    return str(exc)


def attempt(step):
    try:
        return step()
    except ERRORS as exc:
        return Failed(detail(exc))


def refresh_kit(url):
    """Clone the kit once. Later, fast-forward it on main, or update it and every project when there is a project."""
    if not (KIT / ".git").exists():
        KIT.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--quiet", url, str(KIT))
        return None
    origin = run("git", "remote", "get-url", "origin", cwd=KIT).strip()
    if origin != url:
        return f"{KIT} has origin {origin}, expected {url}"
    branch = run("git", "branch", "--show-current", cwd=KIT).strip()
    if branch != "main":
        return f"{KIT} is on {branch or 'a detached HEAD'}, expected main"
    if not (KIT.parent / "hubs.toml").is_file():
        run("git", "pull", "--quiet", "--ff-only", cwd=KIT)
    elif UPDATED not in os.environ:
        with TemporaryDirectory() as newest:  # the checkout can be from before the script, and only the script may pull
            run("git", "clone", "--quiet", "--branch=main", "--depth=1", url, newest)
            done = subprocess.run([sys.executable, f"{newest}/workers/update_kit.py", "--kit", str(KIT)],
                                  capture_output=True, text=True)
        if done.returncode not in (0, 3):
            return (done.stderr or done.stdout).strip()
        print(done.stdout, flush=True)  # hand_over() would lose what is not flushed
        os.environ[UPDATED] = str(done.returncode)
    return None


def hand_over():
    own = KIT / "plugin/setup.py"
    if own.is_file() and own.read_bytes() != Path(__file__).read_bytes():
        os.execv(sys.executable, [sys.executable, str(own), *sys.argv[1:]])


def record(args, new_hub):
    """Merge this run's answers into the saved ones. Write only a change, so a rerun writes nothing."""
    saved = json.loads(ANSWERS.read_text(encoding="utf-8")) if ANSWERS.is_file() else {}
    given = {"engines": args.engines, "repo": args.repo, "visibility": args.visibility}
    if args.hubs:
        given["hubs"] = str(Path(args.hubs).expanduser().resolve())
    if args.repo:
        new_hub.repo_name(args.repo)
    answers = saved | {key: value for key, value in given.items() if value}
    if answers != saved:
        ANSWERS.write_text(json.dumps(answers, indent=2) + "\n", encoding="utf-8")
    return answers


def version_text(*cmd, path=None):
    env = None if path is None else os.environ | {"PATH": path}
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True, env=env)
    return (done.stdout + done.stderr).strip()


def numbers(version):
    return tuple(map(int, version.split(".")))


def tool_item(name, cmd, want, hint, minimum=False, path=None):
    """One tool line: version `want` exactly, or with `minimum`, `want` or later and the installed version.

    A tool that is not installed, or cannot run, blocks the steps after it, which need it. Another version is
    reported and does not block. An exact pin matches as in `checks/stack_check.py --installed`: one token of
    the version output. `path` is the search path for the tool, by default PATH.
    """
    label = f"{name} {want}" + (" or later" if minimum else "")
    if shutil.which(cmd[0], path=path) is None:
        return Item(label, lambda: f"not installed. Install: {hint}")
    try:
        output = version_text(*cmd, path=path)
    except ERRORS as exc:
        problem = f"cannot run {cmd[0]}: {' '.join(detail(exc).splitlines())}. Install: {hint}"
        return Item(label, lambda: problem)
    if minimum:
        found = re.search(r"\d+(?:\.\d+)+", output)
        done = found is not None and numbers(found[0]) >= numbers(want)
        label += f" ({found[0]} installed)" if found else ""
    else:
        done = want in {token.removeprefix("v") for token in re.split(r"[\s(),;]+", output) if token}
    problem = None if done else f"found {output.splitlines()[0] if output else 'no version'}. Install: {hint}"
    return Item(label, lambda: problem, blocks=False)


def install_hint(row):
    return INSTALL.get(row["tool"], "install {tool} {version} from {source}").format(
        tool=row["tool"], version=row["version"].removeprefix("v"), source=row["source"])


def tool_items(stack, codex):
    rows = {}
    for row in stack.get("row", []):
        if row.get("kind") == "cli" and (codex or row.get("tool") != "codex"):
            rows.setdefault(row["tool"], row)
    items = []
    for tool, row in rows.items():
        want = row["version"].removeprefix("v")
        items.append(tool_item(tool, shlex.split(row["version_cmd"]), want, install_hint(row),
                               minimum=tool in SELF_UPDATING))
    return items + [tool_item(name, [name, "--version"], least, INSTALL[name], minimum=True, path=SHELL_PATH)
                    for name, least in MINIMUMS.items()]


def step_items(answers, new_hub, claude, codex):
    stack = codex.load_stack()
    pstack = codex.pinned_row(stack, tool="pstack", kind="plugin")["version"]
    claude_home = claude.worker_home(stack)

    def kit_script(*args):
        run(sys.executable, str(KIT / args[0]), *args[1:])

    def gh_login():
        try:
            run("gh", "auth", "status")
        except ERRORS as exc:
            return detail(exc).splitlines()[0]
        return None

    def gh_workflow_scope():
        """A new repo's first push adds .github/workflows, which GitHub refuses over HTTPS from a token without
        the workflow scope. An SSH push does not use the token, and a fine-grained token lists no scopes.

        The check raises when it cannot see the token's scopes, so setup asks for a refresh only for a scope that
        it saw missing. A gh without these flags needs the pinned gh, because a refresh adds no flags."""
        try:
            status = json.loads(run("gh", "auth", "status", "--active", "--hostname", "github.com", "--json", "hosts"))
        except subprocess.CalledProcessError as exc:
            unknown = re.search(r"^unknown flag: \S+", exc.stderr or "", re.M)
            if unknown is None:
                raise
            gh = codex.pinned_row(stack, tool="gh", kind="cli")
            raise ValueError(f"this gh cannot check the token's scopes ({unknown[0]}). "
                             f"Install: {install_hint(gh)}") from exc
        account = next(iter(status["hosts"].get("github.com", [])), None)
        if account is None or account.get("state") != "success":
            raise ValueError("waiting for a gh login to github.com")
        scopes = {scope.strip() for scope in account.get("scopes", "").split(",")} - {""}
        if account.get("gitProtocol") == "https" and scopes and "workflow" not in scopes:
            return "the gh token lacks the workflow scope, which an HTTPS push of .github/workflows needs"
        return None

    def claude_home_problem():
        if not claude_home.is_dir():
            return f"missing {claude_home}"
        return "\n".join(claude.check_files(claude_home, stack) + claude.check_plugins(claude_home, pstack)) or None

    def claude_login():
        if not claude_home.is_dir():
            return "waiting for the Claude worker home"
        return "\n".join(claude.check_login(claude_home)) or None

    items = [
        Item("gh login", gh_login, command="gh auth login --scopes workflow"),
        Item("gh workflow scope", gh_workflow_scope, command="gh auth refresh --hostname github.com --scopes workflow"),
        Item(f"Claude worker home {claude_home}", claude_home_problem,
             fix=partial(kit_script, "workers/setup_claude_home.py")),
        Item("Claude worker login", claude_login, command=claude.login_command(claude_home)),
    ]
    if answers.get("engines") == "claude,codex":
        codex_home, build = codex.worker_home(stack), codex.engine_row(stack, "codex")
        auth = codex_home / "auth.json"
        guard = codex.KIT / "hooks/codex-guard.rules"  # setup_codex_home.py installs it in the home's rules
        installed_guard = codex_home / "rules" / guard.name

        def codex_home_problem():
            if not auth.is_file():
                return "waiting for the Codex worker login"
            stale = not installed_guard.is_file() or installed_guard.read_bytes() != guard.read_bytes()
            return "\n".join(codex.check_config(codex_home, build) + codex.check_pstack(codex_home, pstack)
                             + ([f"{installed_guard} differs from {guard}"] if stale else [])) or None

        def prepare_codex_home():
            try:
                codex.accepted_models(build, codex_home)
            except ValueError:  # the model cache is missing or stale. Its refresh needs the login.
                run("codex", "debug", "models", env={"CODEX_HOME": str(codex_home)})
            kit_script("workers/setup_codex_home.py")

        # A new Codex home takes the login, then the model cache refresh, then setup_codex_home.py.
        # Codex logs in only to a home that exists, so setup makes the folder before it asks for the login.
        items += [
            Item("Codex worker login", lambda: None if auth.is_file() else f"missing {auth}",
                 fix=partial(codex_home.mkdir, mode=0o700, parents=True, exist_ok=True),
                 command=codex.login_command(codex_home)),
            Item(f"Codex worker home {codex_home}", codex_home_problem, fix=prepare_codex_home),
        ]
    link = new_hub.user_skill_link()
    items.append(Item("/new-project user skill", lambda: None if new_hub.links_to(link, new_hub.NEW_PROJECT)
                      else f"missing link {link}", fix=partial(kit_script, "workers/new_hub.py", "--install-user-skills")))
    return items + [hub_item(answers, new_hub)]


def hub_item(answers, new_hub):
    missing = [key for key in ("repo", "visibility") if key not in answers]
    if missing or "hubs" not in answers:
        try:
            owner = run("gh", "api", "user", "--jq", ".login").strip()
        except ERRORS:
            owner = "OWNER"
        return Item("first project hub", lambda: "waiting for the first project",
                    ask=" and ".join(QUESTIONS[key].format(owner=owner) for key in missing))
    repo, want = answers["repo"], answers["visibility"]
    hub = Path(answers["hubs"]) / new_hub.repo_name(repo)
    worker = [sys.executable, str(KIT / "workers/new_hub.py"), "--hub", str(hub)]
    registered = (KIT.parent / "hubs.toml").is_file() and hub.resolve() in new_hub.registered_hubs(KIT)

    def confirm():
        """Check the answers against the hub folder and GitHub. Return the repo's visibility, or None before
        setup creates the repo.

        Refuse what only the person can settle: setup never takes over another project's hub folder and
        never changes an existing repo's visibility.
        """
        config, elsewhere = hub / "hub.toml", "Answer another --repo, or another --hubs folder."
        if config.is_file():
            repos = new_hub.read_hub(config)["repos"]
            if repo.casefold() not in map(str.casefold, repos):
                raise ValueError(f"{hub} is the hub for {', '.join(repos)}, not {repo}. {elsewhere}")
        elif hub.is_dir() and any(hub.iterdir()):
            raise ValueError(f"{hub} holds other files. {elsewhere}")
        elif registered:
            raise ValueError(f"{hub} is gone. Restore it, or remove it from hubs.toml to create it again. {elsewhere}")
        try:
            actual = json.loads(run("gh", "api", f"repos/{repo}"))["visibility"]
        except subprocess.CalledProcessError as exc:
            if "(HTTP 404)" not in (exc.stderr or ""):
                raise
            return None
        if actual != want:
            answer = f"--visibility {actual}" if actual in VISIBILITIES else "another --repo"
            raise ValueError(f"{repo} is {actual}, not {want}. Setup does not change an existing repo. "
                             f"Answer {answer}, or change the repo on GitHub.")
        return actual

    def problem():
        confirm()
        if not (hub / "hub.toml").is_file():
            return f"missing {hub / 'hub.toml'}"
        done = subprocess.run([*worker, "--check"], capture_output=True, text=True)
        parts = "open items|small kit map" + r"|Codex.* \.agents/skills/" * new_hub.uses_codex(hub)  # each only warns
        lines = re.findall(rf"(?m)^(?!OK |SKIP |WARN (?!{parts})).+", done.stdout)
        return "\n".join(lines) or (done.stderr.strip() or f"exit {done.returncode}" if done.returncode else None)

    def create():
        install = [*worker, "--repo", repo]
        if confirm() is None:
            install += ["--create-repo", "--public"] if want == "public" else ["--create-repo"]
        # The installer also writes the guide and the notes. A registered project has its own, so it gets only a clone.
        run(*["gh", "repo", "clone", repo, str(hub / hub.name)] if registered else install)

    return Item(f"first project hub {hub} ({repo}, {want})", problem,
                fix=None if registered and (hub / hub.name).exists() else create)


def show(label, problem):
    print(f"  {'missing' if problem else 'done':<8} {label}" + (f": {problem.splitlines()[0]}" if problem else ""))


def next_fix(label, problem):
    print(f"Next: fix {label}:")
    for line in problem.splitlines():
        print(f"  {line}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hubs", metavar="DIR", help="folder for project hubs (default ~/dev)")
    parser.add_argument("--engines", choices=ENGINES, help="workers build with Claude, or with Claude and Codex")
    parser.add_argument("--repo", metavar="OWNER/NAME", help="the first project's GitHub repository")
    parser.add_argument("--visibility", choices=VISIBILITIES, help="for a first project repo that setup creates")
    parser.add_argument("--kit-url", default=KIT_URL, help="the kit repository to clone")
    args = parser.parse_args(argv)

    kit_problem = attempt(partial(refresh_kit, args.kit_url))
    if kit_problem is None:  # run and import code only from a checkout that setup verified
        hand_over()
    print("agent-kit setup")
    kit = Item(f"kit checkout {KIT}", lambda: None)
    if kit_problem or not (KIT / "workers/new_hub.py").is_file():
        kit_problem = kit_problem or f"missing {KIT / 'workers/new_hub.py'}"
        show(kit.label, kit_problem)
        next_fix(kit.label, kit_problem)
        return 1
    sys.path.insert(0, str(KIT / "workers"))
    import new_hub
    import setup_claude_home
    import setup_codex_home

    try:
        answers = record(args, new_hub)
        stack = setup_codex_home.load_stack()
        items = [kit, *tool_items(stack, answers.get("engines") == "claude,codex"),
                 *step_items(answers, new_hub, setup_claude_home, setup_codex_home),
                 *[Item("every project", lambda: "do what the update above says")] * (os.environ.get(UPDATED) == "3")]
    except ERRORS as exc:
        print(f"setup: {detail(exc)}", file=sys.stderr)
        return 1
    unanswered = [key for key in ("hubs", "engines") if key not in answers]
    blocker = Item("answers", lambda: None, ask=" and ".join(QUESTIONS[key] for key in unanswered)) if unanswered else None
    problems = {}
    for item in items:
        problem = attempt(item.check)
        if problem and item.fix and blocker is None:
            problem = attempt(item.fix) or attempt(item.check)
        if problem and item.blocks and blocker is None:
            blocker = item
        problems[item.label] = problem
        show(item.label, problem)

    blocker = blocker or next((item for item in items if problems[item.label]), None)
    if blocker is None:
        print(f"Setup is complete. Start `claude` in {Path(answers['hubs']) / new_hub.repo_name(answers['repo'])}.")
        return 0
    if blocker.ask:
        print(f"Next: answer {blocker.ask}")
    elif blocker.command and not isinstance(problems[blocker.label], Failed):
        print(f"Next: you run: {blocker.command}")
    else:
        next_fix(blocker.label, problems[blocker.label])
    return 1


if __name__ == "__main__":
    sys.exit(main())
