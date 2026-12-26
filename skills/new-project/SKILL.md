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

`--create-repo` creates a private repo, or a public one with `--public`. It seeds the task form, the CI workflow, `.github/review-lens.md`, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md` on `main`, configures squash merges and branch deletion, protects `main`, then adds labels. It refuses an existing repo. `CONTRIBUTING.md` sits at the repo root and names the required check. It explains the team workflow to teammates without the kit. `AGENTS.md` is the repo's agent guide, and `CLAUDE.md` imports it. Both files go at the repo root.
For an existing repo, follow the printed order. Configure merge settings, open a first PR with the form, workflow, review lens, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md`, merge on green, protect `main`, then add labels. Report the script's launch step, failures and fix steps.
Then ask the owner: "Who judges this work in the real world, and which references do you have?" Plan the first lens issue from the answer, as the coordinator's [review lens reference](../coordinator/references/review-lens.md) describes.
