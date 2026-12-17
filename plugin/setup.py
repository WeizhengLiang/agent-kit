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
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

KIT_URL = "https://github.com/WeizhengLiang/agent-kit.git"
KIT = Path.home() / ".agent-kit/agent-kit"
ANSWERS = KIT.parent / "setup.json"
ENGINES = ("claude", "claude,codex")
QUESTIONS = {
    "hubs": "--hubs DIR (default ~/dev)",
    "engines": "--engines claude|claude,codex (default claude)",
    "repo": "--repo OWNER/NAME (default {owner}/my-project)",
    "visibility": "--visibility public|private (default public)",
}
MINIMUMS = {"python3": (3, 11), "git": (2, 38)}
INSTALL = {
    "claude-code": "claude install {version}",
    "codex": "npm install -g @openai/codex@{version}",
    "uv": "curl -LsSf https://astral.sh/uv/{version}/install.sh | sh",
    "python3": "uv python install --default",
    "git": "install git from https://git-scm.com/downloads",
}
ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError)


@dataclass
class Item:
    label: str
    check: Callable[[], str | None]  # the problem, or None when done
    fix: Callable[[], None] | None = None  # the repair that needs no person
    command: str | None = None  # the one command that only the person may run, such as a login
    ask: str | None = None  # the answers this item waits for
    blocks: bool = True  # a missing tool is reported but does not stop the steps after it


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True,
                          env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}).stdout


def detail(exc):
    if isinstance(exc, subprocess.CalledProcessError):
        return (exc.stderr or exc.stdout or "").strip() or f"{shlex.join(map(str, exc.cmd))} exited {exc.returncode}"
    return str(exc)


def attempt(step):
    try:
        return step()
    except ERRORS as exc:
        return detail(exc)


def refresh_kit(url):
    """Clone the kit once, then fast-forward it on main."""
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
    run("git", "pull", "--quiet", "--ff-only", cwd=KIT)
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


def version_text(*cmd):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    return (done.stdout + done.stderr).strip()


def pinned(row):
    """The same match as `checks/stack_check.py --installed`: the pin is one token of the version output."""
    want = row["version"].removeprefix("v")
    hint = INSTALL.get(row["tool"], "install {tool} {version} from {source}").format(
        tool=row["tool"], version=want, source=row["source"])
    try:
        output = version_text(*shlex.split(row["version_cmd"]))
    except ERRORS:
        return f"not found. Install: {hint}"
    if want in {token.removeprefix("v") for token in re.split(r"[\s(),;]+", output) if token}:
        return None
    return f"found {output.splitlines()[0] if output else 'no version'}. Install: {hint}"


def at_least(name, minimum):
    try:
        output = version_text(name, "--version")
    except ERRORS:
        return f"not found. Install: {INSTALL[name]}"
    found = re.search(r"(\d+)\.(\d+)", output)
    if found and tuple(map(int, found.groups())) >= minimum:
        return None
    return f"found {output.splitlines()[0] if output else 'no version'}. Install: {INSTALL[name]}"


def tool_items(stack, codex):
    rows = {}
    for row in stack.get("row", []):
        if row.get("kind") == "cli" and (codex or row.get("tool") != "codex"):
            rows.setdefault(row["tool"], row)
    items = [Item(f"{tool} {row['version']}", partial(pinned, row), blocks=False) for tool, row in rows.items()]
    return items + [Item(f"{name} {'.'.join(map(str, least))} or later", partial(at_least, name, least), blocks=False)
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

    def claude_home_problem():
        if not claude_home.is_dir():
            return f"missing {claude_home}"
        return "\n".join(claude.check_files(claude_home, stack) + claude.check_plugins(claude_home, pstack)) or None

    def claude_login():
        if not claude_home.is_dir():
            return "waiting for the Claude worker home"
        return "\n".join(claude.check_login(claude_home)) or None

    items = [
        Item("gh login", gh_login, command="gh auth login"),
        Item(f"Claude worker home {claude_home}", claude_home_problem,
             fix=partial(kit_script, "workers/setup_claude_home.py")),
        Item("Claude worker login", claude_login, command=claude.login_command(claude_home)),
    ]
    if answers.get("engines") == "claude,codex":
        codex_home = codex.worker_home(stack)

        def codex_home_problem():
            if not codex_home.is_dir():
                return f"missing {codex_home}"
            build = codex.engine_row(stack, "codex")
            return "\n".join(codex.check_config(codex_home, build) + codex.check_pstack(codex_home, pstack)) or None

        auth = codex_home / "auth.json"
        items += [
            Item(f"Codex worker home {codex_home}", codex_home_problem,
                 fix=partial(kit_script, "workers/setup_codex_home.py")),
            Item("Codex worker login", lambda: None if auth.is_file() else f"missing {auth}",
                 command=codex.login_command(codex_home)),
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
    repo, public = answers["repo"], answers["visibility"] == "public"
    hub = Path(answers["hubs"]) / new_hub.repo_name(repo)
    worker = [sys.executable, str(KIT / "workers/new_hub.py"), "--hub", str(hub)]

    def problem():
        if not (hub / "hub.toml").is_file():
            return f"missing {hub / 'hub.toml'}"
        done = subprocess.run([*worker, "--check"], capture_output=True, text=True)
        if done.returncode == 0:
            return None
        lines = [line for line in done.stdout.splitlines() if not line.startswith(("OK ", "WARN ", "SKIP "))]
        return "\n".join(lines) or done.stderr.strip() or f"exit {done.returncode}"

    def create():
        install = [*worker, "--repo", repo]
        if not new_hub.repo_exists(repo):
            install += ["--create-repo", "--public"] if public else ["--create-repo"]
        run(*install)

    return Item(f"first project hub {hub} ({repo}, {answers['visibility']})", problem, fix=create)


def show(label, problem):
    print(f"  {'missing' if problem else 'done':<8} {label}" + (f": {problem.splitlines()[0]}" if problem else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hubs", metavar="DIR", help="folder for project hubs (default ~/dev)")
    parser.add_argument("--engines", choices=ENGINES, help="workers build with Claude, or with Claude and Codex")
    parser.add_argument("--repo", metavar="OWNER/NAME", help="the first project's GitHub repository")
    parser.add_argument("--visibility", choices=("public", "private"), help="for a first project repo that setup creates")
    parser.add_argument("--kit-url", default=KIT_URL, help="the kit repository to clone")
    args = parser.parse_args(argv)

    kit_problem = attempt(partial(refresh_kit, args.kit_url))
    hand_over()
    print("agent-kit setup")
    kit = Item(f"kit checkout {KIT}", lambda: kit_problem)
    if not (KIT / "workers/new_hub.py").is_file():
        show(kit.label, kit_problem or f"missing {KIT}")
        print(f"Next: fix {kit.label}:\n  {kit_problem or 'clone failed'}")
        return 1
    sys.path.insert(0, str(KIT / "workers"))
    import new_hub
    import setup_claude_home
    import setup_codex_home

    try:
        answers = record(args, new_hub)
        stack = setup_codex_home.load_stack()
        items = [kit, *tool_items(stack, answers.get("engines") == "claude,codex"),
                 *step_items(answers, new_hub, setup_claude_home, setup_codex_home)]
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
    elif blocker.command:
        print(f"Next: you run: {blocker.command}")
    else:
        print(f"Next: fix {blocker.label}:")
        for line in problems[blocker.label].splitlines():
            print(f"  {line}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
