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
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Callable

KIT_URL = "https://github.com/WeizhengLiang/agent-kit.git"
KIT = Path.home() / ".agent-kit/agent-kit"
ANSWERS = KIT.parent / "setup.json"  # workers/new_hub.py reads the engines, and /new-project the hub folder
ENGINES = ("claude", "claude,codex")
VISIBILITIES = ("public", "private")
QUESTIONS = {
    "hubs": "--hubs DIR: the folder for your projects. Each project gets its own folder there. Default: ~/dev",
    "engines": "--engines claude|claude,codex: which AI writes the code. With claude, Claude writes and reviews it. "
               "With claude,codex, Claude writes it and Codex reviews it. Codex needs a ChatGPT plan. Default: claude",
    "repo": "--repo OWNER/NAME: the GitHub repository of your first project. Name a new one, or one that you have. "
            "Default: {owner}/my-project",
    "visibility": "--visibility public|private: who can read the repository on GitHub. Everyone can read a public one. "
                  "Only people with access can read a private one, and the kit then needs a paid GitHub plan. "
                  "Default: public",
}
READERS = {"public": "everyone", "private": "only people with access"}
# What only the user can do in a repository that exists, by the name of the part in the hub check of new_hub.py
GITHUB_STEPS = {
    "squash merges only": "Allow only squash merges in the settings of the repository.",
    "issue form on main": "Merge one pull request with the kit's files: the issue form and the guides.",
    "test run on main": "Merge the test run, the workflow that tests each change. "
                        "It can be in one pull request with the kit's other files.",
    "main protection": "Protect the main branch, so that only tested changes get in. "
                       "For a private repository, this needs a paid GitHub plan.",
    "label": "Create the kit's labels, such as autopilot.",
}
FIRST_SENTENCE = "Help me plan the first piece of work for this project."  # README.md has it too
MINIMUMS = {"python3": "3.11", "git": "2.38"}  # the hub commands run these by name from the person's shell
SHELL_PATH = os.environ.get("AGENT_KIT_SHELL_PATH")  # the shell's PATH, before `uv run` put its Python first
PURPOSES = {
    "claude-code": "which plans and writes the code",
    "codex": "which reviews the code",
    "gh": "which works with GitHub",
    "uv": "which runs setup and the kit's tests",
    "python3": "which runs the kit's scripts",
    "git": "which keeps each version of the code",
}
INSTALL = {
    "claude-code": "run: claude install {version}",
    "codex": "run: npm install -g @openai/codex@{version}",
    "uv": "run: curl -LsSf https://astral.sh/uv/{version}/install.sh | sh",
    "python3": "run: uv python install --default",
    "git": "download it from https://git-scm.com/downloads",
}
ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError)
UPDATED = "AGENT_KIT_UPDATE_STATUS"  # how update_kit.py ended in this run, also for the copy that hand_over() starts


@dataclass
class Item:
    label: str
    check: Callable[[], str | None]  # the problem, or None when done
    fix: Callable[[], str | None] | None = None  # the repair that needs no person, unless it returns a Question
    command: str | None = None  # the one command that only the person may run, such as a login. It fixes a
    # problem that `check` returns. A check or fix that raises needs another fix, so setup shows the error instead.
    ask: list[str] | None = None  # the QUESTIONS this item waits for
    blocks: bool = True  # a tool at an older version is reported but does not stop the steps after it
    why: str | None = None  # why the person must run the command


class Failed(str):
    """The error of a step that raised, which the item's command does not fix."""


class Question(str):
    """A yes or no question about the first project, in its first line, and then what the user must know to answer it.
    Yes is the same --repo and --visibility again, in a run after the one that showed the question."""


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
    """Clone the kit when it is missing. Then update it and every project, or without a project, fast-forward it."""
    if not (KIT / ".git").exists():
        KIT.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--quiet", url, str(KIT))
        if not (KIT.parent / "hubs.toml").is_file():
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


