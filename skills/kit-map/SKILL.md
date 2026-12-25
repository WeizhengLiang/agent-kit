---
name: kit-map
description: Show the agent and model of each kit phase, and the projects that use the kit. Also for plain words such as "show me the kit map" or "which projects use the kit".
---

Use the current hub's `hub.toml` for `kit`. Run this command:

```sh
python3 "$kit/workers/kit_map.py"
```

Reply with the command's Markdown output, unchanged and complete. Do not summarize it or add to it. If the command fails, show its error message.
