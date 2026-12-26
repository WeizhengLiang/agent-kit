# Start or resume

Read the hub's `CLAUDE.md`, `hub.toml`, `notes/coordinator-resume.md`, and this hub's Claude memory index if present.
Run `python3 "$kit/workers/new_hub.py" --check --hub "$hub"` and identify failures that affect the requested work.

List open issues and PRs for each configured repo and the kit once. Get the kit's origin with `git -C "$kit" remote get-url origin`.

```sh
gh issue list --repo "$repo" --state open --limit 1000000
gh pr list --repo "$repo" --state open --limit 1000000
```

Count the merged PRs without an issue. Run this command once for each configured repo:

```sh
gh pr list --repo "$repo" --state merged --limit 20 --json number,closingIssuesReferences \
  --jq '"\(map(select(.closingIssuesReferences == [])) | length) of the last \(length) merged PRs closed no issue"'
```

Match live processes from `ps -axww -o pid=,command=` to the checkouts and worktrees. Use their current logs in `<repo>-wt/logs/` to identify workers and autopilot runs. Reconcile the resume note with live state. Give one status line with open work, active runs and blockers, then act on the owner's request.
In the status line, include the number of merged PRs that closed no issue for each repo where it is not 0. The number is information for the owner and never blocks work.