def save(answers):
    """Write only a change, so a rerun writes nothing."""
    text = json.dumps(answers, indent=2) + "\n"
    if not ANSWERS.is_file() or ANSWERS.read_text(encoding="utf-8") != text:
        ANSWERS.write_text(text, encoding="utf-8")


def record(args, new_hub):
    """Merge this run's answers into the saved ones. Return them, and the Question that this run says yes to, if any.

    An answer uses the question up, so setup asks again before it creates another repository."""
    saved = json.loads(ANSWERS.read_text(encoding="utf-8")) if ANSWERS.is_file() else {}
    asked = saved.pop("asked", None)
    given = {"engines": args.engines, "repo": args.repo, "visibility": args.visibility}
    if args.hubs:
        given["hubs"] = str(Path(args.hubs).expanduser().resolve())
    if args.repo:
        new_hub.repo_name(args.repo)
    answers = saved | {key: value for key, value in given.items() if value}
    agreed = asked if args.repo and args.visibility else None
    if answers != saved or agreed:
        save(answers)
    return answers, agreed


def version_text(*cmd, path=None):
    env = None if path is None else os.environ | {"PATH": path}
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True, env=env)
    return (done.stdout + done.stderr).strip()


def numbers(version):
    return tuple(map(int, version.split(".")))


def tool_item(name, cmd, want, hint, path=None):
    """One tool line: version `want` or later, and the installed version. A pre-release comes before its version.

    A tool that is not installed, or cannot run, blocks the steps after it, which need it. An older version is
    reported and does not block. `path` is the search path for the tool, by default PATH.
    """
    label = f"{name} {want} or later" + (f", {PURPOSES[name]}" if name in PURPOSES else "")
    if shutil.which(cmd[0], path=path) is None:
        return Item(label, lambda: f"not installed. To install it, {hint}")
    try:
        output = version_text(*cmd, path=path)
    except ERRORS as exc:
        problem = f"cannot run {cmd[0]}: {' '.join(detail(exc).splitlines())}. To install it again, {hint}"
        return Item(label, lambda: problem)
    found = re.search(r"(\d+(?:\.\d+)+)(-\w[\w.]*)?", output)
    if found and (numbers(found[1]), not found[2]) >= (numbers(want), True):
        return Item(f"{label} ({found[0]} installed)", lambda: None, blocks=False)
    problem = f"found {output.splitlines()[0] if output else 'no version'}. To update it, {hint}"
    return Item(label + (f" ({found[0]} installed)" if found else ""), lambda: problem, blocks=False)


def install_hint(row):
    return INSTALL.get(row["tool"], "get version {version} or later from {source}").format(
        version=row["version"].removeprefix("v"), source=row["source"])


def tool_items(stack, codex):
    rows = {}
    for row in stack.get("row", []):
        if row.get("kind") == "cli" and (codex or row.get("tool") != "codex"):
            rows.setdefault(row["tool"], row)
    tools = {tool: tool_item(tool, shlex.split(row["version_cmd"]), row["version"].removeprefix("v"), install_hint(row))
             for tool, row in rows.items()}
    if "codex" in tools:  # prepare_codex_home() needs the model list of the pinned version
        tools["codex"].label += (". This line accepts a later version, but the Codex worker home below needs exactly "
                                 + rows["codex"]["version"].removeprefix("v"))
    return [*tools.values(),
            *(tool_item(name, [name, "--version"], least, INSTALL[name], path=SHELL_PATH)
              for name, least in MINIMUMS.items())]


