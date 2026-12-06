---
name: coord-autopilot
description: Use when the owner approves unattended work or when an autopilot run needs follow-up.
---

1. Confirm the repo, approved issue numbers, hours, and reviewer with the owner. Use `codex` or `claude` for the reviewer.
   Restrict kit runs to the kit-owner hub because autopilot can launch workers and merge PRs.
2. For each approved issue, run `gh issue edit "$n" --repo "$repo" --add-label autopilot`. The label admits work to the queue.
   Preview the queue and read the reasons for skipped issues before dispatch.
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
