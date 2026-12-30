---
name: new-project
description: Set up a hub and check its configuration from any Claude Code session.
argument-hint: "OWNER/NAME [FOLDER] [--create-repo [--public]]"
disable-model-invocation: true
---

## Ask before you start

Tell the user what the command will do, and wait for the answer. Run nothing that changes a file or GitHub before it.

- **With `--create-repo`:** ask one question that has the name and `public` or `private`. For example: "Shall I create the private repository OWNER/NAME on GitHub, which only people with access can read?" The repository is private without `--public`. A private one needs a paid GitHub plan, because the kit protects the main branch.
- **For an existing repository:** name the steps that the user must do on GitHub:
  1. Allow only squash merges.
  2. Merge one pull request with the kit's files: the issue form, the test run and the guides.
  3. Protect the main branch, so that only tested changes get in. A private repository needs a paid GitHub plan for this.
  4. Create the kit's labels.

  Say that the kit cannot work there before these steps are done. The command changes nothing on GitHub, and you show how to do each step afterwards. Then ask whether to start.

## Run the command

Run this command from the session's start folder. Append the quoted folder, `--create-repo` and `--public` when supplied in `$ARGUMENTS`.

```sh
uv run --directory "${CLAUDE_PROJECT_DIR}" --no-project --python '>=3.11' "${CLAUDE_SKILL_DIR}/run.py" "$repo"
```

`--create-repo` creates a private repo, or a public one with `--public`. It seeds the task form, the CI workflow, `.github/review-lens.md`, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md` on `main`, configures squash merges and branch deletion, protects `main`, then adds labels. It refuses an existing repo. `CONTRIBUTING.md` sits at the repo root and names the required check. It explains the team workflow to teammates without the kit. `AGENTS.md` is the repo's agent guide, and `CLAUDE.md` imports it. Both files go at the repo root.
For an existing repo, follow the printed order. Configure merge settings, open a first PR with the form, workflow, review lens, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md`, merge on green, protect `main`, then add labels. Report the script's launch step, failures and fix steps.

## Finish

Ask the owner: "Who judges this work in the real world, and which references do you have?" Plan the first lens issue from the answer, as the coordinator's [review lens reference](../coordinator/references/review-lens.md) describes.
At the end, give the user the command that starts `claude` in the hub. Then give the first sentence to type there: `Help me plan the first piece of work for this project.`
