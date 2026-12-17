# Run autopilot

1. Confirm the repo, approved issue numbers, hours, engine and reviewer with the owner. Use `codex` or `claude` for the reviewer.
   Launches and fix rounds use one engine. The default is the stack's `build` row, Claude Code.
   Add `--engine codex` to both commands below to build with Codex.
   Autopilot stops when the worker home of the engine or the reviewer is not ready.
   The Claude reviewer runs in the worker Claude home and counts toward `claude_max_workers`.
   A launch checks the issue again after it gets its run slot, before it creates the worktree.
   A paused, closed or edited issue therefore gets no worker from an old brief.
   A fix round waits for its run slot before it reserves its fix label. A failed Claude result publishes nothing.
   A fix round frees its slot when the engine exits, before it stages, commits and pushes.
   Restrict kit runs to the kit-owner hub because autopilot can launch workers and merge PRs.
2. For each approved issue, run `gh issue edit "$n" --repo "$repo" --add-label autopilot`. The label admits work to the queue.
   Preview the queue and read the reasons for skipped issues before dispatch.
   An open autopilot PR keeps its issue's Allowed paths from new launches, also while it waits or is paused.
   Open PRs whose issues' Allowed paths overlap, or that close the same issue, take their steps one at a time.
   A step that runs goes first, then the PR with the lowest number among those that can take a step this tick.
   The other PR logs `wait` with `PR #<n> goes first: ...` while PR #n has a step to take.
   A PR that cannot take a step keeps no other PR waiting: a draft, one that waits for its checks or for the owner's rerun of a skipped required check, one paused with `needs-owner`, or one skipped for its branch, its scope or its Allowed paths.
   A step that hands a PR to the owner gets a worker slot only after the PRs' own steps.
   A launch pushes its branch once its worker has ended. After the PR closes, such a worktree takes no slot and keeps no paths. Its issue logs `skip` with `finished launch left a worktree` until `workers/cleanup_worktrees.py` or the owner removes the worktree.
3. Start the approved run in the background. Record its PID and console log so the next session can locate it.
4. Read the run's `<repo>-wt/logs/autopilot-*.tsv` through its final row. Follow its evidence paths for failures and skips.
   List issues **and** PRs with `--state all --label needs-owner --limit 1000000`.
   Read every labeled item. Report each decision, the reason, and the next action to the owner.
   Complete the named local real-data checks on merged changes because unattended reviewers use synthetic inputs.

```sh
python3 "$kit/workers/autopilot.py" --repo "$checkout" --hours "$hours" --reviewer "$reviewer" --dry-run
```

Start the run when the preview matches the owner's approval.

```sh
logs="${checkout}-wt/logs"
mkdir -p "$logs"
log=$(mktemp "$logs/autopilot.XXXXXX")
nohup python3 "$kit/workers/autopilot.py" --repo "$checkout" --hours "$hours" --reviewer "$reviewer" >"$log" 2>&1 </dev/null &
echo "$! $log"
```

`workers/autopilot.py` holds the command line, the run loop and the queue, and `autopilot_github.py` holds the commands, GitHub reads and audit log that every module shares.
Each item runs in `autopilot_job.py`, which calls the steps in `autopilot_ci.py`, `autopilot_review.py`, `autopilot_merge.py` and `autopilot_fix.py`.
