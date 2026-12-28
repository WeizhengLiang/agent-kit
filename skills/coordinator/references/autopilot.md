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
   When the issue also has the `pstack` label, its worker and each fix round start in pstack's poteto-mode. The [issues reference](issues.md) says when to suggest that label.
   Preview the queue and read the reasons for skipped issues before dispatch.
   An open autopilot PR keeps its issue's Allowed paths from new launches, also while it waits or is paused.
   Autopilot skips a PR from a fork and starts no step for it. The owner reviews and merges that PR by hand.
   Open PRs whose issues' Allowed paths overlap, or that close the same issue, take their steps one at a time.
   A step that runs goes first, then the PR with the lowest number among those that can take a step this tick.
   The other PR logs `wait` with `PR #<n> goes first: ...` while PR #n has a step to take.
   A PR that cannot take a step keeps no other PR waiting: one that waits for its checks or for the owner's rerun of a skipped required check, one paused with `needs-owner`, or one skipped for its branch, its scope or its Allowed paths.
   Autopilot neither reviews nor merges a draft, so a draft whose checks passed keeps no PR waiting.
   A draft that is behind main or has failed checks still takes its update or fix step, and an overlapping PR waits for it. Marking a PR as a draft does not unblock another PR.
   A step that hands a PR to the owner gets a worker slot only after the PRs' own steps. While it runs, it keeps its slot and its issue's paths from launches, and no PR waits for it.
   A launch's worktree takes a worker slot and keeps its issue's paths until the launch pushes the branch with `git push -u`, whatever branches the remote's fetch refspec maps.
   Then the PR from that branch keeps the paths from launches until GitHub shows it closed, also before GitHub lists it or links it to the issue. Until GitHub links it, the issue logs `wait` with `PR #<n> is open; GitHub does not list it as closing this issue yet`.
   A pushed branch from which GitHub shows no PR keeps the paths too. Its issue, and the issue of a branch whose PR closed, logs `skip` with `finished launch left a worktree` until `workers/cleanup_worktrees.py` or the owner removes the worktree.
3. Start the approved run in the background. Record its PID and console log so the next session can locate it.
4. Read the run's `<repo>-wt/logs/autopilot-*.tsv` through its final row. Follow its evidence paths for failures and skips.
   Each review keeps its parsed verdict in the `reviews/` folder beside the audit log, as `pr<N>-<first 12 characters of the head>.json`.
   A later review of the same head gets a file of its own: `-2.json`, `-3.json` and so on. No review replaces an earlier one.
   The file holds the findings, the notes, the lens mode and the lens check ids. The `review` row names it as its evidence.
   The file stays empty if the reviewer returned no valid verdict. If the verdict could not be kept, a `failure` row says so, and the verdict still applies.
   Grade the findings and notes as `review-lens.md` describes under "Measure the reviewer".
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
