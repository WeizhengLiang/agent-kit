# agent-kit

Tell Claude what you want to build, and the kit turns it into tested and reviewed code on GitHub. You approve each piece of work, and then it runs without you.

## What you need

- **A Mac.** The kit runs in your terminal.
- **Claude Code and a Claude plan**, with a claude.ai login. An API key does not work.
- **A GitHub account.** A free one is enough for public repositories. A private repository needs a paid GitHub plan.
- **Optional: a ChatGPT plan for Codex.** Then Codex reviews what Claude writes.

The kit starts workers. A worker is one AI run that does one piece of work and then ends. Workers use up the limits of your Claude and ChatGPT plans, so less is left for your own sessions.

## Set up the kit

Start `claude` in any folder. Type these three commands there, one after the other:

```text
/plugin marketplace add WeizhengLiang/agent-kit
/plugin install agent-kit@agent-kit
/agent-kit:setup
```

Setup shows a checklist and does each step that it can do alone. It asks you these questions:

| Question | Default answer |
| --- | --- |
| What is the folder for your projects? Each project gets its own folder there. | `~/dev` |
| Which AI writes the code: Claude alone, or Claude with Codex as the reviewer? | Claude alone |
| What is the GitHub repository of your first project? Name a new one, or one that you have. | `my-project` in your GitHub account |
| Who can read the repository: everyone (public), or only people with access (private)? | public |
| Shall setup create this repository? Setup asks this only for a new one. The question shows its name, and `public` or `private`. | none: setup waits for your yes |
| Shall setup start with this repository? Setup asks this only for one that you have, when it misses parts on GitHub. The question lists the steps that you must do there. | none: setup waits for your yes |

You see at most one of the last two questions for a repository. If one that you have misses nothing on GitHub, setup starts with it and asks neither.

Setup also gives you commands to run in your own terminal:

- **A tool:** if one is missing or too old, setup says how to install it. A later version is fine, except for Codex. Workers need exactly the Codex version that setup names.
- **A GitHub login:** the kit works on GitHub in your name.
- **A second Claude login:** workers have their own settings folder, the worker home. Your own settings then do not change their work. Claude keeps one login for each settings folder. Use the same claude.ai account.
- **A second Codex login**, only if you chose Codex: the reason is the same.

At the end, you see `Setup is complete`, the folder of your project and the first sentence to type there. If setup stops earlier, its last lines say what to do. Then run `/agent-kit:setup` again. It keeps your answers.

## Do your first piece of work

1. **Open the project.** Setup shows this command with your folder. Run it in your terminal:

   ```sh
   cd ~/dev/my-project && claude
   ```

   This folder is the hub of your project. It holds the code, the notes and the settings. The Claude session in it is the coordinator: it plans with you and starts the workers.

2. **Type the first sentence:**

   ```text
   Help me plan the first piece of work for this project.
   ```

   Say what you want in your own words, and answer the questions. The coordinator splits the project into phases. A phase is a part with a result that you can check. Then it shows you a draft issue, the description of one piece of work.

3. **Approve the issue.** You are the owner, the person who decides. Read two parts of the draft:

   - The **Done check** is the numbered list that says when the work is finished.
   - The **Allowed paths** are the files that the worker may change.

   Ask for changes until both are right. The `autopilot` label on an issue is your approval. Autopilot is the script that takes approved issues to finished work without you. Type:

   ```text
   I approve this issue. File it and add the autopilot label.
   ```

4. **Start autopilot:**

   ```text
   Start autopilot for 2 hours.
   ```

   The coordinator first shows what autopilot will do. If it is right, say yes. Keep the Mac awake while autopilot runs.

   - **Your session:** you may close the Claude session, because autopilot runs without it.
   - **After the hours:** autopilot stops unfinished work, and a new start goes on from the last state on GitHub.
   - **A newly approved issue:** start autopilot again only if it has ended, for example because it ran out of work.

   A stopped worker leaves its folder and its Git branch on your Mac. While autopilot runs, it goes on with that work by itself:

   - **The worker had finished:** autopilot opens the pull request, the proposed change on GitHub. It starts no new worker. If GitHub has that pull request already, autopilot uses it.
   - **The worker had not finished:** autopilot moves the folder to `<project>-wt/stopped/`, beside your project, and gives the branch the same new name. Every change stays there. Then autopilot starts the issue again from the beginning. It does this once for each issue.
   - **The worker stopped a second time, or autopilot cannot go on:** autopilot moves nothing more and gives the issue the label `needs-owner`. Its log names the folder and the reason. Ask the coordinator to check that folder, and one of the issue in `stopped/`, for unfinished changes. Say which ones to keep. Then tell it to remove the folder outside `stopped/`, its branch and the label. The issue can then start again.

   Autopilot never deletes a folder in `stopped/`. When you no longer need one, tell the coordinator to remove it and its branch.

5. **Look at the result.** The status line is the area at the bottom of the session. The small map there shows which step runs now. The finished work appears on GitHub, in your repository under **Pull requests**, then **Closed**. A pull request (PR) is one proposed change with its tests and its review. To get the new files on your Mac, type:

   ```text
   Update my copy of the project and tell me how to try the result.
   ```

