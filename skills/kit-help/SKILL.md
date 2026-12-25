---
name: kit-help
description: List every kit command with one line each. Also for plain words such as "show me the kit commands" or "what can the kit do".
---

Use the current hub's `hub.toml` for `kit`. Run this command:

```sh
python3 "$kit/workers/kit_help.py"
```

Reply with the command's Markdown output, unchanged and complete. Do not summarize it or add to it. If the command fails, show its error message.
