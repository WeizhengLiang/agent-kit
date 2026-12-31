"""Print a Markdown map of a hub's project: its phases, who did the work, and the loop with its models and running work.

Without an option it maps the hub of the current folder. The project phases are the GitHub milestones of the hub's repos,
and the merged PRs show who did the work. The steps and models of the loop come from stack.toml and from the model
settings in the worker Codex home's config.toml and the worker Claude home's settings.json. The running work comes from
the process list and the autopilot's logs.

The map only reads, and it stores nothing. It prints no other key of a worker home's file, and no process's command
line: both can hold a credential. What GitHub or ps cannot show, the map names in its place.

--tail prints the small map of a hub's Claude session. It stores its GitHub numbers beside each repo's autopilot logs.
"""

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from itertools import chain
from pathlib import Path
from time import time


def fit(row):
    """Cut a row at the width in COLUMNS, if any. Claude Code itself cuts a line that is not four columns narrower."""
    return row[:max(0, int(width) - 4)] if (width := os.environ.get("COLUMNS", "").lstrip("0")).isdecimal() else row


if __name__ == "__main__" and "--tail" in sys.argv:
    # Before the kit's imports, which can fail too, such as in an old python3: each error prints one row.
    sys.excepthook = lambda kind, exc, _: print(fit(" ".join(f"kit_map: {kind.__name__}: {exc}".split())))
    if "--status-line" in sys.argv:
        with suppress(Exception):  # the map also stands without the owner's rows
            own = json.loads((Path.home() / ".claude/settings.json").read_text(encoding="utf-8"))["statusLine"]
            if "--status-line" not in own["command"]:  # the kit's own command would start itself without end
                with subprocess.Popen(own["command"], shell=True, stdout=subprocess.PIPE, preexec_fn=os.setpgrp) as proc:
                    try:
                        rows = proc.communicate(timeout=5)[0].decode(errors="replace").rstrip("\n")
                        print(rows, end="\n" * bool(rows), flush=True)
                    except subprocess.TimeoutExpired:  # setpgrp keeps the terminal, which a new session would lose
                        os.killpg(proc.pid, signal.SIGKILL)  # the shell alone would leave its programs running

import tomllib  # an old python3 lacks it
from autopilot import default_reviewer
from autopilot_ci import failed
from autopilot_github import approved, gh, refs, run, tags
from issue_check import WORKER_COMMANDS
from new_hub import (ERRORS, KIT, LIST_LIMIT, checkout_repo, current_hub, detail, read_hub, registered_hubs, repo_name,
                     worktree_root, write_changed)
from open_items import open_items
import review_grade
from run_workers import ENGINES
import setup_claude_home
import setup_codex_home
from setup_codex_home import STACK_PATH, engine_row, load_stack, pinned_row, worker_home

sys.path.append(str(KIT / "checks"))
from stack_check import ENGINE_KEYS  # noqa: E402

LOOP = ("Plan", "Build", "Check", "Review", "Fix", "Merge", "Report")
# The one place of each script in workers/ and checks/: a step of the loop, with its main script first, or a group.
PLACES = {"Plan": ("issue_check.py", "names.py"),
          "Build": ("run_workers.py",),
          "Check": ("autopilot_ci.py",),
          "Review": ("autopilot_review.py", "review_lens.py"),
          "Fix": ("autopilot_fix.py",),
          "Merge": ("merge_pr.py", "autopilot_merge.py", "cleanup_worktrees.py"),
          "Report": ("daily.py",),
          "Autopilot": ("autopilot.py", "autopilot_job.py", "autopilot_github.py"),
          "Review quality": ("review_grade.py", "review_eval.py", "open_items.py"),
          "Setup": ("new_hub.py", "setup_claude_home.py", "setup_codex_home.py", "update_kit.py"),
          "Kit checks": ("stack_check.py", "rules_check.py", "memory_check.py"),
          "Map and help": ("kit_map.py", "kit_help.py")}