6. **Go on.** Type `What is next?`. The small map counts what waits for your answer after `For you`. For example, a pull request waits when two fix rounds, the repairs by a worker, were not enough. Then type `What waits for me?`. The coordinator names the reason and the next action, and you decide.

## Add a second project, and update the kit

To add a project, type this in any Claude Code session. `OWNER` is your GitHub name, and `NAME` is the project:

```text
/new-project OWNER/NAME --create-repo --public
```

This creates a public repository, which everyone can read. For a private one, leave out `--public`. A private repository needs a paid GitHub plan. For a repository that you have already, leave out both options. At the end, you see the folder in which to start `claude`.

To update the kit and every project, type `/kit-update` in the Claude session of any project. It says what changed, with one line for each project. The update worked when each of these lines says `updated` or `already up to date`. If a line says `needs you`, do what it asks, then type `/kit-update` again. The last line names the sessions to restart, or says `Nothing to do`. Your own text, notes, settings and status line stay as they are. While workers run, it changes nothing and says to try again later. When a newer kit is ready, the small map says `Kit update ready: /kit-update`. A later run of `/agent-kit:setup` starts the same update first.

## The kit's own words

The [dictionary](skills/coordinator/references/words.md) explains each word that the kit uses in its own way, such as hub, owner and worker.

## How the kit works

Each phase of a project is a GitHub milestone, a named group of issues. Each issue goes through a loop of 7 steps. Autopilot runs Build to Merge for the issues that the owner approved. The required check is the test run that a PR must pass before its merge.

Only the kit owner, the person who maintains the kit itself, gets the daily report. In your projects, the loop ends with Merge.

```mermaid
flowchart LR
    Plan[Plan: the owner approves an issue] --> Build[Build: a worker opens a PR]
    Build --> Check[Check: the required check runs]
    Check -->|passed| Review[Review: a reviewer reads the PR]
    Review -->|changes requested| Fix[Fix: a worker updates the PR]
    Check -->|failed| Fix
    Fix --> Check
    Review -->|approved| Merge[Merge: a script merges the PR]
    Merge --> Report[Report: the daily report, only for the kit owner]
```

In a fix round, a worker repairs what the review or the failed check found. A PR gets at most two fix rounds. After that, it waits for you: type `What waits for me?`.

Codex reviews the PRs when you chose it in setup. If you chose Claude alone, Claude reviews them.

In a hub, use these commands in Claude Code:

- `/kit-map` shows the phases of the project, who made its last merged PRs, and the loop. For each step, it names the agent, the model, and the issue or PR that the step works on now. `/kit-map all` shows every project.
- `/kit-help` lists every kit command with one line each.
- `/kit-update` updates the kit and every project.
- `/tidy-memory` audits the hub's memory and the note that tells the next session where the work stands. It asks before it changes them.

The [coordinator guide](skills/coordinator/guide.md) describes the folders of a hub, more commands and the work with Codex as the coordinator.

## For the kit owner: other readers can skip this part

The kit owner is the person who maintains the kit itself. The kit owner's machine has a kit-owner hub, and every hub there uses the kit checkout in it. The kit checkout is the one copy of the kit on a machine.

Run the commands of this part in the kit checkout, unless the text names another folder.

**Install `/new-project`.** Run `uv run python workers/new_hub.py --install-user-skills` once. Then use `/new-project OWNER/NAME [FOLDER] [--create-repo [--public]]` in any Claude Code session. If you omit `FOLDER`, the command uses the session's start folder when it is empty. If it contains files, the command uses a folder named `NAME` beside the kit-owner hub. Restart `claude` if you created the hub in the start folder. Otherwise, start `claude` in the new hub.

**Prepare the worker homes.** Workers build with Claude Code by default, and with Codex when you add `--engine codex`. Each engine has its own worker home. Prepare both once with `uv run python workers/setup_claude_home.py` and `uv run python workers/setup_codex_home.py`. Each script prints a one-time login command. The [workers reference](skills/coordinator/references/workers.md) describes both engines.

**Map the hubs.** Map one hub with `--hub`, or every registered hub:

```sh
python3 workers/kit_map.py --hub DIR
python3 workers/kit_map.py --all
```

**Read the daily report.** From the kit-owner hub, run `python3 agent-kit/workers/daily.py --hub .` for a production report on demand. It starts with the map of every hub. The daily job also updates the kit and every project, so on this machine nobody has to.

To schedule the report on macOS, run `python3 agent-kit/workers/new_hub.py --hub . --install-daily 06:30` in the kit-owner hub. Then use the printed `launchctl bootstrap` command. `--uninstall-daily` removes the plist. Reports are in `notes/daily-YYYY-MM-DD.md`, or in the hub folder itself while `notes` is missing or cannot be used.

**Restore from the backup.** The daily job copies each hub's notes and review records to `~/agent-kit-backup` on the internal disk. Each daily run updates `current`. The first run after `current` is seven days old replaces `previous` with it before the update. Both copies wait while a hub's `notes` folder is missing or cannot be read: `current` gets no update from that hub, and `previous` is not replaced.

To restore a folder, move the damaged one away and copy it back, for example with `cp -Rp ~/agent-kit-backup/current/HUB/notes PATH/TO/HUB/`. The `Backup` section of the daily report shows the size of each copy and the date that it was made. It does not show the date of the last update.
