# Start workers

Workers run on one of two engines. The `build` row in the kit's `stack.toml` names the default engine.
The default is Claude Code (`claude -p` with Opus at `xhigh` effort). Add `--engine codex` to use Codex (`codex exec`).
Add `--fast` to one Codex launch to run it in fast mode (`-c service_tier="fast"`) when speed matters: it spends the Pro plan's allowance faster.
Claude launches refuse `--fast`, because Claude fast mode is billed as extra usage credits.
Codex workers and reviews use the newest model listed in the worker Codex home's `models_cache.json` (`model = "latest"`). Each launch passes it at once, and reviews, which read the home's `config.toml`, move to it when setup runs again.
A `--dry-run` line shows the model as `-c model="…"`, and each run's log and its PR's `Worker usage` line name it, followed by `fast mode` for a fast run.

1. Read the issues in the target repo. The launcher now checks active work and blockers before it starts any worker, and a `--dry-run` checks the same.
   Active work means issues with a running worker (as `workers/issue_check.py` finds it) or an open PR that closes them.
   The launcher refuses an issue whose `Blocked by` names an issue that is still open, and an issue that is active itself.
   It also refuses an issue whose Allowed paths overlap those of an open active issue. An active issue without readable Allowed paths blocks every launch.
   `--allow-overlap` skips only the Allowed paths checks. The launcher names each refused issue, and then it starts none of the launch's issues.
   Only the kit-owner hub dispatches kit workers.
2. Set `checkout` to the local product checkout. Pass all parallel issue numbers to one launcher invocation.
   The launcher compares their globs. Sequence overlapping issues because concurrent workers could change the same files.
3. Replace the example numbers below with the approved issue numbers. Preview and start that group in the same shell.
   The launcher gives each worker a worktree, an empty `GH_CONFIG_DIR`, and the worker home of its engine.
   It refuses to start a worker when that home is not ready. It then prints the setup and login commands.
   At most `claude_max_workers` kit-started Claude runs go at once across all hubs. Other Claude runs wait for a slot.
   A Claude launch takes its slot before it creates the worktree, and checks the home again after the wait.
   Never copy credentials. The launcher publishes the PR using the coordinator's access.
4. Record the PID and log path. Read each worker report and the `Worker usage` line in its PR before deciding the outcome.
   A Claude run prints stream-json events to `logs/<n>.jsonl`. A background subagent or a scheduled reminder that wakes
   the run after a reply starts another result, so a run can end with several.
   The launcher saves every result text in order to `logs/<n>.result.md`, under `Result 1 of 3` headings and so on.
   The PR's worker report shows them all when they fit GitHub's 65,536-character PR body limit.
   Otherwise it shows the longest result and the last one, cut at the limit if needed, with a note.
   Then read the whole report in `logs/<n>.result.md`. The `Worker usage` line adds up the turns of all results.
   It takes tokens, cost and subagents from the last result, which covers the whole run.
   When any result failed, the launcher and autopilot fix rounds publish nothing.

```sh
set -e
set -- 12 15
python3 "$kit/workers/run_workers.py" --repo "$checkout" --dry-run "$@"
logs="${checkout}-wt/logs"
mkdir -p "$logs"
log=$(mktemp "$logs/dispatch.XXXXXX")
nohup python3 "$kit/workers/run_workers.py" --repo "$checkout" "$@" >"$log" 2>&1 </dev/null &
echo "$! $log"
```

## Prepare the worker homes

Run each setup once, and again after the pstack pin or the kit's worker settings change.
`stack.toml` names the homes: `worker_claude_home` and `worker_codex_home`.

```sh
cd "$kit" && uv run python workers/setup_claude_home.py
cd "$kit" && uv run python workers/setup_codex_home.py
```

Each setup prints a one-time login command. Give it to the owner, for example `CLAUDE_CONFIG_DIR=~/.claude-workers claude auth login`.
The two worker homes must be separate from each other and from the owner's `~/.claude` and `~/.codex`.
`new_hub.py --check` and `stack_check.py --installed` check both homes.

