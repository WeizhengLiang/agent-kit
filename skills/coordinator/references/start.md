# Start or resume

Read the hub's `CLAUDE.md`, `hub.toml`, `notes/coordinator-resume.md`, and this hub's Claude memory index if present.
Run `python3 "$kit/workers/new_hub.py" --check --hub "$hub"` and identify failures that affect the requested work.

List open issues and PRs for each configured repo and the kit once. Get the kit's origin with `git -C "$kit" remote get-url origin`.

```sh
gh issue list --repo "$repo" --state open --limit 1000000
gh pr list --repo "$repo" --state open --limit 1000000
```

Match live processes from `ps -axww -o pid=,command=` to the checkouts and worktrees. Use their current logs in `<repo>-wt/logs/` to identify workers and autopilot runs. Reconcile the resume note with live state. Give one status line with open work, active runs and blockers, then act on the owner's request.
