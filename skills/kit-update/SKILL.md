---
name: kit-update
description: Update the kit and every project on this machine, and say in plain words what changed.
disable-model-invocation: true
---

Use the current hub's `hub.toml` for `kit`. Run this command, with a time limit of ten minutes:

```sh
branch="$(git -C "$kit" branch --show-current)"
if [ "$branch" = main ]; then
  python3 "$kit/workers/update_kit.py"
else
  echo "The update changed nothing: $kit is on ${branch:-a detached HEAD}, expected main"
  false
fi
```

The command looks at the branch before it runs any kit script. Another branch can hold a PR's code, which must not run with the user's credentials. When the kit is not on `main`, tell the user. Do not start the script in another way, run no other kit script and do not change the branch.

Reply with the command's output, unchanged and complete. It has these parts:

- `Kit` shows the old and the new version with their dates, and the titles of at most ten merged PRs.
- `Projects` has one line for each project: `updated`, `already up to date`, or `needs you` with the one thing that the user must do. A user's own status line stays, so a project whose status line does not show the small kit map `needs you`. The line gives the command to add to that status line, or to the script that it runs. A user's own item in the place of a kit skill stays too. The line gives the command that makes room for the skill. In a project that uses Codex, this is also true for the skills in `.agents/skills`.
- `Only you can decide` names each part that the update leaves to the user, with the exact command. Run such a command only when the user asks for it. A command with `mv` moves the user's own item to a new folder in the project, `replaced-...`, and deletes nothing.
- The last line names the projects whose Claude sessions need a restart, or says `Nothing to do`. `Nothing to do` means only that no session needs a restart: a project that `needs you` still waits for the user.

When the update changed nothing because kit work runs, tell the user to try again later. Do not stop the work. Another update, the daily job and the setup of a worker home are kit work too.
The update stops at the first step that fails, and then no later project changes. The other lines name what to fix first. A project folder that is gone does not stop it.
When a project `needs you`, help the user with that one thing, then run the update again. This command shows every step for one project:

```sh
python3 "$kit/workers/new_hub.py" --hub "$hub" --check
```
