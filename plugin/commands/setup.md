---
description: Set up agent-kit on this machine. Shows a checklist, asks a few questions, runs each step that needs no person and gives the user each login command.
disable-model-invocation: true
---

Run setup from any folder, with a time limit of ten minutes. It clones the kit to `~/.agent-kit/agent-kit`, prints one checklist line per item, and stops at the first item that needs the user. When a project is there, setup first updates the kit and every project.

```sh
AGENT_KIT_SHELL_PATH="$PATH" uv run --no-project --python '>=3.11' "${CLAUDE_PLUGIN_ROOT}/setup.py"
```

If `uv` is missing, give the user `curl -LsSf https://astral.sh/uv/install.sh | sh` to run in their terminal. Wait until they say it is done, then run setup again.

Show the user the update, if any, and the checklist as printed. Then act on its last line and run setup again, adding any answers as flags. Setup saves answers, so pass each one once.

- `Next: answer ...`: ask each listed question with AskUserQuestion, with the default as the first option. The user can type another value.
  - `--hubs`: the folder for hubs. Offer `~/dev` (default) or another folder.
  - `--engines`: offer Claude only (`claude`, default) or Claude and Codex (`claude,codex`).
  - `--repo`: the first project's `OWNER/NAME`. Offer the printed default. Setup creates the repo when it does not exist.
  - `--visibility`: offer public (default) or private. A public repo gets free GitHub-hosted CI and branch protection on GitHub Free.
- `Next: you run: COMMAND`: give the user that one command to run in their own terminal. Wait until they say it is done, then run setup again to check it. Never run a login yourself and never copy credentials.
- `Next: fix ITEM:`: show the indented lines and help the user fix the item. When the lines ask for another answer, ask it as above. Then run setup again. When the lines say that kit work runs now, setup changed nothing: tell the user to try again later, and stop.

Stop when setup prints `Setup is complete`. Tell the user the folder in which to start `claude`.
