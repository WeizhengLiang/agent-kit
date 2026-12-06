---
name: new-project
description: Set up a project hub and check its configuration from any Claude Code session.
argument-hint: "OWNER/NAME [FOLDER]"
disable-model-invocation: true
---

Take the repository and optional folder from `$ARGUMENTS`. Run the following command from the folder where this session started. Pass the repo as one quoted argument and append the folder as a second quoted argument only if supplied.

```sh
uv run --directory "${CLAUDE_PROJECT_DIR}" --no-project --python '>=3.11' "${CLAUDE_SKILL_DIR}/run.py" "$repo"
```

Report only failures and the launch step printed by the script.
