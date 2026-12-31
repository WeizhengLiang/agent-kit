"""Update the kit and every project on this machine, and say in plain words what changed.

While kit work runs, it changes nothing. The exit status is 1 without an update, and 3 when something needs the user."""

import argparse
import io
import os
import re
import subprocess
import sys
from contextlib import redirect_stdout, suppress
from functools import partial
from pathlib import Path

from kit_map import WORK, kit_processes
from new_hub import (ERRORS, KIT, Report, check_hub, command, detail, link_skills, needs_codex_home, open_items_hook,
                     permission_rules, read_hub, registered_hubs, registry_lock, status_line, uses_codex)
import setup_claude_home
import setup_codex_home

git = partial(command, "git", cwd=KIT)
SHARED = "update_kit", "setup_claude_home", "setup_codex_home"  # they work on what every project uses
# The --hub of a script that has this option. The text of --required-check can hold a --hub too. ps does not show where
# a path ends, so working() shows a path with a space only when that folder exists.
HUB = re.compile(r"(?m)^(?:daily|new_hub|cleanup_worktrees) (?:(?!--hub|--req)\S+ )*--hub[ =](/.+?)(?= --|$)")


def other_copy(kit, folder, script, args):
    """Whether an update or the setup of a worker home works on another copy of the kit. False when that is unclear."""
    named = script == "update_kit" and re.search(r"(?<!\S)--k(?:it?)?[ =](.+?)(?= --|$)", args)
    path = Path(f"{named[1]}/workers" if named else folder, f"{script}.py")
    with suppress(OSError):  # the folder of a test that ended is gone
        return script in SHARED and path.is_absolute() and not path.resolve().parent.samefile(kit / "workers")
    return " " not in str(path)  # ps does not show where an argument ends, so such a path can be two arguments


def working(kit):
    """A line for each project with other kit work. A command line can hold a credential, so only its --hub is shown."""
    scripts, worktrees, pid = *kit_processes(), str(os.getpid())
    while own := next((row for row in scripts if row[0] == pid and row[3] in ("update_kit", "daily")), None):
        pid = scripts.pop(scripts.index(own))[1]  # this update waits neither for itself nor for the job that started it
    work = sorted({row[3:] for row in scripts if not other_copy(kit, *row[2:])} | {("worker", str(w)) for w in worktrees})
    named = [hub for hub in HUB.findall("\n".join(map(" ".join, work))) if len(hub.split()) < 2 or os.path.isdir(hub)]
    hubs = dict.fromkeys([*registered_hubs(kit), *map(Path, named)])
    # Only the hub that owns the kit runs the daily job, so a relative --hub of that job names it too.
    daily = [args for script, args in work if script == "daily" and not re.match("--hub[ =]/", args)]
    found = {"every project": [row for row in work if row[0] in SHARED]}
    for hub in hubs:
        names = [str(hub)]
        with suppress(*ERRORS):  # the folder alone names a project whose hub.toml cannot be read
            names += [*(config := read_hub(hub / "hub.toml"))["repos"], *daily * config["kit_owner"]]
        names = re.compile(rf"(?i)(?<![\w./-])({'|'.join(map(re.escape, names))})(?![\w.-])")
        label = hub if [other.name for other in hubs].count(hub.name) > 1 else hub.name
        found[label] = [row for row in work if row[0] not in SHARED and names.search(row[1])]
    found["a project that its command does not name"] = [row for row in work if row not in sum(found.values(), [])]
    return [f"{place}: " + ", ".join(dict.fromkeys(WORK.get(script) or f"{n} worker{'s' * (n > 1)}" for script, _ in rows))
            for place, rows in found.items() if rows for n in [sum(script == "worker" for script, _ in rows)]]


def prepare_homes():
    """Prepare each worker home again when its check asks for it, or when the command guard in the Codex home is old."""
    for home in (setup_claude_home, *[setup_codex_home] * needs_codex_home()):
        with suppress(ValueError, FileNotFoundError):
            guard = home.require_ready_home() / "rules/codex-guard.rules"
            if home is setup_claude_home or guard.read_bytes() == setup_claude_home.GUARD.read_bytes():
                continue
        models = home is setup_codex_home and subprocess.run(  # a new Codex version needs a new model list
            ["codex", "debug", "models"], env=home.environ(home.worker_home()), capture_output=True, text=True)
        failed = models and models.returncode and "codex debug models failed: " + (
            f"{models.stderr.strip()}\n{models.stdout.strip()}".strip() or f"exit {models.returncode}")
        try:
            home.prepare(setup_codex_home.load_stack())
            home.require_ready_home()
        except (*ERRORS, KeyError) as exc:
            if not failed:
                raise
            raise ValueError(f"{failed}\n{getattr(exc, 'stderr', None) or getattr(exc, 'stdout', None) or exc}") from exc
        if failed:
            print(f"The Codex worker home is ready, but {failed}")


