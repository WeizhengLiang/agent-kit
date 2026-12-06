# Coordinate a product

Start Claude Code in the hub and say what you need. For example, “plan the next milestone,” “start workers for issues 12 and 15,” or “review the product PR.” The coordinator skill loads automatically, reads the reference for that step, and runs the kit tools.

## Set up a project

Run `uv run python workers/new_hub.py --install-user-skills` once from the shared kit checkout. In any Claude Code session, use `/new-project OWNER/NAME [FOLDER]` to install and check a hub. A supplied folder takes precedence. When you omit it, setup uses the session's start folder if empty and `/Volumes/DevSSD/dev/<NAME>` otherwise. Restart `claude` in the start folder to load the hub skills if setup used it. For a hub elsewhere, start `claude` in that folder. Each hub uses Python 3.11 or later and shares the kit checkout recorded in `hub.toml`.

To adopt or refresh an existing hub, ask the agent to use the shared kit's [hub setup reference](references/new-project.md). The installer preserves existing hub notes and custom instructions. Only the designated kit-owner hub starts kit workers and merges kit PRs.

| Hub path | Contents |
| --- | --- |
| `CLAUDE.md` | Repositories, kit checkout and ownership |
| `hub.toml` | Kit settings and a required check for each repo under `[repos]` |
| `<repo>/` | Product checkout |
| `<repo>-wt/` | Worker worktrees and run logs under `logs/` |
| `.claude/skills/` | Links to the shared kit skills |
| `notes/coordinator-resume.md` | Current state, next actions and owner decisions |

## Optional commands

`/tidy-memory` audits the hub's Claude Code memory and resume note, shows proposed changes, and waits for your approval before editing.

For “code speaks, not prose,” pstack supplies `/no-prose` and `/correct` (shown as `/pstack:no-prose` and `/pstack:correct` in Claude Code). These require pstack in Claude Code. To install it there, run `/plugin marketplace add cursor/plugins`, then `/plugin install pstack@cursor-plugins`. The hub check warns when the plugin is missing.
