# Start or resume

Read the hub's `CLAUDE.md`, `hub.toml`, `notes/coordinator-resume.md`, and this hub's Claude memory index if present.
Run `python3 "$kit/workers/new_hub.py" --check --hub "$hub"` and identify failures that affect the requested work.

List open issues and PRs for each configured repo and the kit once. Get the kit's origin with `git -C "$kit" remote get-url origin`.

```sh
gh issue list --repo "$repo" --state open --limit 1000000
gh pr list --repo "$repo" --state open --limit 1000000
```

Run the map of the hub's project. It shows the phases, who made the last 20 merged PRs of each repo, and what runs now:

```sh
python3 "$kit/workers/kit_map.py" --hub "$hub"
```

Fix a missing reason or a missing phase in the hub's own repos, or tell the owner. Neither blocks work.

- **Missing reason:** the map names the PRs. Add the line `Made by the session: <reason>` to the body of each with `gh pr edit`. If you do not know the reason, ask the owner.
- **Missing phase:** a repo shows `none set`, or it has open issues without a phase. Follow "Agree the phases" in the [issues reference](issues.md).

Match live processes from `ps -axww -o pid=,command=` to the checkouts and worktrees. Use their current logs in `<repo>-wt/logs/` to identify workers and autopilot runs. Reconcile the resume note with live state. Give one status line with open work, active runs and blockers, then act on the owner's request.
In the status line, include the current phase of each repo, and each missing reason or phase that you did not fix.
