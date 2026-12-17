# agent-kit

## New user

In Claude Code, run:

```text
/plugin marketplace add WeizhengLiang/agent-kit
/plugin install agent-kit@agent-kit
/agent-kit:setup
```

Setup keeps the kit in `~/.agent-kit/agent-kit` and pulls updates into it on each run. It asks where project hubs go, which engines build and which repository is your first project. Then it shows a checklist and does each step that needs no person. For each login, it gives you the command to run in your own terminal and checks the result. Run `/agent-kit:setup` again at any time to update the kit and repair a missing item.

## Kit owner

Shared tooling for the owner's product repositories. Each product hub uses the same kit checkout. Start Claude Code in a hub and ask for work in plain words. The coordinator skill handles planning, issues, workers, review, and merging the checked PR head.

From the shared kit checkout, run `uv run python workers/new_hub.py --install-user-skills` once. Then use `/new-project OWNER/NAME [FOLDER] [--create-repo [--public]]` in any Claude Code session. Add `--create-repo` to create a new private repository, or a public one with `--public`. If you omit `FOLDER`, setup uses the session's start folder when empty. If it contains files, setup uses a folder named `NAME` beside the kit-owner hub. Restart `claude` if you created the hub in the start folder. Otherwise, start `claude` in the new hub.

Workers build with Claude Code by default, and with Codex when you add `--engine codex`. Each engine has its own worker home. Prepare both once from the kit checkout with `uv run python workers/setup_claude_home.py` and `uv run python workers/setup_codex_home.py`. Each setup prints a one-time login command for the owner. The [workers reference](skills/coordinator/references/workers.md) describes both engines.

`/tidy-memory` audits the hub's memory and resume note and asks before applying changes. For the hub layout and pstack commands, see the [coordinator guide](skills/coordinator/guide.md).

From the kit-owner hub, run `python3 agent-kit/workers/daily.py --hub .` for an on-demand production report. To schedule it on macOS, run `python3 agent-kit/workers/new_hub.py --hub . --install-daily 06:30` and use the printed `launchctl bootstrap` command. `--uninstall-daily` removes the plist. Reports are in `notes/daily-YYYY-MM-DD.md`.
