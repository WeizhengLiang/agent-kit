# Set up a new project

The owner can run `/new-project OWNER/NAME [FOLDER] [--create-repo [--public]]` in any Claude Code session. For a setup request in a hub, read `kit` from its `hub.toml`. Set `CLAUDE_SKILL_DIR` to `$kit/skills/new-project` and `CLAUDE_PROJECT_DIR` to the session's start folder. Run the [command in `/new-project`](../../new-project/SKILL.md). Append the quoted folder and flag when requested.

To update the kit and every project, the user runs `/kit-update` in any project's session. It adds each missing skill link, the open items hook, the small kit map and the deny rules. It names what only the user can decide.

To adopt an existing folder as a hub, pass the folder and `--adopt`. Preserve its recorded ownership. Pass `--kit-owner` only for the designated owner hub. Use `--required-check NAME` when the required job differs from the default (`ci` for products, `check` for agent-kit).

After you add a repository to `hub.toml`, pass the folder and `--adopt` again. The script then writes the new repository list in a kit-generated guide. Preserve the owner's text and current handoff when you change obsolete startup instructions.

The script also adds what a Codex session loads in the hub: `AGENTS.md`, `.agents/skills/` and `.codex/rules/agent-kit.rules`. An existing hub gets them only with `--adopt`, because the rules let commands run outside the Codex sandbox. The script keeps a file that is already there and names it. When an item is missing or differs, `/kit-update` and `--check` name it with the exact command. Run that command only after the owner agrees. In a hub that uses Codex, a kit skill that `.agents/skills/` does not link to is no choice: `/kit-update` adds the link, or says that the hub `needs you`. Write no `.codex/config.toml` in a hub, because it can stop worker runs.

Adopt each existing hub to add its absolute folder to the kit-owner hub's `hubs.toml`. Installation refreshes the registered hubs' Claude deny rules and preserves their custom settings. If a project check reports a missing `from:<hub name>` label, run `python3 "$kit/workers/new_hub.py" --hub "$hub" --check --create-labels`.

`--create-repo` requires an unused name. It creates a private repo, or a public one with `--public`. It seeds the task form, the CI workflow, `.github/review-lens.md`, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md` on `main`, configures squash merges and branch deletion, protects `main`, then adds labels. A public repo runs GitHub-hosted CI for free and gets branch protection on GitHub Free.
`CONTRIBUTING.md` explains the team workflow to teammates without the kit. It sits at the repo root and names the required check. Its "Who merges" line says that the repository owner merges PRs. The owner can change that line in each repo.
`AGENTS.md` is the repo's one-page agent guide. `CLAUDE.md` holds the line `@AGENTS.md`, because Claude Code reads the guide only through that import. Both files go at the repo root. The coordinator fills in the guide through the repo's first issue. Until that issue merges, `--check` prints a `WARN` line for the repo.
For an existing repo, configure merge settings, open a first PR with the form, workflow, review lens, `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md`, merge on green, protect `main`, then add labels. Put `CONTRIBUTING.md`, `AGENTS.md` and `CLAUDE.md` at the repo root, not in `.github/`. If the repo has its own `CLAUDE.md`, keep it and add the line `@AGENTS.md`. In a public repo's copy of the workflow, set each job's `runs-on` to `ubuntu-latest`. Report the script's launch step, failures and fix steps.
Then ask the owner: "Who judges this work in the real world, and which references do you have?" Plan the first lens issue from the answer, as the [review lens reference](review-lens.md) describes. The seeded lens has no checks, so reviews stay as before until that issue merges.

On a kit user's machine, `/agent-kit:setup` keeps the kit at `~/.agent-kit/agent-kit` and makes the first hub. That machine has no kit-owner hub. When you omit `FOLDER`, an occupied start folder puts the hub in the hub folder chosen in setup.

## Where CI runs

Each CI job reads its runner from the `CI_RUNS_ON` repository variable. Without the variable, the job runs on GitHub-hosted `ubuntu-latest`. A repo created with `--public` names `ubuntu-latest` in its workflow and ignores the variable, including one set for the organization.

- To move a repo to the desktop runner, run `gh variable set CI_RUNS_ON --repo OWNER/NAME --body '["self-hosted","linux","x64"]'`.
- To move it back, run `gh variable delete CI_RUNS_ON --repo OWNER/NAME`.
- A personal account cannot share one runner across repos. So each repo needs its own runner registration on the desktop.
- Use self-hosted runners only on private repos, because the runner executes the code of every PR branch. Never set `CI_RUNS_ON` on a public repo.
- Set the variable only after the repo's runner shows as online.
