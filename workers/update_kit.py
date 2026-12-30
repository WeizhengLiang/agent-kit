"""Update the kit and every project on this machine, and say in plain words what changed.

While kit work runs, it changes nothing. The exit status is 1 without an update, and 3 when something needs the user."""

import argparse
import io
import os
import re
import subprocess
import sys
from contextlib import redirect_stdout, suppress
from pathlib import Path

from kit_map import kit_processes
from new_hub import (ERRORS, KIT, check_hub, command, detail, link_skills, needs_codex_home, open_items_hook,
                     permission_rules, read_hub, registered_hubs, registry_lock, status_line)
import setup_claude_home
import setup_codex_home


def git(*args, kit=KIT):
    return command("git", *args, cwd=kit).strip()


def working(hubs):
    """The projects in which kit work runs now. A command line can hold a credential, so only its --hub is shown."""
    scripts, worktrees = kit_processes()
    work, found = "\n".join([*(args for *_, args in scripts), *map(str, worktrees)]), []
    new = map(Path, re.findall(r"(?m)(?<!\S)--hub[ =](/.+?)(?= --|$)", work))  # an installation is not in the list yet
    for hub in dict.fromkeys([*hubs, *new]):
        names = [str(hub)]
        with suppress(*ERRORS):  # the folder alone names a project whose hub.toml cannot be read
            names += read_hub(hub / "hub.toml")["repos"]
        found += [str(hub)] * bool(re.search(rf"(?i)(?<![\w./-])({'|'.join(map(re.escape, names))})(?![\w.-])", work))
    return found or ["a project that its command does not name"] * bool(work)


def prepare_homes():
    """Prepare each worker home again when its check asks for it, or when the command guard in the Codex home is old."""
    for home in (setup_claude_home, *[setup_codex_home] * needs_codex_home()):
        with suppress(ValueError, FileNotFoundError):
            guard = home.require_ready_home() / "rules/codex-guard.rules"
            if home is setup_claude_home or guard.read_bytes() == setup_claude_home.GUARD.read_bytes():
                continue
        if home is setup_codex_home:  # a new Codex version needs a new model list. prepare() says if there is none
            subprocess.run(["codex", "debug", "models"], env=home.environ(home.worker_home()), capture_output=True)
        home.prepare(setup_codex_home.load_stack())
        home.require_ready_home()


def add_parts(hub, hubs, changed):
    """Add the parts that a project misses and that need no decision. Each part that changes it adds it to changed."""
    if Path(kit := read_hub(hub / "hub.toml")["kit"]).resolve() != KIT:
        raise ValueError(f"its hub.toml names another kit, {kit}")
    settings = hub / ".claude/settings.json"
    changed += [hub] * link_skills(hub, ".claude/skills")
    # The first links for Codex come with its command rules, which only the user adds.
    if any((hub / name).exists() for name in (".agents/skills", ".codex/rules/agent-kit.rules")):
        changed += [hub] * link_skills(hub, ".agents/skills")
    for part, *options in ((permission_rules, KIT, hubs), (open_items_hook,), (status_line,)):
        before = settings.read_bytes() if settings.is_file() else None
        try:
            part(hub, *options, check=True)
        except ERRORS:  # write only then, because each write also sets the layout of the user's file
            part(hub, *options)
            changed += [hub] * (settings.read_bytes() != before)


def finish(old):
    """Say what the pull changed. Then update the homes and the projects with the pulled code, until a step fails."""
    step, hubs, changed, needs, choices = "the worker homes", registered_hubs(KIT), [], {}, []
    before, after = (git("log", "-1", "--format=%h (%cs)", commit) for commit in (old, "HEAD"))
    titles = [f"  {title}" for title in git("log", "--first-parent", "--format=%s", f"{old}..HEAD").splitlines()]
    titles[10:] = [f"  and {len(titles) - 10} more"] * (len(titles) > 10)
    print(f"Kit: {before} → {after}" if before != after else f"Kit: already up to date at {after}", *titles, sep="\n")
    try:
        prepare_homes()
        with registry_lock(), redirect_stdout(io.StringIO()):
            for step in filter(Path.is_dir, hubs := registered_hubs(KIT)):  # read again: an installation can add one
                add_parts(step, hubs, changed)
        step = None
    except (*ERRORS, KeyError) as exc:
        needs = {hub: f"fix {step} first, then run the update again" for hub in hubs if hub not in changed}
        needs[step] = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or exc
    print(*[f"The update stopped at {step}: {needs.get(step)}"] * isinstance(step, str), "Projects:", sep="\n")
    for hub in hubs:
        if not hub.is_dir():
            needs[hub] = f"its folder is gone. If you deleted the project, remove its path from {KIT.parent / 'hubs.toml'}"
        elif not step:
            with redirect_stdout(io.StringIO()) as out:
                check_hub(hub, create_labels=False)
            lines = out.getvalue().splitlines()
            choices += [f"  {hub}: {line[5:]}" for line in lines if re.match("WARN (Codex|small kit map)", line)]
            # The first problem counts, but not the registry's: a missing folder of another project has its own line.
            needs |= {hub: line[5:] for line in reversed(lines) if re.match("FAIL (?!hub registry:)", line)}
        done = "updated" if hub in changed else "already up to date"
        print(f"  {hub}: {f'needs you: {needs[hub]}' if hub in needs else done}")
    if git("diff", "--name-only", old, "HEAD", "--", "skills"):  # a session keeps the skills that it started with
        changed = [hub for hub in hubs if hub.is_dir()]
    last = f"Restart the Claude sessions of: {', '.join(map(str, dict.fromkeys(changed)))}" if changed else "Nothing to do"
    print(*["Only you can decide:", *choices] * bool(choices), last, sep="\n")
    return 3 if needs else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pulled-from", metavar="COMMIT", help="for the script itself: finish after the pull")
    parser.add_argument("--kit", type=Path, default=KIT, help="for setup: the kit to update, when this is another copy")
    args = parser.parse_args(argv)
    if args.pulled_from:  # The process that pulled holds the old code, so a new one finishes the update.
        return finish(args.pulled_from)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    try:
        if projects := working(registered_hubs(args.kit)):
            raise ValueError(f"kit work runs now in {', '.join(projects)}. Try again later, when it has ended")
        if (branch := git("branch", "--show-current", kit=args.kit)) != "main":
            raise ValueError(f"{args.kit} is on {branch or 'a detached HEAD'}, expected main")
        old = git("rev-parse", "HEAD", kit=args.kit)
        git("pull", "--quiet", "--ff-only", "origin", "refs/heads/main", kit=args.kit)
    except ERRORS as exc:
        print(f"The update changed nothing: {detail(exc)}")
        return 1
    os.execv(sys.executable, [sys.executable, str(args.kit / "workers/update_kit.py"), "--pulled-from", old])


if __name__ == "__main__":
    sys.exit(main())
