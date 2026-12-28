"""Print a Markdown map of a hub's project: its phases, who did the work, and the loop with its models and running work.

Without an option it maps the hub of the current folder. The project phases are the GitHub milestones of the hub's repos,
and the merged PRs show who did the work. The steps and models of the loop come from stack.toml and from the model
settings in the worker Codex home's config.toml and the worker Claude home's settings.json. The running work comes from
the process list and the autopilot's logs.

The map only reads, and it stores nothing. It prints no other key of a worker home's file, and no process's command
line: both can hold a credential. A stack that the row checks of checks/stack_check.py reject has no map. What GitHub or
ps cannot show, the map names in its place.
"""

import argparse
import json
import re
import sys
import tomllib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from pathlib import Path

from autopilot import DEFAULT_REVIEWER
from autopilot_github import gh, run
from issue_check import WORKER_COMMANDS
from new_hub import ERRORS, KIT, LIST_LIMIT, current_hub, detail, read_hub, registered_hubs, repo_name
from run_workers import ENGINES
import setup_claude_home
import setup_codex_home
from setup_codex_home import STACK_PATH, engine_row, load_stack, pinned_row, worker_home

sys.path.append(str(KIT / "checks"))
from stack_check import ENGINE_KEYS, check_rows  # noqa: E402

NO_MODEL = "no model"  # the step only runs scripts
# Each engine's worker home: its stack.toml key, its settings file, the file's parser, and the only keys to show.
HOMES = {
    "codex": ("worker_codex_home", "config.toml", tomllib.loads, setup_codex_home.MODEL_KEYS),
    "claude-code": ("worker_claude_home", "settings.json", json.loads, ("model",)),
}
MERGED_PRS = 20  # the last merged PRs of each repo that show who did the work
# A kit script in a Python process, and its arguments.
SCRIPT = re.compile(r"(?:.*[/ ])?[Pp]ython[\d.]*(?: -\S+)* (?:.*/)?(autopilot|run_workers|merge_pr)\.py (.+)")
SHELLS = {"sh", "bash", "dash", "zsh", "fish"}  # their command lines can quote a kit command that does not run
# The loop's step of a PR's running autopilot item, by the last of these actions in the audit log. A merge waits for the
# PR's checks under "wait". The items that hand a PR to its owner come after its fix rounds.
ACTION_STEPS = {"review": "Review", "update": "Fix", "fix": "Fix", "needs-owner": "Fix", "fork-owner": "Fix",
                "wait": "Merge", "merge": "Merge"}


def text(value):
    return value if isinstance(value, str) and value.strip() else None


def checked_stack():
    """The stack, or a ValueError with every problem that stack_check's row checks find. They check no installed tool."""
    stack = load_stack()
    try:
        problems = check_rows(stack)
    except TypeError as exc:  # check_rows() looks some values up before it checks their types
        raise ValueError(f"a row has a value of the wrong type: {exc}") from exc
    if problems:
        raise ValueError("; ".join(problems))
    return stack


def with_effort(model, effort):
    return f"{model}, {effort} effort" if effort else model


