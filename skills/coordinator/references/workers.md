# Start workers

Workers run on one of two engines. The `build` row in the kit's `stack.toml` names the default engine.
The default is Claude Code (`claude -p` with Opus at `xhigh` effort). Add `--engine codex` to use Codex (`codex exec`).
Codex runs without fast mode, to save the limit of the Plus plan.

1. Read the issues in the target repo. Confirm blockers have closed and compare scopes with active workers and open PRs.
   Only the kit-owner hub dispatches kit workers.
2. Set `checkout` to the local product checkout. Pass all parallel issue numbers to one launcher invocation.
   The launcher compares their globs. Sequence overlapping issues because concurrent workers could change the same files.
3. Replace the example numbers below with the approved issue numbers. Preview and start that group in the same shell.
   The launcher gives each worker a worktree, an empty `GH_CONFIG_DIR`, and the worker home of its engine.
   It refuses to start a worker when that home is not ready. It then prints the setup and login commands.
   At most `claude_max_workers` kit-started Claude runs go at once across all hubs. Other Claude runs wait for a slot.
   Never copy credentials. The launcher publishes the PR using the coordinator's access.
4. Record the PID and log path. Read each worker report and the `Worker usage` line in its PR before deciding the outcome.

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
The Claude home holds only the pinned pstack, the pstack model rule and the worker settings.
The model rule comes from `templates/claude-workers/pstack-models.md`.
The settings run Bash in the sandbox with network access and without permission prompts.
Sandboxed commands can write only to the worktree and the uv cache.
The settings deny the commands that `hooks/codex-guard.rules` forbids.
Each Claude run excludes the hub's `CLAUDE.md` and the other instruction files above the worktree.