The Claude home holds only the pinned pstack, the pstack model rule and the worker settings.
The settings set `syncClaudeAiSkills` to `false`, so workers load only pstack and Claude Code's own skills.
Otherwise the first logged-in run downloads the account's claude.ai skills to `skills/synced`, and the readiness check refuses the home.
The settings also set `syncClaudeAiPlugins` to `false`, which turns off claude.ai plugin sync for workers.
The model rule comes from `templates/claude-workers/pstack-models.md`.
Setup writes the whole `settings.json`. The readiness check refuses any other key, such as `env` or `hooks`.
Setup also refuses a home whose plugin folders link out of it.
The home must use its own claude.ai login. The kit removes API keys and other login overrides from every Claude run.
Each run sets `CMUX_CLAUDE_HOOKS_DISABLED=1`, so cmux adds no notification hooks to worker runs.
The settings run Bash in the sandbox with network access and without permission prompts.
Sandboxed commands can write only to the worktree and the uv cache.
The run adds the worktree with `--add-dir` and grants the uv cache as a sandbox write path.
The cache is not an added directory, so a `CLAUDE.md` that one build leaves there never reaches the next build.
The home settings grant no other directory.
The settings deny the commands that `hooks/codex-guard.rules` forbids.
They also deny reads of credential stores to Bash and to Claude's file tools:
`~/.ssh`, `~/.config/gh`, `~/.git-credentials`, `~/.config/git/credentials`, `~/.netrc`, the login keychain
(`~/Library/Keychains`), the owner's `~/.claude`, `~/.claude.json` and `~/.codex`, and the worker Codex home.
When the launcher sets `XDG_CONFIG_HOME` or `GH_CONFIG_DIR`, the rules also cover the git and gh stores there.
Run setup in the same environment as the launcher. Otherwise the readiness check refuses the home.
The keychain rule matters because `gh` keeps its token there.
Each Claude run loads only the home's settings (`--setting-sources user`).
A checkout's `.claude/settings.json` therefore cannot turn the sandbox off or add hooks.
The run loads the repository's own `CLAUDE.md`. It excludes the hub's `CLAUDE.md` and the other instruction files above the worktree.
The run carries `--name <worktree>`, so `workers/issue_check.py` sees it as active work.

The Codex home must not set `service_tier`, so a launch without `--fast` never uses fast mode. Setup removes the key.
Each Codex run also passes `-c service_tier="default"`, or `"fast"` with `--fast`, which outranks a trusted checkout's `.codex/config.toml`.

Setup writes the `agent-kit-worker` permission profile to the Codex home and selects it with `default_permissions`.
The profile extends Codex's `:workspace` profile. It writes to the worktree, the uv cache and the temp folders, keeps `.git`, `.agents`, `.codex` and `.aws` read-only in them, and has network.
It denies reads of the same credential stores as the Claude settings, with the worker Claude home in place of the worker Codex home.
It also denies the Codex home's `auth.json`. Workers keep reading the rest of that home, which holds pstack.
Setup removes `sandbox_mode` from the home, because it makes Codex ignore the profile.
Setup keeps `[sandbox_workspace_write]`, whose settings restrict the older sandbox that the launcher still selects.
The readiness check refuses `sandbox_mode`, a missing profile and a profile with a missing deny.

Remaining exposure, inferred from Codex's sandbox policy because the live probe below has not run yet: Codex workers can still read the credential stores and look up keychain items.
`workers/run_workers.py` starts each Codex worker with `-s workspace-write`. That flag, or `sandbox_mode` in any loaded config, makes Codex ignore every permission profile and use its older sandbox, which reads every file.
With network on, that sandbox can also reach the keychain service. Codex's `config.toml` has no read deny for that sandbox.
Removing `-s workspace-write` from the launcher applies the profile. The owner decides that change.
Until then, setup writes a warning to the home's `developer_instructions`, which every Codex worker run gets as a developer message.
It names the stores and tells the worker never to read them or look up keychain items. The readiness check refuses a home without it.
A test fails once the launcher stops overriding the profile, so the warning and this paragraph go with the flag.
Codex reviews pass `-s read-only` and their own `developer_instructions`, so they can read every file too, without network or the warning.
The live probe measures each read in a real `codex exec` worker run, with the launcher's command and with it minus `-s`.
It uses only synthetic files, synthetic keychains and folder listings. The same synthetic items in a readable folder are controls that the run must read.
A read counts when the synthetic secret reaches stdout. A denial counts only with `Operation not permitted` on stderr. Any other result is inconclusive and fails the probe.
The keychain lookup and the read of the keychain file are separate items, so a lookup counts as denied only on its own denial.
It spends the worker Codex login's limit. The launcher's command fails it until the launcher drops `-s`:
`AGENT_KIT_CODEX_READ_PROBE=1 uv run pytest workers/test_setup_codex_home.py -k live -s`.
`stack_check.py` requires `worker_claude_home` and `claude_max_workers` when a build row uses Claude Code.
It also requires the `build` and `build-option` rows to name different engines.
