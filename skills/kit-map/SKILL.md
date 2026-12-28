---
name: kit-map
description: Show the project's phases, who made its recent changes, and the agent, model and current work of each step of the loop. Also for plain words such as "show me the kit map", "which phase are we in" or "which projects use the kit".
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

Reply with the command's Markdown output, unchanged and complete. Do not summarize it or add to it. If the command fails, show its error message.