def add_parts(hub, hubs, claude, codex):
    """Add the parts that a project misses and that need no decision, and the project to the list of who loads them."""
    if Path(kit := read_hub(hub / "hub.toml")["kit"]).resolve() != KIT:
        raise ValueError(f"its hub.toml names another kit, {kit}")
    settings = hub / ".claude/settings.json"
    claude += [hub] * link_skills(hub, ".claude/skills")
    codex += [hub] * (uses_codex(hub) and link_skills(hub, ".agents/skills"))  # only the user adds the first ones
    for part, *options in ((permission_rules, KIT, hubs), (open_items_hook,), (status_line,)):
        before = settings.read_bytes() if settings.is_file() else None
        part(hub, *options)
        claude += [hub] * (settings.read_bytes() != before)


def finish(old):
    """Say what the pull changed. Then update the homes and the projects with the pulled code, until a step fails."""
    step, hubs, claude, codex, needs, choices = "the worker homes", registered_hubs(KIT), [], [], {}, []
    before, after = (git("log", "-1", "--format=%h (%cs)", commit).strip() for commit in (old, "HEAD"))
    titles = [f"  {title}" for title in git("log", "--first-parent", "--format=%s", f"{old}..HEAD").splitlines()]
    titles[10:] = [f"  and {len(titles) - 10} more"] * (len(titles) > 10)
    print(f"Kit: {before} → {after}" if before != after else f"Kit: already up to date at {after}", *titles, sep="\n")
    try:
        prepare_homes()
        with registry_lock(), redirect_stdout(io.StringIO()):
            for step in filter(Path.is_dir, hubs := registered_hubs(KIT)):  # read again: an installation can add one
                add_parts(step, hubs, claude, codex)
        step = None
    except (*ERRORS, KeyError) as exc:
        needs = {hub: f"fix {step} first, then run the update again" for hub in hubs if hub not in claude + codex}
        needs[step] = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or exc
    print(*[f"The update stopped at {step}: {needs.get(step)}"] * isinstance(step, str), "Projects:", sep="\n")
    for hub in hubs:
        if not hub.is_dir():
            needs[hub] = f"its folder is gone. If you deleted the project, remove its path from {KIT.parent / 'hubs.toml'}"
        elif not step:
            with redirect_stdout(io.StringIO()) as out:
                check_hub(Report(), hub, create_labels=False, codex_skills=uses_codex(hub))
            fails, parts, rules = (re.findall(f"(?m)^{kind}.*", out.getvalue()) for kind in (
                "FAIL (?!hub registry:|skill )", "(?:FAIL skill|WARN small kit map)", "WARN Codex"))
            needs |= {hub: line[5:] for line in (fails + parts)[:1]}  # another project's missing folder has its own line
            choices += [f"  {hub}: {line[5:]}" for line in parts[not fails:] + rules]
        done = "updated" if hub in claude + codex else "already up to date"
        print(f"  {hub}: {f'needs you: {needs[hub]}' if hub in needs else done}")
    if git("diff", "--name-only", old, "HEAD", "--", "skills"):  # a session keeps the skills that it started with
        claude = [hub for hub in hubs if hub.is_dir()]
    last = f"Restart the Claude sessions of: {', '.join(map(str, dict.fromkeys(claude)))}" if claude else "Nothing to do"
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
        if work := working(args.kit):
            print("The update changed nothing: kit work runs now.", *work,
                  "Nothing is broken. Type /kit-update again when this work has ended.", sep="\n")
            return 1
        if (branch := git("branch", "--show-current", cwd=args.kit).strip()) != "main":
            raise ValueError(f"{args.kit} is on {branch or 'a detached HEAD'}, expected main")
        old = git("rev-parse", "HEAD", cwd=args.kit).strip()
        git("pull", "--quiet", "--ff-only", "origin", "refs/heads/main", cwd=args.kit)
    except ERRORS as exc:
        print(f"The update changed nothing: {detail(exc)}")
        return 1
    os.execv(sys.executable, [sys.executable, str(args.kit / "workers/update_kit.py"), "--pulled-from", old])


if __name__ == "__main__":
    sys.exit(main())