def step_items(answers, agreed, new_hub, claude, codex):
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
                             f"To update it, {install_hint(gh)}") from exc
        account = next(iter(status["hosts"].get("github.com", [])), None)
        if account is None or account.get("state") != "success":
            raise ValueError("waiting for a login to github.com")
        scopes = {scope.strip() for scope in account.get("scopes", "").split(",")} - {""}
        if account.get("gitProtocol") == "https" and scopes and "workflow" not in scopes:
            return "your GitHub login lacks the workflow scope, which setup needs to add the test run to a project"
        return None

    def claude_home_problem():
        if not claude_home.is_dir():
            return f"missing {claude_home}"
        return "\n".join(claude.check_files(claude_home, stack) + claude.check_plugins(claude_home, pstack)) or None

    def claude_login():
        if not claude_home.is_dir():
            return "waiting for the worker home in the line above"
        return "\n".join(claude.check_login(claude_home)) or None

    items = [
        Item("GitHub login", gh_login, command="gh auth login --scopes workflow",
             why="The kit opens issues and pull requests on GitHub in your name."),
        Item("GitHub permission to add a test run to a project", gh_workflow_scope,
             command="gh auth refresh --hostname github.com --scopes workflow",
             why="Without this permission, GitHub refuses the file that runs the tests of a new project."),
        Item(f"Claude worker home {claude_home}, the settings folder for workers, the AI runs that do one task each",
             claude_home_problem, fix=partial(kit_script, "workers/setup_claude_home.py")),
        Item("Claude worker login, a second login that only workers use", claude_login,
             command=claude.login_command(claude_home),
             why="Workers have their own settings folder, so your own settings and plugins do not change their work. "
                 "Claude keeps one login for each settings folder, so workers need a second login. "
                 "Use the same claude.ai account. You need no second plan. An API key does not work."),
    ]
    if answers.get("engines") == "claude,codex":
        codex_home, build = codex.worker_home(stack), codex.engine_row(stack, "codex")
        exact = build["version"].removeprefix("v")
        auth = codex_home / "auth.json"
        guard = codex.KIT / "hooks/codex-guard.rules"  # setup_codex_home.py installs it in the home's rules
        installed_guard = codex_home / "rules" / guard.name

        def wrong_codex():
            """The problem of a Codex at another version, which the saved list of models does not show."""
            if shutil.which("codex") is None or exact in version_text("codex", "--version").split():
                return None
            return (f"workers need exactly Codex {exact}, and you have another version. "
                    f"To install it, {install_hint(build)}\n"
                    "The codex line of the checklist checks only the program, so it accepts a later version.\n"
                    "Workers also need the list of AI models that Codex writes. "
                    f"The kit accepts only the list of {exact}.\n"
                    f"After the installation, your own Codex sessions use {exact} too.")

        def codex_home_problem():
            if problem := wrong_codex():
                return problem
            if not auth.is_file():
                return "waiting for the login in the line above"
            stale = not installed_guard.is_file() or installed_guard.read_bytes() != guard.read_bytes()
            return "\n".join(codex.check_config(codex_home, build) + codex.check_pstack(codex_home, pstack)
                             + ([f"{installed_guard} differs from {guard}"] if stale else [])) or None

        def prepare_codex_home():
            try:
                codex.accepted_models(build, codex_home)
            except ValueError:  # the model cache is missing or stale. Its refresh needs the login.
                run("codex", "debug", "models", env={"CODEX_HOME": str(codex_home)})
                codex.accepted_models(build, codex_home)
            kit_script("workers/setup_codex_home.py")

        # A new Codex home takes the login, then the model cache refresh, then setup_codex_home.py.
        # Codex logs in only to a home that exists, so setup makes the folder before it asks for the login.
        items += [
            Item("Codex worker login, a second login that only workers use",
                 lambda: None if auth.is_file() else f"not logged in to {codex_home}",
                 fix=partial(codex_home.mkdir, mode=0o700, parents=True, exist_ok=True),
                 command=codex.login_command(codex_home),
                 why="Codex workers have their own settings folder too, and Codex keeps one login for each folder. "
                     "Use the ChatGPT account that has your plan."),
            Item(f"Codex worker home {codex_home}, the settings folder for workers that use Codex. "
                 f"It needs exactly Codex {exact}", codex_home_problem, lambda: wrong_codex() or prepare_codex_home()),
        ]
    link = new_hub.user_skill_link()
    items.append(Item("/new-project, the command that adds your next project",
                      lambda: None if new_hub.links_to(link, new_hub.NEW_PROJECT) else f"missing link {link}",
                      fix=partial(kit_script, "workers/new_hub.py", "--install-user-skills")))
    return items + [hub_item(answers, agreed, new_hub)]


