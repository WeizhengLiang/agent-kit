---
name: kit-map
description: Show the project's phases, who made its recent changes, the agent, model and current work of each step of the loop, and a diagram of the kit's scripts. Also for plain words such as "show me the kit map", "which phase are we in" or "which projects use the kit".
argument-hint: "[all]"
---

Use the current hub's `hub.toml` for `kit`. Run this command in the hub to map its project:

```sh
python3 "$kit/workers/kit_map.py"
```

When the user says "all", or asks which projects use the kit, map every registered hub instead:

```sh
python3 "$kit/workers/kit_map.py" --all
```

Reply with the command's Markdown output, unchanged and complete, with the diagram of the scripts at its end. Do not summarize it or add to it. If the command fails, show its error message.

The status line of a hub's Claude session always shows a small map. Code draws it with `python3 "$kit/workers/kit_map.py" --tail --hub "$hub"`. Do not draw it yourself. Its first row starts with `Kit map` and shows `Waiting`, `For you` and `Problems`. The rows of the loop follow, with each number under its step.

- A narrow terminal, with fewer than about 100 columns, shows no script names.
- The numbers under `Build` are the issues whose worker runs now. An issue whose launch waits for a run slot, or whose worker ended without a PR, counts as `Waiting`.
- The numbers under `Check` are the open PRs whose checks still ran when the map last read GitHub, at most about ten minutes ago in an open session.
- `Waiting` counts the approved issues that no worker and no open PR works on.
- `For you` counts the open choices and topics, and the open issues and PRs with `needs-owner`.
- `Problems` names a failed required check on `main`, each `needs-owner`, and each step that last ran more than 30 days ago (`idle`). A merge step that failed or still waits also counts as a run.
- A `?` means that the numbers from GitHub are not there yet. `GitHub at <time>` means that they are older than one hour.
- `Kit update ready: /kit-update` is the last row when GitHub has a newer kit than the kit checkout on this machine. The user types `/kit-update` to update the kit and every project. The row goes away after the update.
