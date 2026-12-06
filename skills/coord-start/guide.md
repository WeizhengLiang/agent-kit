# Coordinate a product

Start one Claude Code session in each hub. The coordinator plans with the owner, writes issues, starts workers, reviews, and merges.
Workers implement changes. Every repository change needs an issue in that repository and a reviewed PR.
The owner trusts a green required check on the exact head.

## Set up a hub

Use Python 3.11 or later. Set `kit` to the absolute path of the shared agent-kit checkout.
Set `hub` to the new start folder and `repo` to the product's `OWNER/NAME`.

```sh
python3 "$kit/workers/new_hub.py" --hub "$hub" --repo "$repo" --dry-run
python3 "$kit/workers/new_hub.py" --hub "$hub" --repo "$repo"
python3 "$kit/workers/new_hub.py" --check --hub "$hub"
```

The installer expects the required job `ci` for products and `check` for agent-kit.
Pass `--required-check NAME` during installation for another job.
For an existing hub, add `--adopt`. The installer keeps existing files and records sibling checkouts.
Only the designated kit-owner hub adds `--kit-owner`. It starts kit workers and merges kit PRs for all products.

Run the production adoption from its permanent kit checkout after the change merges.

```sh
hub=/Volumes/DevSSD/dev/production
kit="$hub/agent-kit"
python3 "$kit/workers/new_hub.py" --adopt --kit-owner --hub "$hub" --repo WeizhengLiang/pokerlab
python3 "$kit/workers/new_hub.py" --check --hub "$hub"
```

Read each failed check. The owner runs the printed branch protection and merge settings commands.
Use `--check --create-labels` to add missing queue labels.
Install the product issue form at `.github/ISSUE_TEMPLATE/task.yml` through a product issue and PR.
Use the kit source at `templates/github/ISSUE_TEMPLATE/task.yml`.

Tell the owner before each GitHub login, Codex login, or macOS permission prompt. Each step needs the owner's attention.
If the worker home check fails, run `python3 "$kit/workers/setup_codex_home.py"` and use its printed login command.
Never copy credentials. Each worker uses the worker Codex home and an empty GitHub configuration directory.

## Hub layout

| Path in the hub | Purpose |
| --- | --- |
| `CLAUDE.md` | Product, repo, kit checkout, and ownership for the session. |
| `hub.toml` | Kit path, kit ownership, and each expected repo with its required check. |
| `<repo>/` | Product checkout. The kit checkout can live in a different hub. |
| `<repo>-wt/<branch>/` | One worktree per worker branch. |
| `<repo>-wt/logs/` | Worker reports, logs, and autopilot TSV files. |
| `.claude/skills/<name>/` | Links to skill folders in the shared kit. A kit pull updates all links. |
| `notes/coordinator-resume.md` | Current state and next actions for this hub. |

For additional repos, add their `"OWNER/NAME" = "required job"` entries under `[repos]` in `hub.toml`.
The inventory lets the check report a missing checkout. Use the recorded kit path for each command.
In the skills, `checkout` means the local repo folder. Use `repo` for its GitHub `OWNER/NAME`.

## Choose a skill

| When | Command |
| --- | --- |
| Start a session or recover after interruption | [/coord-start](SKILL.md) |
| Prepare and validate an issue before filing | [/coord-issue](../coord-issue/SKILL.md) |
| Dispatch approved, disjoint issues in the background | [/coord-workers](../coord-workers/SKILL.md) |
| Decide a worker PR against its issue and measurements | [/coord-review](../coord-review/SKILL.md) |
| Update a reviewed PR, merge its checked head, and confirm the result | [/coord-merge](../coord-merge/SKILL.md) |
| Start an approved unattended queue or read its results | [/coord-autopilot](../coord-autopilot/SKILL.md) |
| Replace the handoff note at a milestone | [/coord-milestone](../coord-milestone/SKILL.md) |
| Route a shared change to the kit-owner hub | [/coord-kit-change](../coord-kit-change/SKILL.md) |

Use at most four agents per workflow to keep coordination manageable. Count Codex workers separately.
Write files, issues, commits, and PRs in English. Follow the owner's ASD-STE100 style so handoffs stay clear.
Use active voice, at most 20 words per sentence, and one term for each concept.
