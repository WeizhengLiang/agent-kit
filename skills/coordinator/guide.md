# Coordinate a product

Start Claude Code in the hub and say what you need. For example, “plan the next phase,” “start workers for issues 12 and 15,” or “review the product PR.” The coordinator skill loads automatically, reads the reference for that step, and runs the kit tools.

Workers make the changes to the product repos, and the coordinator manages the work. To have the coordinator make one change itself, say “do it here.”

## Use Codex in a hub

You can also coordinate from Codex. Run `codex` in the hub folder and trust the folder once. Codex loads the command rules only in a trusted folder. Then ask for work in plain words, as in Claude Code.

- **Sandbox:** keep the default sandbox. The session can write in the hub, and the sandbox stops writes to other projects.
- **Commands:** `gh` and the workers cannot run inside the sandbox. The hub's rules let the commands that only read run outside it without a question. Codex asks you before a command that starts workers, merges, cleans up, or creates or edits an issue or a PR. In the kit-owner hub it asks before every kit script, because a session there can edit the scripts.
- **Other questions:** a rule matches the words of a command as written. No rule applies to a command with a variable such as `$kit` or a redirection such as `>"$log"`. Such a command stays in the sandbox, and Codex asks you when it must run outside. Approve it if you expect the command.
- **Style and words:** Codex has no hook that adds the kit's [writing style](references/writing-style.md) to each message. The coordinator skill tells the session to read it. The dictionary [`words.md`](references/words.md) explains the kit's own words, such as hub, owner and worker.
- **Skills:** write `$kit-map` for `/kit-map` and `$kit-help` for `/kit-help`.

A hub from before this support needs its files once. [Adopt it again](references/new-project.md). The hub check warns when one is missing or differs from the kit's version.

## Runner boundaries

Keep one project runner open in its hub while the owner works. It changes only repositories listed in that hub.
The [worker launcher](/workers/run_workers.py), [merge command](/workers/merge_pr.py) and [autopilot](/workers/autopilot.py) enforce the current hub's ownership.
Runners communicate through GitHub issues. A project files shared changes in agent-kit with the [hub label](references/kit-change.md).
The kit-owner hub runs [production](/workers/daily.py) daily or on demand. It updates the kit and shared setup and reads the other hubs for its report.
[Hub setup](/workers/new_hub.py) maintains the registry and Claude permissions. [Cleanup](/workers/cleanup_worktrees.py) retires finished worktrees in the project runner's hub.

## Set up a project

Run `uv run python workers/new_hub.py --install-user-skills` once from the kit checkout. In any Claude Code session, use `/new-project OWNER/NAME [FOLDER] [--create-repo [--public]]` to install and check a hub. Add `--create-repo` to create and seed a new private repository, or a public one with `--public`. A supplied folder takes precedence. When you omit it, setup uses the session's start folder if empty. If it contains files, setup uses a folder named `NAME` beside the kit-owner hub, or in the hub folder chosen in `/agent-kit:setup` on a machine without one. Restart `claude` in the start folder to load the hub skills if setup used it. For a hub elsewhere, start `claude` in that folder. Each hub uses Python 3.11 or later and shares the kit checkout recorded in `hub.toml`.

To adopt or refresh an existing hub, ask the agent to use the kit's [hub setup reference](references/new-project.md). The installer preserves existing hub notes and custom instructions.

## Kit users

A kit user installs the agent-kit plugin and runs `/agent-kit:setup`. Setup keeps the kit at `~/.agent-kit/agent-kit` and the hub registry at `~/.agent-kit/hubs.toml`. That machine has hubs but no kit-owner hub. The coordinator runs workers, reviews and merges in those hubs as usual, with these limits:

- Kit changes, kit PRs, kit merges and the daily production report belong to the kit owner. The [hub setup](/workers/new_hub.py) and [daily report](/workers/daily.py) refuse the owner-only steps with a message.
- File a kit request as a plain issue in the kit's repository, without a `from:<hub>` label. The hub check skips that label. Each user hub's `CLAUDE.md` states this rule, so the coordinator reads it in every session.
- The hub check and autopilot follow the engines chosen in setup. With Claude only, the check skips the Codex worker home, and autopilot reviews with Claude. With both engines, autopilot reviews with Codex. `--reviewer` chooses another reviewer for one run.
- Setup asks before it creates a repository, and before it starts with one that still needs steps on GitHub. The same `--repo` and `--visibility` flags again mean yes.

| Hub path | Contents |
| --- | --- |
| `CLAUDE.md` | Repositories, kit checkout and ownership |
| `hub.toml` | Kit settings and a required check for each repo under `[repos]` |
| `hubs.toml` | Registered hub folders (kit-owner hub) |
| `<repo>/` | Product checkout |
| `<repo>-wt/` | Worker worktrees and run logs under `logs/` |
| `.claude/settings.json` | Hub-specific Claude edit restrictions |
| `.claude/skills/` | Links to the kit skills |
| `AGENTS.md` | Link to `CLAUDE.md`, which Codex reads under this name |
| `.agents/skills/` | Links to the kit skills for Codex |
| `.codex/rules/agent-kit.rules` | Commands that Codex runs outside its sandbox, and which of them it asks about |
| `notes/coordinator-resume.md` | Current state, next actions and owner decisions |

## Optional commands

`/kit-map` shows the map of the hub's project:

- **Project phases:** each phase is a GitHub milestone. The map shows its closed issues, and whether it is finished, now or next.
- **Who did the work:** how many of the last 20 merged PRs a worker made, how many the session made, and which of those give no reason.
- **The loop:** the agent and model of each step, and the issue or PR that the step works on now.

Say `/kit-map all` for every project that uses the kit.

`/kit-help` lists every kit command with one line each: slash commands, plain-word skills and scripts.

`/tidy-memory` audits the hub's Claude Code memory and resume note, shows proposed changes, and waits for your approval before editing.

For “code speaks, not prose,” pstack supplies `/no-prose` and `/correct` (shown as `/pstack:no-prose` and `/pstack:correct` in Claude Code). These require pstack in Claude Code. To install it there, run `/plugin marketplace add cursor/plugins`, then `/plugin install pstack@cursor-plugins`. The hub check warns when the plugin is missing.
