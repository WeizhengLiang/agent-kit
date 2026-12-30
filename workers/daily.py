"""Update the kit and every project, and process the kit's approved queue."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path

from new_hub import (ERRORS, LIST_LIMIT, check_clone, checkout_repo, checkouts, command, detail, read_hub,
                     registered_hubs, registry_lock, repo_name, require_hub_context, require_owner, write_changed)
import review_grade


def write_report(hub, day, lines):
    notes = hub / "notes"
    # The next backup would take a new notes folder for the real one, and delete the saved notes.
    notes = hub if notes.is_symlink() or not os.access(notes, os.R_OK | os.W_OK | os.X_OK) else notes
    path = notes / f"daily-{day}.md"
    write_changed(path, ("\n".join(lines) + "\n").encode())
    reports = sorted(p for p in notes.iterdir() if p.is_file() and re.fullmatch(r"daily-\d{4}-\d{2}-\d{2}\.md", p.name))
    for old in reports[:-7]:
        old.unlink()
    print(path)


def back_up(hubs, day, errors):
    """Copy the notes and review records of the hubs to the internal disk. Return a report line for each copy."""
    root, rules, names = Path.home() / "agent-kit-backup", {}, [hub.name.casefold() for hub in hubs]
    current, previous, made = root / "current", root / "previous", root / "current/made-on.txt"
    kept = ("notes", "notes/**", "hub.toml", "CLAUDE.md", "hubs.toml", *(f"*-wt/logs{path}" for path in (
        "", "/reviews", "/reviews/**", "/review-answers.tsv", "/review-topics.tsv", "/autopilot-*.tsv",
        "/review-grades.tsv", "/review-escapes.tsv", "/review-eval-*.json")))
    command("/usr/bin/install", "-d", "-m", "700", str(root))
    command("/usr/bin/find", root, "-type", "d", "-exec", "/bin/chmod", "u+rwx", "{}", "+")  # or rsync cannot delete
    for hub in hubs:
        try:
            if (linked := (hub / "notes").is_symlink()) or names.count(hub.name.casefold()) > 1:
                raise ValueError(f"{hub}/notes is a link" if linked else "another hub has the same folder name")
            command("/usr/bin/find", f"{hub}/notes/.", "-type", "d")  # fails when one of the folders cannot be read
            repos = map(repo_name, read_hub(hub / "hub.toml")["repos"]) if not (hub / "hub.toml").is_symlink() else [
                path.name for path in checkouts(hub) if Path(f"{path}-wt").exists() and not path.is_symlink()
                and repo_name(checkout_repo(path)).casefold() == path.name.casefold()]  # The link is not read.
            rules[hub] = [*(f"--include=/{path}" for path in (*kept, *(f"{repo}-wt" for repo in repos))), "--exclude=*"]
        except ERRORS as exc:
            errors.append(f"Backup of {hub}: {detail(exc)}")
    if 0 < len(rules) == len(hubs) and made.exists() and (day - date.fromisoformat(made.read_text())).days >= 7:
        command("/bin/rm", "-rf", str(previous))
        current.rename(previous)
    if rules and not made.exists():
        write_changed(made, str(day).encode())
    for hub, rule in rules.items():
        try:
            command("/usr/bin/rsync", "-rltc", "--delete", "--delete-excluded", *rule, f"{hub}/", current / hub.name)
        except ERRORS as exc:
            errors.append(f"Backup of {hub}: {detail(exc)}")
    return [f"{copy} · {command('/usr/bin/du', '-sk', copy).split()[0]} KiB · made {(copy / made.name).read_text()}"
            for copy in (current, previous) if (copy / made.name).exists()]


def daily(hub):
    require_hub_context(hub)
    config = read_hub(hub / "hub.toml")
    kit = require_owner(hub, config)
    slug = next((repo for repo in config["repos"] if hub / repo_name(repo) == kit), None)
    if not slug:
        raise ValueError(f"kit checkout {kit} is missing from {hub / 'hub.toml'}")
    errors, merges, inventory, disk, reviews = [], [], [], [], []
    by_label = defaultdict(list)
    day = date.today()

    def step(args, cwd):
        try:
            result = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
        except OSError as exc:
            errors.append(f"{cwd} · {Path(args[0]).name}: {exc}")
            return None
        if result.returncode == 0:
            return result.stdout
        errors.append(f"{cwd} · {' '.join(map(str, args))}\n" +
                      (result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"))
        return None

    workers, update, refreshed = kit / "workers", [], False
    try:
        check_clone(hub, slug)
        branch = command("git", "branch", "--show-current", cwd=kit).strip()
        if branch != "main":
            raise ValueError(f"{kit} is on {branch!r}, expected main")
    except ERRORS as exc:
        errors.append(detail(exc))
        usable = False
    else:
        usable = True
        try:
            done = subprocess.run([sys.executable, str(workers / "update_kit.py")], cwd=kit, text=True,
                                  capture_output=True)
            update, refreshed = [line.strip() for line in done.stdout.splitlines()], done.returncode in (0, 3)
            errors.extend([done.stderr.strip() or "The section Kit update says what to do."] * bool(done.returncode))
        except OSError as exc:
            errors.append(f"update_kit.py: {exc}")
    hubs = []
    try:
        hubs = registered_hubs(kit)
        if hub not in hubs:
            raise ValueError(f"{hub} missing from {kit.parent / 'hubs.toml'}")
    except ERRORS as exc:
        errors.append(detail(exc))
        refreshed = False
    backup = ["Unavailable."]
    try:
        with registry_lock():  # Two daily jobs at the same time must not both start a new copy.
            backup = back_up(hubs, day, errors)
    except ERRORS as exc:
        errors.append(f"Backup: {detail(exc)}")
    for folder in hubs if usable else []:
        cleanup = [sys.executable, str(workers / "cleanup_worktrees.py"), "--hub", str(folder)]
        if folder != hub:
            cleanup.append("--report-only")
        decisions = step(cleanup, hub)
        if decisions:
            inventory.extend(decisions.splitlines())

    if refreshed:
        logs = hub / f"{kit.name}-wt/logs"
        previous = set(logs.glob("autopilot-*.tsv"))
        step([sys.executable, str(workers / "autopilot.py"), "--repo", str(kit)], hub)
        for log in sorted(set(logs.glob("autopilot-*.tsv")) - previous):
            for line in log.read_text(encoding="utf-8").splitlines():
                fields = line.split("\t")
                if len(fields) == 5 and (fields[2] == "failure" or fields[2:4] == ["fix", "failed checks on head"]):
                    errors.append(f"{fields[1]} {fields[3]}")
    else:
        errors.append("Skipped kit autopilot because the kit or registry could not be refreshed.")

    def list_items(kind, state, fields, *filters):
        if usable:
            raw = step(["gh", kind, "list", "--repo", slug, "--state", state, "--limit", LIST_LIMIT,
                        "--json", fields, *filters], kit)
            if raw is not None:
                try:
                    return json.loads(raw)
                except ValueError as exc:
                    errors.append(f"invalid {kind} list: {exc}")
        return None

    issues = list_items("issue", "open", "number,title,labels")
    for issue in issues or []:
        for label in [row["name"] for row in issue["labels"]] or ["Unlabeled"]:
            by_label[label].append(f"#{issue['number']} {issue['title']}")
    # Include earlier runs when an on-demand run replaces today's report.
    midnight = datetime.combine(day, time.min).astimezone().isoformat()
    merged = list_items("pr", "merged", "number,title,url", "--search", f"merged:>={midnight}")
    for pr in merged or []:
        merges.append(f"[#{pr['number']}]({pr['url']}) {pr['title']}")
    if merged is None:
        merges.append("Unavailable.")
    watched = usable and step([sys.executable, str(workers / "names.py"), "--repo", str(kit)], hub) or "Unavailable."
    merges = [*(merges or ["None."]), f"A lock on names, only watched: {watched.splitlines()[-1]}"]

    def review_value(logs):
        """The seven-day review_grade summary of a repository's audit log folder, with its latest eval."""
        try:
            if review_grade.stored(logs) or review_grade.latest_eval(logs):
                return review_grade.summary(logs, 7)
            return "No reviews."
        except ERRORS as exc:
            errors.append(f"{logs}: {detail(exc)}")
            return "Unavailable."

    for folder in hubs:
        try:
            for repo in read_hub(folder / "hub.toml")["repos"]:
                root = folder / f"{repo_name(repo)}-wt"
                size = step(["du", "-sk", str(root)], hub) if root.exists() else "0"
                if size is not None:
                    disk.append(f"{root} · {int(size.split()[0])} KiB")
                reviews.append(f"{root / 'logs'} · {review_value(root / 'logs')}")
        except ERRORS as exc:
            errors.append(f"{folder}: {detail(exc)}")

    # A new process maps the pulled kit with its own code. A checkout that failed the checks above can hold a PR's code,
    # which must not run with the owner's credentials.
    kit_map = None
    if usable:
        kit_map = step([sys.executable, str(workers / "kit_map.py"), "--all"], hub)
    else:
        errors.append("Skipped the kit map because the kit checkout could not be used.")
    lines = [f"# Production run {day}", "", "## Kit map", "", (kit_map or "Unavailable.").rstrip("\n"), "",
             "## Open kit issues by label", ""]
    lines.extend(f"- {label} — {', '.join(items)}" for label, items in sorted(by_label.items()))
    if not by_label:
        lines.append("None." if issues is not None else "Unavailable.")
    for title, entries in [("Kit update", update), ("Merges", merges), ("Review value", reviews),
                           ("Check failures", errors), ("Worktree cleanup", inventory), ("Worktree disk usage", disk),
                           ("Backup", backup)]:
        lines.extend(["", f"## {title}", ""])
        lines.extend([f"- {entry}" for entry in entries] or ["None."])
    write_report(hub, day, lines)
    return int(bool(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return daily(args.hub.expanduser().resolve())
    except ERRORS as exc:
        print(f"daily: {detail(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
