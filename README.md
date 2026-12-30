# agent-kit

## New user

In Claude Code, run:

```text
/plugin marketplace add WeizhengLiang/agent-kit
/plugin install agent-kit@agent-kit
/agent-kit:setup
```

Setup keeps the kit in `~/.agent-kit/agent-kit`. It asks where hubs go, which engines build and which repository is your first project. Then it shows a checklist and does each step that needs no person. For each login, it gives you the command to run in your own terminal and checks the result. Run `/agent-kit:setup` again at any time to repair a missing item.

To update the kit and every project, run `/kit-update` in any project's Claude session. It says what changed and which Claude sessions need a restart. While kit work runs, it changes nothing and says to try again later. Your own text, notes, settings and status line stay as they are. If your own status line does not show the small kit map, the update gives you the command to add. When a newer kit is ready, the last row of the small kit map says `Kit update ready: /kit-update`.

A later run of `/agent-kit:setup` starts the same update first. The kit owner's daily job starts it too, so on that machine nobody has to.

## How the kit works

The [dictionary](skills/coordinator/references/words.md) explains the kit's own words, such as hub, owner and worker.

A project has phases, which the owner agrees with the coordinator. Each phase is a GitHub milestone with its issues.

Each issue goes through a loop of 7 steps. The autopilot runs Build to Merge for the issues that the owner approved.

```mermaid
flowchart LR
    Plan[Plan: the owner approves an issue] --> Build[Build: a worker opens a PR]
    Build --> Check[Check: the required check runs]
    Check -->|passed| Review[Review: a reviewer reads the PR]
    Review -->|changes requested| Fix[Fix: a worker updates the PR]
    Check -->|failed| Fix
    Fix --> Check
    Review -->|approved| Merge[Merge: a script merges the PR]
    Merge --> Report[Report: the daily report]
```

A PR gets at most two fix rounds. After that, it waits for the owner.

The kit map shows a project's phases, who made its last merged PRs, and the loop. For each step of the loop, it names the agent, the model, and the issue or PR that the step works on now. From the kit checkout, map one hub with `--hub`, or every registered hub:

```sh
python3 workers/kit_map.py --hub DIR
python3 workers/kit_map.py --all
```

The daily report starts with the map of every hub.

In a hub, use these commands in Claude Code:

- `/kit-map` shows the map of the hub's project. `/kit-map all` shows every project.
- `/kit-help` lists every kit command with one line each.
- `/kit-update` updates the kit and every project.

## Kit owner

Shared tooling for the owner's product repositories. Each hub uses the same kit checkout. Start Claude Code in a hub and ask for work in plain words. The coordinator skill handles planning, issues, workers, review, and merging the checked PR head.

From the kit checkout, run `uv run python workers/new_hub.py --install-user-skills` once. Then use `/new-project OWNER/NAME [FOLDER] [--create-repo [--public]]` in any Claude Code session. Add `--create-repo` to create a new private repository, or a public one with `--public`. If you omit `FOLDER`, setup uses the session's start folder when empty. If it contains files, setup uses a folder named `NAME` beside the kit-owner hub. Restart `claude` if you created the hub in the start folder. Otherwise, start `claude` in the new hub.

Workers build with Claude Code by default, and with Codex when you add `--engine codex`. Each engine has its own worker home. Prepare both once from the kit checkout with `uv run python workers/setup_claude_home.py` and `uv run python workers/setup_codex_home.py`. Each setup prints a one-time login command for the owner. The [workers reference](skills/coordinator/references/workers.md) describes both engines.

`/tidy-memory` audits the hub's memory and resume note and asks before applying changes. For the hub layout and pstack commands, see the [coordinator guide](skills/coordinator/guide.md).

From the kit-owner hub, run `python3 agent-kit/workers/daily.py --hub .` for an on-demand production report. To schedule it on macOS, run `python3 agent-kit/workers/new_hub.py --hub . --install-daily 06:30` and use the printed `launchctl bootstrap` command. `--uninstall-daily` removes the plist. Reports are in `notes/daily-YYYY-MM-DD.md`, or in the hub folder itself while `notes` is missing or cannot be used.

The daily job also copies each hub's notes and review records to `~/agent-kit-backup` on the internal disk. Each daily run updates `current`, and the first one after `current` is seven days old replaces `previous` with it before the update. Both copies wait while a hub's `notes` folder is missing or cannot be read: `current` gets no update from that hub, and `previous` is not replaced. To restore a folder, move the damaged one away and copy it back, for example with `cp -Rp ~/agent-kit-backup/current/HUB/notes PATH/TO/HUB/`. The `Backup` section of the daily report shows the size of each copy and the date that it was made, not the date of its last update.