def hub_item(answers, agreed, new_hub):
    missing = [key for key in ("repo", "visibility") if key not in answers]
    if missing or "hubs" not in answers:
        try:
            owner = run("gh", "api", "user", "--jq", ".login").strip()
        except ERRORS:
            owner = "OWNER"
        return Item("first project, on GitHub and in a folder on this Mac", lambda: "waiting for your answers",
                    ask=[QUESTIONS[key].format(owner=owner) for key in missing])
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
            raise ValueError(f"{repo} is {actual}, not {want}. Setup does not change a repository that exists. "
                             f"Answer {answer}, or change the repository on GitHub.")
        return actual

    def problem():
        confirm()
        if not (hub / "hub.toml").is_file():
            return "not set up yet"
        done = subprocess.run([*worker, "--check"], capture_output=True, text=True)
        parts = "open items|small kit map" + r"|Codex.* \.agents/skills/" * new_hub.uses_codex(hub)  # each only warns
        lines = re.findall(rf"(?m)^(?!OK |SKIP |WARN (?!{parts})).+", done.stdout)
        if "First setup for" in done.stdout:  # the hub check gives a command or a step for each part
            lines.insert(0, f"{repo} misses parts on GitHub that the kit needs. The last lines say how to add them")
        return "\n".join(lines) or (done.stderr.strip() or f"exit {done.returncode}" if done.returncode else None)

    def github_steps():
        """What the user must do on GitHub before the kit can work in the repo: each part that the hub check does not
        see there. A read that GitHub does not answer shows no missing part, so its error stops setup."""
        missing = []

        @contextmanager
        def item(name, setup=None):
            try:
                yield
            except new_hub.MissingRepoSetup:
                missing.append(name.removeprefix(f"{repo} "))
            except ERRORS as exc:
                if name != f"{repo} clone":  # setup clones the repository after the yes
                    raise ValueError(f"could not check {name}: {detail(exc)}") from exc

        new_hub.check_repo(SimpleNamespace(item=item), hub, repo, new_hub.default_check(repo), create_labels=False)
        return [step for part, step in GITHUB_STEPS.items() if any(name.startswith(part) for name in missing)]

    def create():
        """Set up the project, or return the Question that the user must answer first."""
        exists = confirm() is not None
        if registered:  # The installer also writes the guide and the notes. A registered project has its own.
            if Path(kit := new_hub.read_hub(hub / "hub.toml")["kit"]).resolve() != new_hub.KIT:
                raise ValueError(f"{hub / 'hub.toml'} names another kit, {kit}. Setup changes nothing in that project")
            run("gh", "repo", "clone", repo, str(hub / hub.name))
            return None
        install, steps = [*worker, "--repo", repo], []
        if exists:
            question = f"Shall setup start with your {want} repository {repo}, which is on GitHub already?"
            if not (hub / "hub.toml").is_file():
                steps = github_steps()
        else:
            question = f"Shall setup create the {want} repository {repo} on GitHub, which {READERS[want]} can read?"
            install += ["--create-repo", "--public"] if want == "public" else ["--create-repo"]
        if agreed != question and (steps or not exists):
            if steps:
                steps = ["Setup changes nothing on GitHub. You must do these steps there before the kit can work:",
                         *(f"  {i}. {step}" for i, step in enumerate(steps, 1)),
                         "After your yes, setup shows how to do each step."]
            return Question("\n".join([question, *steps]))
        run(*install)
        return None

    return Item(f"first project {repo} ({want}) in its hub {hub}, the folder with its code, notes and settings",
                problem, fix=None if registered and (hub / hub.name).exists() else create)


