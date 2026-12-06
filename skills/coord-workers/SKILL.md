---
name: coord-workers
description: Use to dispatch background Codex workers for approved issue numbers with disjoint scopes.
---

1. Read the issues in the target repo. Confirm blockers have closed and compare scopes with active workers and open PRs.
   Use `/coord-kit-change` for kit issues. One hub controls the kit queue.
2. Set `checkout` to the local product checkout. Pass all parallel issue numbers to one launcher invocation.
   The launcher compares their globs. Sequence overlapping issues because concurrent workers could change the same files.
3. Replace the example numbers below with the approved issue numbers. Preview and start that group in the same shell.
   The launcher provides each worker a worktree, an empty `GH_CONFIG_DIR`, and the configured worker Codex home.
   Never copy credentials. The launcher publishes the PR using the coordinator's access.
4. Record the PID and log path. Read each worker report in its PR before deciding the outcome.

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