def home_model(stack, tool):
    """The model and the effort that the tool's worker home sets, each None when it sets none.

    A file that cannot be read gives its name for the model, without the parser's message, which could quote the file.
    """
    home_key, name, loads, keys = HOMES[tool]
    try:
        settings = loads((worker_home(stack, home_key, (name,)) / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, json.JSONDecodeError):
        settings = None
    if not isinstance(settings, dict):
        return f"{name} unreadable", None
    model, effort = [text(settings.get(key)) for key in keys] + [None] * (2 - len(keys))
    return model, effort


def worker(stack, row):
    """The Who and Model of a build row's worker. stack_check requires the keys in a row of kind cli."""
    tool = row["tool"]
    model, effort = [row[key] for key in ENGINE_KEYS[tool]]
    # A Codex row can say "latest", so show the model that setup last wrote to the home too.
    if tool == "codex" and (configured := home_model(stack, tool)[0]):
        model = f"{model} ({configured})"
    return f"{tool} worker", with_effort(model, effort)


def chosen_worker(stack, engine):
    """The Who and Model of the worker that a running autopilot's --engine names."""
    tool = ENGINES[engine].tool
    try:
        row = engine_row(stack, tool)
    except ValueError:  # the autopilot can be older than the stack
        return f"{tool} worker", "no stack.toml row"
    return worker(stack, row)


def steps(stack, autopilots):
    """The Step, Who and Model of the loop. The options of the running autopilots, by repo, replace the defaults."""
    host = text(pinned_row(stack, job="plan-host")["tool"])
    if not host:
        raise ValueError("the plan-host row needs a tool")
    default = worker(stack, pinned_row(stack, job="build", kind="cli"))

    def build(engine):
        if engine:
            return chosen_worker(stack, engine)
        if not any(row["job"] == "build-option" for row in stack["row"]):
            return default
        who, model = worker(stack, pinned_row(stack, job="build-option", kind="cli"))
        return f"{default[0]}; option: {who.removesuffix(' worker')}", f"{default[1]}; option: {model}"

    def fix(engine):
        return chosen_worker(stack, engine) if engine else default

    def review(reviewer):
        reviewer = reviewer or DEFAULT_REVIEWER
        model, effort = home_model(stack, ENGINES[reviewer].tool)
        return f"{reviewer} reviewer", with_effort(model or "home default", effort)

    def chosen(cells, option):
        repos = defaultdict(list)
        for repo, options in autopilots.items():
            repos[options[option]].append(repo)
        if len(repos) < 2:
            return cells(next(iter(repos), None))
        # Autopilots that differ: each value names its repos.
        found = [(cells(choice), ", ".join(names)) for choice, names in repos.items()]
        return tuple("; ".join(f"{cell[i]} ({names})" for cell, names in found) for i in (0, 1))

    return [
        ("Plan", f"the owner with {host}", f"{host} session model"),
        ("Build", *chosen(build, "engine")),
        ("Check", "GitHub Actions", NO_MODEL),
        ("Review", *chosen(review, "reviewer")),
        ("Fix", *chosen(fix, "engine")),
        ("Merge", "script", NO_MODEL),
        ("Report", "script", NO_MODEL),
    ]


def kit_processes():
    """The running kit scripts as (pid, parent's pid, script, arguments), and the worktrees that workers run in."""
    scripts, worktrees = [], []
    for line in run(["ps", "-axww", "-o", "pid=,ppid=,command="], errors="replace").stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3 or Path(fields[2].split()[0]).name.lstrip("-") in SHELLS:
            continue
        pid, parent, command = fields
        if script := SCRIPT.match(command):
            scripts.append((pid, parent, *script.groups()))
        elif found := next(filter(None, (pattern.search(command) for pattern in WORKER_COMMANDS)), None):
            worktrees.append(Path(found[1]))
    return scripts, worktrees


def work_item(folder):
    """The step and the name of the item that a running autopilot process works on, from the logs beside its folder. The
    step is None when the logs do not show it."""
    for log in folder.parent.glob(f"autopilot-*-{folder.name}.log"):
        if found := re.fullmatch(rf"(autopilot-[\d-]+)-((pr|issue)#(\d+))-{re.escape(folder.name)}\.log", log.name):
            audit, item, kind, number = found.groups()
            if kind == "issue":  # autopilot only launches a worker for an issue
                return "Build", f"issue #{number}"
            try:
                rows = (folder.parent / f"{audit}.tsv").read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                rows = []
            actions = [fields[2] for fields in (row.split("\t") for row in rows) if fields[1:2] == [item]]
            return next((ACTION_STEPS[a] for a in reversed(actions) if a in ACTION_STEPS), None), f"PR #{number}"
    return None, folder.name


def running(repos):
    """What runs for these repos, given with their hubs: the items that each step works on, with None for an unknown
    step, and the options of each repo's autopilot."""
    scripts, worktrees = kit_processes()
    now, autopilots = defaultdict(list), {}

    def add(step, repo, *names):
        now[step] += [name for name in (f"{repo} {name}" for name in names) if name not in now[step]]

    def option(args, name):
        found = re.search(rf"(?<!\S)--{name}[ =]({'|'.join(ENGINES)})(?!\S)", args)
        return found and found[1]

    for repo, hub in repos.items():
        checkout = hub / repo_name(repo)
        root = hub / f"{checkout.name}-wt"
        target = re.compile(rf"(?<!\S)--repo[ =]{re.escape(str(checkout))}/?(?!\S)")
        coordinators = set()
        for _, parent, script, args in scripts:
            preview = re.search(r"(?<!\S)--dry-run(?!\S)", args)
            if script == "autopilot" and args.startswith("--work-item "):
                folder = Path(args.removeprefix("--work-item "))
                if folder.parent == root / "logs":
                    coordinators.add(parent)
                    step, name = work_item(folder)
                    add(step, repo, name)
            elif script == "run_workers" and target.search(args) and not preview:
                # The other numbers are the values of options.
                numbers = re.findall(r"(?<!\S)(?<!--pstack )(?<!--base )\d+(?!\S)", target.sub("", args))
                add("Build", repo, *(f"issue #{n}" for n in numbers))
            elif script == "merge_pr" and re.search(rf"(?<!\S)--repo[ =]{re.escape(repo)}(?!\S)", args, re.I):
                add("Merge", repo, *(f"PR #{n}" for n in re.findall(r"(?<!\S)--pr[ =](\d+)(?!\S)", args)))
        # A launch with a relative --repo does not name its checkout, but its workers' worktrees do.
        for worktree in worktrees:
            if worktree.parent == root and (number := re.match(r"(\d+)-", worktree.name)):
                add("Build", repo, f"issue #{number[1]}")
        # In the same way, the steps of an autopilot show its repo.
        for pid, _, script, args in scripts:
            if script == "autopilot" and (target.search(args) or pid in coordinators) and not re.search(
                    r"(?<!\S)--(?:dry-run|work-item)(?!\S)", args):
                autopilots[repo] = {"engine": option(args, "engine"),
                                    "reviewer": option(args, "reviewer") or DEFAULT_REVIEWER}
    return now, autopilots


def loop(stack, repos):
    """The lines of the loop's table. Only its Now column and the autopilots' options depend on the repos."""
    note = "It does not run now for these repos."
    try:
        now, autopilots = running(repos)
    except ERRORS as exc:
        now, autopilots, note = None, {}, f"The running processes cannot be read: {detail(exc)}"
    if autopilots:
        note = f"It runs now for {', '.join(autopilots)}."
    if now and now[None]:
        note += f" The logs do not show the step of {', '.join(now[None])}."
    rows = [(*row, "unknown" if now is None else ", ".join(now[row[0]]) or "-") for row in steps(stack, autopilots)]
    return ["### The loop", "",
            *table(("Step", "Who", "Model", "Now"), rows), "",
            f"The autopilot, `workers/autopilot.py`, runs Build to Merge. {note}", "",
            f"Claude runs at once, across all hubs (`claude_max_workers`): {setup_claude_home.max_workers(stack)}"]


def phases(repo):
    """The rows of a repo's milestones. GitHub's own counts of a milestone include PRs, so count its issues."""
    pages = gh(None, "api", f"repos/{repo}/milestones?state=all&per_page=100", "--paginate", "--slurp")
    states = defaultdict(list)
    for issue in gh(None, "issue", "list", "--repo", repo, "--state", "all", "--limit", LIST_LIMIT,
                    "--json", "state,milestone"):
        states[(issue["milestone"] or {}).get("number")].append(issue["state"])
    rows, upcoming = [], "now"
    for milestone in sorted(chain.from_iterable(pages), key=lambda m: m["number"]):
        if milestone["state"] == "closed":
            state = "finished"
        else:
            state, upcoming = upcoming, "next"
        issues = states[milestone["number"]]
        rows.append((repo, milestone["title"], f"{issues.count('CLOSED')} of {len(issues)} closed", state))
    return [*(rows or [(repo, "none set", "-", "-")]),
            (repo, "Open issues without a phase", states[None].count("OPEN"), "-")]


def merged_work(repo):
    """The row that counts who made the repo's last merged PRs. The launcher writes a "Worker:" line into its PRs."""
    # gh lists PRs by creation and cannot sort them by merge, so its own limit could drop an old PR that merged today.
    prs = gh(None, "pr", "list", "--repo", repo, "--state", "merged", "--limit", LIST_LIMIT,
             "--json", "number,body,mergedAt")
    prs = sorted(prs, key=lambda pr: pr["mergedAt"], reverse=True)[:MERGED_PRS]
    session = [pr for pr in prs if not re.search(r"(?m)^Worker: ", pr["body"])]
    unexplained = [f"#{pr['number']}" for pr in session if not re.search(r"(?m)^Made by the session:", pr["body"])]
    return [(repo, len(prs) - len(session), len(session),
             f"{len(unexplained)}: {', '.join(unexplained)}" if unexplained else 0)]


def project(hub, repos):
    """The lines of a hub's section: the phases of its repos, and who did their work."""
    def read(job):
        rows, repo = job
        try:
            return rows(repo)
        except ERRORS as exc:
            return [(repo, f"GitHub cannot be read: {detail(exc)}", "-", "-")]

    with ThreadPoolExecutor() as pool:
        found = [list(chain.from_iterable(pool.map(read, [(rows, repo) for repo in repos])))
                 for rows in (phases, merged_work)]
    return [f"### Project `{hub}`", "",
            "#### Project phases", "",
            *table(("Repo", "Phase", "Issues", "State"), found[0]), "",
            "#### Who did the work", "",
            f"The last {MERGED_PRS} merged PRs of each repo:", "",
            *table(("Repo", "By a worker", "By the session", "No reason given"), found[1]), ""]


def reason(exc):
    return exc.strerror if isinstance(exc, OSError) and exc.strerror else detail(exc)


def hub_repos(hub):
    """The repos of a hub, or a ValueError that says why its hub.toml cannot be read."""
    try:
        return list(read_hub(hub / "hub.toml")["repos"])
    except FileNotFoundError:
        raise ValueError(f"{'hub.toml' if hub.is_dir() else 'hub folder'} is missing") from None
    except ERRORS as exc:
        raise ValueError(reason(exc)) from exc


def table(head, rows):
    def line(cells):
        return f"| {' | '.join(' '.join(str(cell).split()).replace('|', chr(92) + '|') for cell in cells)} |"
    return [line(head), line(["---"] * len(head)), *map(line, rows)]


def all_hubs(stack):
    """The map of every registered hub. A hub that cannot be read keeps the others."""
    try:
        hubs = registered_hubs(KIT)
    except ERRORS as exc:
        return ["### Projects", "", f"{KIT.parent / 'hubs.toml'} is unreadable: {reason(exc)}", "", *loop(stack, {})]
    lines, found = [], {}
    for hub in hubs:
        try:
            repos = hub_repos(hub)
        except ValueError as exc:
            lines += [f"### Project `{hub}`", "", f"Unreadable: {exc}", ""]
        else:
            lines += project(hub, repos)
            found |= dict.fromkeys(repos, hub)
    return [*lines, *loop(stack, found)]


def one_hub(stack, folder):
    """The map of the hub in folder, or of the current hub without one."""
    hub = folder.expanduser().resolve() if folder else current_hub()
    if hub is None:
        raise ValueError(f"no hub.toml above {Path.cwd()}. Use --hub DIR for one hub, or --all for every registered hub")
    try:
        repos = hub_repos(hub)
    except ValueError as exc:
        raise ValueError(f"{hub}: {exc}") from exc
    return [*project(hub, repos), *loop(stack, dict.fromkeys(repos, hub))]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    hubs = parser.add_mutually_exclusive_group()
    hubs.add_argument("--hub", type=Path, metavar="DIR", help="map this hub (default: the hub of the current folder)")
    hubs.add_argument("--all", action="store_true", help="map every registered hub")
    args = parser.parse_args(argv)
    try:
        stack = checked_stack()
        steps(stack, {})
    except ERRORS as exc:
        print(f"kit_map: {STACK_PATH}: {reason(exc)}", file=sys.stderr)
        return 1
    try:
        lines = all_hubs(stack) if args.all else one_hub(stack, args.hub)
    except ERRORS as exc:
        print(f"kit_map: {reason(exc)}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