def show(label, problem):
    print(f"  {'missing' if problem else 'done':<8} {label}" + (f": {problem.splitlines()[0]}" if problem else ""))


def indented(text):
    return "".join(f"\n  {line}" for line in text.splitlines())


def next_fix(label, problem):
    print(f"Next: fix {label}:{indented(problem)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hubs", metavar="DIR", help="the folder for your projects (default ~/dev)")
    parser.add_argument("--engines", choices=ENGINES, help="which AI writes the code: Claude, or Claude and Codex")
    parser.add_argument("--repo", metavar="OWNER/NAME", help="the first project's GitHub repository")
    parser.add_argument("--visibility", choices=VISIBILITIES, help="for a first project repo that setup creates")
    parser.add_argument("--kit-url", default=KIT_URL, help="the kit repository to clone")
    args = parser.parse_args(argv)

    kit_problem = attempt(partial(refresh_kit, args.kit_url))
    if kit_problem is None:  # run and import code only from a checkout that setup verified
        hand_over()
    print("agent-kit setup")
    kit = Item(f"kit checkout {KIT}, the one copy of the kit on this Mac", lambda: None)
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
        answers, agreed = record(args, new_hub)
        stack = setup_codex_home.load_stack()
        *steps, project = step_items(answers, agreed, new_hub, setup_claude_home, setup_codex_home)
        update = Item("update of every project", fix=partial(refresh_kit, args.kit_url), check=lambda: (
            None if os.environ.get(UPDATED) == "0" else "do what the update above says"))
        items = [kit, *tool_items(stack, answers.get("engines") == "claude,codex"), *steps, project,
                 *[update] * (os.environ.get(UPDATED) == "3")]
    except ERRORS as exc:
        print(f"setup: {detail(exc)}", file=sys.stderr)
        return 1
    unanswered = [key for key in ("hubs", "engines") if key not in answers]
    blocker = Item("answers", lambda: None, ask=[QUESTIONS[key] for key in unanswered]) if unanswered else None
    problems = {}
    for item in items:
        # A worker home that setup repaired can have stopped the update, which adds what the first project misses.
        again = item is project and update in items and blocker is None and UPDATED not in os.environ
        problem = again and attempt(update.fix) or attempt(item.check)
        if problem and item.fix and blocker is None:
            problem = attempt(item.fix) or attempt(item.check)
            os.environ.pop(UPDATED, None)  # a repair can complete a project, so the last item's fix updates again
        if problem and item.blocks and blocker is None:
            blocker = item
        problems[item.label] = problem
        show(item.label, problem)

    blocker = blocker or next((item for item in items if problems[item.label]), None)
    if blocker is None:
        hub = Path(answers["hubs"]) / new_hub.repo_name(answers["repo"])
        print(f"Setup is complete. Your project is in {hub}.\nTo start, run this command in your terminal:\n"
              f"  cd {shlex.quote(str(hub))} && claude\nThen type this sentence:\n  {FIRST_SENTENCE}")
        return 0
    problem = problems.get(blocker.label)
    if blocker.ask:
        print("Next: answer these questions:" + indented("\n".join(blocker.ask)))
    elif isinstance(problem, Question):
        save(answers | {"asked": problem.splitlines()[0]})
        print(f"Next: answer yes or no: {problem}\n"
              f"  yes: --repo {answers['repo']} --visibility {answers['visibility']}\n"
              "  no: another --repo or another --visibility")
    elif blocker.command and not isinstance(problem, Failed):
        print(f"Next: you run: {blocker.command}{indented(blocker.why)}")
    else:
        next_fix(blocker.label, problem)
    return 1


if __name__ == "__main__":
    sys.exit(main())