RUNS = {"launch": "Build", "review": "Review", "merge": "Merge"}  # the audit log's action for a run of a step
REFRESH_S, OLD_S, IDLE_S = 600, 3600, 30 * 86400  # ages of the stored facts, and of a step's last run
NO_MODEL = "no model"  # the step only runs scripts
# Each engine's worker home: its stack.toml key, its settings file, the file's parser, and the only keys to show.
HOMES = {
    "codex": ("worker_codex_home", "config.toml", tomllib.loads, setup_codex_home.MODEL_KEYS),
    "claude-code": ("worker_claude_home", "settings.json", json.loads, ("model",)),
}
MERGED_PRS = 20  # the last merged PRs of each repo that show who did the work
# The words of update_kit.py for each kit script that it waits for. SCRIPT finds the first: a later one is in a text.
WORK = {"autopilot": "autopilot", "run_workers": "the worker launcher", "merge_pr": "a merge", "daily": "the daily job",
        "new_hub": "the project setup", "cleanup_worktrees": "the worktree cleanup", "update_kit": "another update",
        "review_eval": "a test of the reviewer", "review_grade": "the review grades",
        **dict.fromkeys(("setup_claude_home", "setup_codex_home"), "the setup of a worker home")}
SCRIPT = re.compile(r"(?:.*?[/ ])??[Pp]ython[\d.]*(?: -\S+)* ((?:.*?/)??)(?!daily\.py(?! --hub))"
                    rf"({'|'.join(WORK)})\.py(?: |$)(.*?)(?: --(?:text|why)[ =].*|$)")
FIX_WORKER = re.compile(r"(?:^|[/ ])(?:codex exec .*?-C|claude -p .*?--name) (/.+?/logs/item-\w+/worktree)(?:\s|$)")
SHELLS = {"sh", "bash", "dash", "zsh", "fish"}  # their command lines can quote a kit command that does not run
# The loop's step of a PR's running autopilot item, by the last of these actions in the audit log. A merge waits for the
# PR's checks under "wait". The items that hand a PR to its owner come after its fix rounds.
ACTION_STEPS = {"review": "Review", "update": "Fix", "fix": "Fix", "needs-owner": "Fix", "fork-owner": "Fix",
                "wait": "Merge", "merge": "Merge"}


def text(value):
    return value if isinstance(value, str) and value.strip() else None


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
        reviewer = reviewer or default_reviewer()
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
    """The running kit scripts as (pid, parent's pid, folder, script, arguments), and the worktrees that workers run in."""
    scripts, worktrees = [], []
    for line in run(["ps", "-axww", "-o", "pid=,ppid=,command="], errors="replace").stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3 or Path(fields[2].split()[0]).name.lstrip("-") in SHELLS:
            continue
        if script := SCRIPT.match(command := fields.pop()):
            scripts.append((*fields, *script.groups()))
        elif found := next(filter(None, (pattern.search(command) for pattern in (*WORKER_COMMANDS, FIX_WORKER))), None):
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


def running(repos, launches=True):
    """What runs for these repos, given with their hubs: the items that each step works on, with None for an unknown
    step, and the options of each repo's autopilot. Without launches, Build has only the issues whose worker runs."""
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
        for _, parent, _, script, args in scripts:
            preview = re.search(r"(?<!\S)--dry-run(?!\S)", args)
            if script == "autopilot" and args.startswith("--work-item "):
                folder = Path(args.removeprefix("--work-item "))
                if folder.parent == root / "logs":
                    coordinators.add(parent)
                    step, name = work_item(folder)
                    if launches or step != "Build":  # the launch can wait for a run slot
                        add(step, repo, name)
            elif script == "run_workers" and launches and target.search(args) and not preview:
                # The other numbers are the values of options.
                numbers = re.findall(r"(?<!\S)(?<!--pstack )(?<!--base )\d+(?!\S)", target.sub("", args))
                add("Build", repo, *(f"issue #{n}" for n in numbers))
            elif script == "merge_pr" and re.search(rf"(?<!\S)--repo[ =]{re.escape(repo)}(?!\S)", args, re.I):
                add("Merge", repo, *(f"PR #{n}" for n in re.findall(r"(?<!\S)--pr[ =](\d+)(?!\S)", args)))
        # A launch with a relative --repo does not name its checkout, but its workers' worktrees do. A fix is no launch.
        for worktree in worktrees:
            if worktree.parent == root and (number := re.match(r"(\d+)-", worktree.name)):
                add("Build", repo, f"issue #{number[1]}")
        # In the same way, the steps of an autopilot show its repo.
        for pid, _, _, script, args in scripts:
            if script == "autopilot" and (target.search(args) or pid in coordinators) and not re.search(
                    r"(?<!\S)--(?:dry-run|work-item)(?!\S)", args):
                autopilots[repo] = {"engine": option(args, "engine"),
                                    "reviewer": option(args, "reviewer") or default_reviewer()}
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


