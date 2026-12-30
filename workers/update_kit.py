"""Update the kit and every project on this machine, and say in plain words what changed.

/kit-update, /agent-kit:setup and the daily job run this. While kit work runs, it changes nothing. The exit status is 0
when nothing needs the user, 1 when it could not update the kit, and 3 when a worker home or a project needs the user.
"""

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


def git(*args):
    return command("git", *args, cwd=KIT).strip()


def working(hubs):
    """The projects in which kit work runs now. A command line can hold a credential, so none is shown."""
    scripts, worktrees = kit_processes()
    work, found = "\n".join([*(args for *_, args in scripts), *map(str, worktrees)]), []
    for hub in hubs:
        names = [str(hub)]
        with suppress(*ERRORS):  # the folder alone names a project whose hub.toml cannot be read
            names += read_hub(hub / "hub.toml")["repos"]
        found += [str(hub)] * bool(re.search(rf"(?i)(?<![\w./-])({'|'.join(map(re.escape, names))})(?![\w.-])", work))
    return found or ["a project that its command does not name"] * bool(work)


def prepare_homes():
    """Prepare each worker home again when its check asks for it."""
    for home in (setup_claude_home, *[setup_codex_home] * needs_codex_home()):
        try:
            home.require_ready_home()
        except ValueError:
            if home is setup_codex_home:  # a new Codex version needs a new model list. prepare() says if there is none
                subprocess.run(["codex", "debug", "models"], env=home.environ(home.worker_home()), capture_output=True)
            home.prepare(setup_codex_home.load_stack())
            home.require_ready_home()


def add_parts(hub, hubs):
    """Add the parts that a project misses and that need no decision. Return whether something changed."""
    if Path(kit := read_hub(hub / "hub.toml")["kit"]).resolve() != KIT:
        raise ValueError(f"its hub.toml names another kit, {kit}")
    settings = hub / ".claude/settings.json"
    before = settings.read_bytes() if settings.is_file() else None
    linked = link_skills(hub, ".claude/skills")
    if (hub / ".agents/skills").is_dir():  # its first links come with the Codex command rules, which the user adds
        linked |= link_skills(hub, ".agents/skills")
    for part, *options in ((permission_rules, KIT, hubs), (open_items_hook,), (status_line,)):
        try:
            part(hub, *options, check=True)
        except ERRORS:  # write only then, because each write also sets the layout of the user's file
            part(hub, *options)
    return linked or settings.read_bytes() != before


def finish(old):
    """Say what the pull changed. Then update the worker homes and the projects with the pulled code."""
    new, hubs, changed, needs, choices = git("rev-parse", "HEAD"), registered_hubs(KIT), [], {}, []
    before, after = (git("log", "-1", "--format=%h (%cs)", commit) for commit in (old, new))
    titles = [f"  {title}" for title in git("log", "--first-parent", "--format=%s", f"{old}..{new}").splitlines()]
    titles[10:] = [f"  and {len(titles) - 10} more"] * (len(titles) > 10)
    print(f"Kit: {before} → {after}" if old != new else f"Kit: already up to date at {after}", *titles, sep="\n")
    try:
        prepare_homes()
    except (*ERRORS, KeyError) as exc:
        reason = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or exc
        print(f"The update stopped before the projects: {reason}")
        return 3
    with registry_lock(), redirect_stdout(io.StringIO()):
        for hub in hubs:
            try:
                changed += [hub] * add_parts(hub, hubs)
            except ERRORS as exc:
                needs[hub] = detail(exc) if hub.is_dir() else (
                    f"its folder is gone. If you deleted the project, remove its path from {KIT.parent / 'hubs.toml'}")
    print("Projects:")
    for hub in hubs:
        if hub not in needs:
            with redirect_stdout(io.StringIO()) as out:
                check_hub(hub, create_labels=False)
            lines = out.getvalue().splitlines()
            choices += [f"  {hub}: {line[5:]}" for line in lines if re.match("WARN (Codex|small kit map)", line)]
            # The first problem counts, but not the registry's: a missing folder of another project has its own line.
            needs |= {hub: line[5:] for line in reversed(lines) if re.match("FAIL (?!hub registry:)", line)}
        done = "updated" if hub in changed else "already up to date"
        print(f"  {hub}: {f'needs you: {needs[hub]}' if hub in needs else done}")
    if choices:
        print("Only you can decide:", *choices, sep="\n")
    if git("diff", "--name-only", old, new, "--", "skills"):  # a session keeps the skills that it started with
        changed = [hub for hub in hubs if hub.is_dir()]
    nothing = "No Claude session needs a restart. Do what the project lines say." if needs else "Nothing to do"
    print(f"Restart the Claude sessions of: {', '.join(map(str, changed))}" if changed else nothing)
    return 3 if needs else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pulled-from", metavar="COMMIT", help="for the script itself: finish after the pull")
    args = parser.parse_args(argv)
    if args.pulled_from:
        return finish(args.pulled_from)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    try:
        if projects := working(registered_hubs(KIT)):
            raise ValueError(f"kit work runs now in {', '.join(projects)}. Try again later, when it has ended")
        if (branch := git("branch", "--show-current")) != "main":
            raise ValueError(f"{KIT} is on {branch or 'a detached HEAD'}, expected main")
        old = git("rev-parse", "HEAD")
        git("pull", "--quiet", "--ff-only", "origin", "refs/heads/main")
    except ERRORS as exc:
        print(f"The update changed nothing: {detail(exc)}")
        return 1
    # This process holds the old code, so a new one finishes the update.
    os.execv(sys.executable, [sys.executable, str(KIT / "workers/update_kit.py"), "--pulled-from", old])


if __name__ == "__main__":
    sys.exit(main())
