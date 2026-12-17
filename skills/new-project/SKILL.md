---
name: new-project
description: Set up a project hub and check its configuration from any Claude Code session.
argument-hint: "OWNER/NAME [FOLDER] [--create-repo [--public]]"
disable-model-invocation: true
---

Run this command from the session's start folder. Append the quoted folder, `--create-repo` and `--public` when supplied in `$ARGUMENTS`.

```sh
uv run --directory "${CLAUDE_PROJECT_DIR}" --no-project --python '>=3.11' "${CLAUDE_SKILL_DIR}/run.py" "$repo"
```

`--create-repo` creates a private repo, or a public one with `--public`. It seeds the task form and CI workflow on `main`, configures squash merges and branch deletion, protects `main`, then adds labels. It refuses an existing repo.
For an existing repo, follow the printed order. Configure merge settings, open a first PR with the form and workflow, merge on green, protect `main`, then add labels. Report the script's launch step, failures and fix steps.