def diagram():
    """The lines of the section that draws PLACES: the loop, then the groups."""
    rows = [f"{place:{max(map(len, PLACES))}}  {', '.join(scripts)}" for place, scripts in PLACES.items()]
    return ["", "### The scripts", "", "```text", "\n  ↓\n".join(rows[:len(LOOP)]), "", *rows[len(LOOP):], "```"]


def facts_file(hub, repo):
    return worktree_root(hub / repo_name(repo)) / "logs/kit-map.json"


def store_facts(hub, repo):
    """Read from GitHub what the small map shows of a repo, and store only its numbers."""
    check = read_hub(hub / "hub.toml")["repos"][repo]
    listed = "list", "--repo", repo, "--state", "open", "--limit", LIST_LIMIT, "--json"
    issues = gh(None, "issue", *listed, "number,state,labels")
    prs = gh(None, "pr", *listed, "number,labels,closingIssuesReferences,statusCheckRollup")
    pages = gh(None, "api", f"repos/{repo}/commits/main/check-runs?per_page=100", "--paginate", "--slurp")
    linked = {n for pr in prs for n in refs(pr, f"https://github.com/{repo}")}
    kit = {}
    with suppress(*ERRORS):  # a kit that GitHub cannot show costs the map only the row of its update
        kit["kit"] = gh(None, "api", f"repos/{checkout_repo(KIT)}/git/ref/heads/main")["object"]["sha"]
    write_changed(facts_file(hub, repo), json.dumps({
        "read_at": time(), **kit,
        "waiting": [item["number"] for item in issues if approved(item) and item["number"] not in linked],
        "checking": [p["number"] for p in prs if {c.get("status") or c["state"] for c in p["statusCheckRollup"] or ()}
                     - {"COMPLETED", "SUCCESS", "FAILURE", "ERROR"}],  # the ends of a check run and of a commit status
        "needs_owner": sorted(item["number"] for item in issues + prs if "needs-owner" in tags(item)),
        "main_failed": any(run["name"] == check for page in pages for run in failed(page["check_runs"]))}).encode())


