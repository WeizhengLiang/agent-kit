"""Print a Markdown map of the kit: who does each phase, with which model, and the projects that use the kit.

The values come from stack.toml, hubs.toml, each hub's hub.toml, and the model settings in the worker Codex home's
config.toml and the worker Claude home's settings.json. The map reads no other file, runs no command and uses no
network. It prints no other key of a worker home's file, which can hold a credential. A stack that the row checks of
checks/stack_check.py reject has no map.
"""

import argparse
import json
import sys
import tomllib

from autopilot import DEFAULT_REVIEWER
from new_hub import ERRORS, KIT, detail, read_hub, registered_hubs
from run_workers import ENGINES
import setup_claude_home
import setup_codex_home
from setup_codex_home import STACK_PATH, load_stack, pinned_row, worker_home

sys.path.append(str(KIT / "checks"))
from stack_check import ENGINE_KEYS, check_rows  # noqa: E402

NO_MODEL = "no model"  # the step only runs scripts
# Each engine's worker home: its stack.toml key, its settings file, the file's parser, and the only keys to show.
HOMES = {
    "codex": ("worker_codex_home", "config.toml", tomllib.loads, setup_codex_home.MODEL_KEYS),
    "claude-code": ("worker_claude_home", "settings.json", json.loads, ("model",)),
}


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


def engine(stack, job):
    """The tool of a build row, and its model with the effort. stack_check requires them in a row of kind cli."""
    row = pinned_row(stack, job=job, kind="cli")
    tool = row["tool"]
    model, effort = [row[key] for key in ENGINE_KEYS[tool]]
    # A Codex row can say "latest", so show the model that setup last wrote to the home too.
    if tool == "codex" and (configured := home_model(stack, tool)[0]):
        model = f"{model} ({configured})"
    return tool, with_effort(model, effort)


def phases(stack):
    host = text(pinned_row(stack, job="plan-host")["tool"])
    if not host:
        raise ValueError("the plan-host row needs a tool")
    tool, model = engine(stack, "build")
    builder, build_model = f"{tool} worker", model
    if any(row["job"] == "build-option" for row in stack["row"]):
        option, option_model = engine(stack, "build-option")
        builder, build_model = f"{builder}; option: {option}", f"{build_model}; option: {option_model}"
    reviewer_model, reviewer_effort = home_model(stack, ENGINES[DEFAULT_REVIEWER].tool)
    return [
        ("Plan", "The owner plans the work and approves an issue for each task", f"the owner with {host}",
         f"{host} session model", "`workers/issue_check.py`"),
        ("Build", "A worker does the issue in its own worktree and opens a PR", builder, build_model,
         "`workers/run_workers.py`"),
        ("Check", "The repo's required check runs on the PR", "GitHub Actions", NO_MODEL, "`.github/workflows/`"),
        ("Review", "A reviewer compares the PR with the issue's Done check", f"{DEFAULT_REVIEWER} reviewer",
         with_effort(reviewer_model or "home default", reviewer_effort), "`workers/autopilot_review.py`"),
        ("Fix", "A worker fixes failed checks, conflicts and review findings", f"{tool} worker", model,
         "`workers/autopilot_fix.py`"),
        ("Merge", "The approved PR is squash-merged after its check passes", "script", NO_MODEL,
         "`workers/merge_pr.py`"),
        ("Report", "The daily report shows merges, failures and review value", "script", NO_MODEL,
         "`workers/daily.py`, `workers/review_grade.py`"),
    ]


def reason(exc):
    return exc.strerror if isinstance(exc, OSError) and exc.strerror else detail(exc)


def projects():
    registry = KIT.parent / "hubs.toml"
    try:
        hubs = registered_hubs(KIT)
    except ERRORS as exc:
        return [(registry, f"unreadable: {reason(exc)}", "-", "-")]
    rows = []
    for hub in hubs:
        try:
            config = read_hub(hub / "hub.toml")
        except FileNotFoundError:
            rows.append((hub, f"unreadable: {'hub.toml' if hub.is_dir() else 'hub folder'} is missing", "-", "-"))
        except ERRORS as exc:
            rows.append((hub, f"unreadable: {reason(exc)}", "-", "-"))
        else:
            owner = "yes" if config["kit_owner"] else "no"
            rows += [(hub, repo, check, owner) for repo, check in config["repos"].items()]
    return rows


def table(head, rows):
    def line(cells):
        return f"| {' | '.join(' '.join(str(cell).split()).replace('|', chr(92) + '|') for cell in cells)} |"
    return [line(head), line(["---"] * len(head)), *map(line, rows)]


def kit_map():
    stack = checked_stack()
    return "\n".join([
        "### Phases", "",
        *table(("Phase", "What happens", "Who does it", "Model", "Kit file"), phases(stack)), "",
        "The autopilot, `workers/autopilot.py`, runs Build to Merge.", "",
        f"Claude runs at once, across all hubs (`claude_max_workers`): {setup_claude_home.max_workers(stack)}", "",
        "### Projects", "",
        *table(("Hub", "Repo", "Required check", "Kit owner"), projects()),
    ])


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        output = kit_map()
    except ERRORS as exc:  # projects() reports its own, so this one is about the stack
        print(f"kit_map: {STACK_PATH}: {reason(exc)}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
