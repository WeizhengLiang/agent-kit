# Merge an approved head

1. Confirm this hub owns the target work. Only the kit-owner hub merges kit PRs, so two coordinators cannot race.
   Set `check` to the required check in `hub.toml`. Set `head` to the SHA you reviewed and approved.
2. Run the update below **before every try**, even when GitHub reports a clean branch.
   GitHub can take time to report a branch behind main after another merge.
3. Wait for the update. It usually moves the PR head. Keep `head` at the approved SHA.

```sh
gh pr update-branch "$pr" --repo "$repo" && sleep 10 &&
  gh pr view "$pr" --repo "$repo" --json headRefOid,mergeStateStatus
```

4. Run the merge command below. The tool reads the PR head once and fetches it when needed.
   It checks `rules.toml` when that head has one, and the required check, on that exact head. It merges only that head.
   With `--expect-head` it merges a head other than `head` only when the move added main's content and nothing else.
   Otherwise it refuses and names both SHAs and the extra files. Review those files at the new head before you approve it as `head`.
5. If the tool refuses after an update, repeat from step 2 once. Stop on a second refusal and report the evidence.
   Confirm `gh pr view "$pr" --repo "$repo" --json state,mergeCommit` reports `MERGED`. Record the merge commit.

```sh
python3 "$kit/workers/merge_pr.py" --repo "$repo" --pr "$pr" --check "$check" \
  --expect-head "$head" --rules-if-present "$checkout/rules.toml"
```

After a confirmed merge the helper removes the clean worker checkout and local branch. From the project hub, run `python3 "$kit/workers/cleanup_worktrees.py" --hub "$hub"` to clean up earlier closed or merged PRs. Inspect the paths it keeps. Worker logs stay in `<repo>-wt/logs/`.