def stored_facts(hub, repo, refresh):
    """The stored facts of a repo, or None. If they are old, start store_facts() in the background, unless it runs now
    or began, perhaps in vain, in the last ten minutes. It holds the lock through its standard input until it ends."""
    facts, file = None, facts_file(hub, repo)
    with suppress(OSError, ValueError):
        facts = json.loads(file.read_text(encoding="utf-8"))
    if refresh and not (facts and time() - facts["read_at"] < REFRESH_S):
        file.parent.mkdir(parents=True, exist_ok=True)  # else no worker ran yet
        with file.with_suffix(".lock").open("a+") as lock, suppress(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not (began := Path(lock.name).stat()).st_size or time() - began.st_mtime > REFRESH_S:
                Path(lock.name).write_text("This file changes when a refresh begins.\n", encoding="utf-8")
                subprocess.Popen([sys.executable, __file__, "--hub", str(hub), "--refresh", repo], stdin=lock,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return facts


def idle(hub, repos):
    """The steps that last ran more than 30 days ago. A step without a record, as in a new hub, is not idle."""
    logs = chain.from_iterable(facts_file(hub, repo).parent.glob("autopilot-*.tsv") for repo in repos)
    # After a review, the merge step writes a "merge" row only if it merges. The stored approval shows that it began. If
    # the verdict could not be stored, the step's "wait" row still does.
    row = re.compile(rf"(?m)^(\S+)\t[^\t\n]*\t(?:({'|'.join(RUNS)})\t|wait\t[^\t\n]* to pass on the PR head)")
    runs = [(RUNS[action or "merge"], datetime.fromisoformat(at).timestamp()) for log in logs
            for at, action in row.findall(log.read_text(encoding="utf-8"))]
    for folder in filter(Path.is_dir, (facts_file(hub, repo).parent for repo in repos)):  # else no worker ran yet
        with review_grade.walk(folder) as at:
            runs += [("Merge", review["reviewed_at"].timestamp()) for review in review_grade.verdicts(at).values()
                     if review.get("verdict") == "approve"]
    runs += [("Report", path.stat().st_mtime) for path in (KIT.parent / "notes").glob("daily-????-??-??.md")]
    return [f"{step} idle" for step, last in dict(sorted(runs)).items() if time() - last > IDLE_S]


def small_map(hub, refresh=True, narrow=False):
    """The rows of the small map: names, numbers and times only. An item of an unknown step is only on the full map.
    With narrow, the script names are left out when the loop does not fit the width in COLUMNS."""
    repos = hub_repos(hub)
    now, _ = running(dict.fromkeys(repos, hub), launches=False)  # a launch's worker can wait or have ended
    facts = {repo: found for repo in repos if (found := stored_facts(hub, repo, refresh))}
    items = {step: re.findall(r"(\S+) (?:issue|PR) #(\d+)", "\n".join(now[step])) for step in LOOP}
    items["Check"] = [(repo, n) for repo, found in facts.items() for n in map(str, found["checking"])
                      if (repo, n) not in items["Review"]]  # a review starts only after the checks end
    columns = [(step, PLACES[step][0].removesuffix(".py"), " ".join(f"#{n}" for _, n in items[step])) for step in LOOP]
    for shown in (columns, [(step, numbers) for step, _, numbers in columns]):
        widths = [max(map(len, column)) for column in shown]
        rows = [gap.join(map(str.ljust, row, widths)).rstrip() for gap, row in zip((" → ", *["   "] * 2), zip(*shown))]
        if not narrow or rows == [*map(fit, rows)]:
            break
    unread = "?" if len(facts) < len(repos) else ""
    waiting = sum((repo, str(n)) not in items["Build"] for repo, found in facts.items() for n in found["waiting"])
    paused = [f"#{n}" for found in facts.values() for n in found["needs_owner"]]
    problems = [*["main check failed"] * any(found["main_failed"] for found in facts.values()),
                *[f"needs-owner {' '.join(paused)}"] * bool(paused), *idle(hub, repos)]
    read_at = min((found["read_at"] for found in facts.values()), default=time())
    head = max(facts.values(), key=lambda found: found["read_at"], default={}).get("kit")  # an old kit's main lacks it
    ready = head and run(["git", "merge-base", "--is-ancestor", head, "refs/heads/main"], cwd=KIT, check=False).returncode
    old = f" · GitHub at {datetime.fromtimestamp(read_at):%m-%d %H:%M}" * (time() - read_at > OLD_S)
    return [f"Kit map · Waiting {waiting}{unread} · For you {open_items(hub)[0] + len(paused)}{unread}{old}"
            f" · Problems {', '.join(problems) or unread or 'none'}", *filter(None, rows),
            *["Kit update ready: /kit-update"] * bool(ready)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    hubs = parser.add_mutually_exclusive_group()
    hubs.add_argument("--hub", type=Path, metavar="DIR", help="map this hub (default: the hub of the current folder)")
    hubs.add_argument("--all", action="store_true", help="map every registered hub")
    parser.add_argument("--tail", action="store_true", help="print only the small map of one hub, as plain text")
    parser.add_argument("--status-line", action="store_true", help="with --tail: first print the owner's own rows")
    parser.add_argument("--refresh", metavar="REPO", help="for --tail itself: store a repo's numbers from GitHub")
    args = parser.parse_args(argv)
    if args.refresh or args.tail:
        hub = args.hub.expanduser().resolve() if args.hub else current_hub() or Path.cwd()
        if args.refresh:
            store_facts(hub, args.refresh)
            return 0
        rows = map(fit, small_map(hub, narrow=True))
        if args.status_line:  # Claude Code removes the spaces at the start of a row, but not after a reset code
            rows = ["\x1b[0m" * row.startswith(" ") + row for row in rows if row.strip()]
        print(*rows, sep="\n")
        return 0
    try:
        stack = load_stack()
        steps(stack, {})
    except ERRORS as exc:
        print(f"kit_map: {STACK_PATH}: {reason(exc)}", file=sys.stderr)
        return 1
    try:
        lines = all_hubs(stack) if args.all else one_hub(stack, args.hub)
    except ERRORS as exc:
        print(f"kit_map: {reason(exc)}", file=sys.stderr)
        return 1
    print("\n".join([*lines, *diagram()]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
