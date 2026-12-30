---
name: kit-update
description: Update the kit and every project on this machine, and say in plain words what changed.
disable-model-invocation: true
---

Use the current hub's `hub.toml` for `kit`. Run this command, with a time limit of ten minutes:

```sh
python3 "$kit/workers/update_kit.py"
```

Reply with the command's output, unchanged and complete. It has these parts:

- `Kit` shows the old and the new version with their dates, and the titles of at most ten merged PRs.
- `Projects` has one line for each project: `updated`, `already up to date`, or `needs you` with the one thing that the user must do.
- `Only you can decide` names each part that the update leaves to the user, with the exact command. Run such a command only when the user asks for it.
- The last line names the projects whose Claude sessions need a restart, or says `Nothing to do`.

When the update changed nothing because kit work runs, tell the user to try again later. Do not stop the work.
When a project `needs you`, help the user with that one thing, then run the update again. This command shows every step for one project:

```sh
python3 "$kit/workers/new_hub.py" --hub "$hub" --check
```
