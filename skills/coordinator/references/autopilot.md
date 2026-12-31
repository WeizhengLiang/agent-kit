# Run autopilot

1. Confirm the repo, approved issue numbers, hours, engine and reviewer with the owner. Use `codex` or `claude` for the reviewer.
   Without `--reviewer`, Codex reviews. On a machine where `/agent-kit:setup` saved Claude as the only engine, Claude reviews. The kit map shows the reviewer.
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
   Autopilot launches an issue only when its Allowed paths overlap none of these: an issue with a running step, an issue that an open PR from a branch of the repo closes, and an issue with a launch worktree.
   A launch worktree is one directly in `<repo>-wt/`, on a branch that starts with an issue number. The owner's checkout and each other worktree reserve no paths, whatever their branch is.
   A PR from a fork reserves no paths. The issue that it closes still gets no worker, and the issue's `skip` row names the PR.
   A closed issue counts too, until its step ends, its PR closes and its worktree is gone. A running step keeps the paths it started with until it ends, also if its issue is edited. The open PR counts also while it waits or is paused.
   An issue that cannot be read or has no readable Allowed paths reserves every path. The `skip` row names the other issue, also when no worker slot is free.
   A stopped worker leaves its launch worktree and its branch. When the issue has no open PR, autopilot goes on with that work by itself:

   - **The worker had finished:** autopilot opens the PR of the commit that the launch made, with an `opened` row. It starts no new worker.
   - **The worker had not finished:** autopilot moves the worktree to `<repo>-wt/stopped/`, with a `move` row, and gives the branch the same new name. Every change stays there. Then autopilot launches the issue again from the beginning. It does this once for each issue.
   - **The worker stopped a second time, or autopilot cannot go on:** autopilot moves nothing more and gives the issue the label `needs-owner`. The `skip` row names the folder and the reason. Check that folder, and one of the issue in `stopped/`, for unfinished changes. Ask the owner which ones to keep. Then remove the worktree outside `stopped/`, its branch and the label. The issue can then start again.

   Autopilot never deletes a worktree in `stopped/`. When the owner no longer needs one, remove it and its branch.
   After a network failure, a `failure` row says that the folder stays for now. The next poll tries again.
   If GitHub has an open PR of the branch but does not link it to the issue, the `wait` row names that PR. Add the line `Closes #<issue>` to the PR's text if it is missing.
   If the PR of the branch is closed or merged, the worktree stays, and the `skip` row names the PR. `workers/cleanup_worktrees.py` removes that worktree when it holds no other changes.
   While its worker still runs, the issue gets a `wait` row. With `needs-owner` it gets a `skip` row that says so. Keep that worktree until the worker ends.
   With `needs-owner` and no running worker, the `skip` row names the worktree's folder. Autopilot goes on with it only after the label is gone.
   Autopilot's own running jobs and the workers that `workers/issue_check.py` finds count against `--max-workers`. A worktree without a running worker does not.
   Autopilot skips a PR from a fork and starts no step for it. The owner reviews and merges that PR by hand.
   The steps of open PRs do not wait for each other's Allowed paths. Two overlapping PRs can cost one more branch update or conflict fix.
   Autopilot neither reviews nor merges a draft, but a draft that is behind main or has failed checks still takes its update or fix step.
   A step that hands a PR to the owner gets a worker slot only after the PRs' own steps.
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
