---
name: coord-start
description: Use at the start of a coordinator session to recover hub state and choose the next actions.
---

1. Read `CLAUDE.md`, `hub.toml`, and `notes/coordinator-resume.md` in the start folder.
   Read `~/.claude/projects/<project-key>/memory/MEMORY.md` for this hub when present. It holds decisions that outlive a milestone.
2. Set `hub` to the start folder and `kit` to the checkout in `hub.toml`.
   Run `python3 "$kit/workers/new_hub.py" --check --hub "$hub"`. Report failures that block the next action.
3. For each hub repo, list open issues and PRs with the commands below. Include the kit once.
   Read its origin with `git -C "$kit" remote get-url origin`. Shared kit changes can affect any product.
4. List live processes with `ps -axww -o pid=,command=`. Find launchers, Codex workers, and autopilot runs for these repos.
   Match checkout and worktree paths. Read current logs in `<repo>-wt/logs/` to identify each active issue.
   Old worktrees and logs survive completed runs.
5. Report one status line with open issues, PRs, live workers, autopilot, and blockers.
   Then list the next actions and any owner input. Live state takes precedence over the resume note.

```sh
gh issue list --repo "$repo" --state open --limit 1000000
gh pr list --repo "$repo" --state open --limit 1000000
```

See the [coordinator guide](guide.md) for hub setup and action commands.
