# Merge an approved head

1. Confirm this hub owns the target work. Only the kit-owner hub merges kit PRs, so two coordinators cannot race.
   Set `check` to the required check in `hub.toml`.
2. Run the update below **before every try**, even when GitHub reports a clean branch.
   GitHub can take time to report a branch behind main after another merge.
3. Wait for the update. Read the new head and review any changed diff before merging.

```sh
gh pr update-branch "$pr" --repo "$repo" && sleep 10 &&
  gh pr view "$pr" --repo "$repo" --json headRefOid,mergeStateStatus
```

4. Set `head` to the approved SHA. Fetch that commit so the rules lookup can see files added by this PR.
   Run the merge command below. Include `--rules` when the product has `rules.toml` at the PR head.
   The tool checks that table and the required check on the exact head.
5. If the tool refuses after an update, repeat from step 2 once. Stop on a second refusal and report the evidence.
   Confirm `gh pr view "$pr" --repo "$repo" --json state,mergeCommit` reports `MERGED`. Record the merge commit.

```sh
set -e
git -C "$checkout" fetch --no-tags origin "$head"
test "$(gh pr view "$pr" --repo "$repo" --json headRefOid --jq .headRefOid)" = "$head"
set -- --repo "$repo" --pr "$pr" --check "$check"
if git -C "$checkout" cat-file -e "${head}:rules.toml" 2>/dev/null; then
  set -- "$@" --rules "$checkout/rules.toml"
fi
python3 "$kit/workers/merge_pr.py" "$@"
```

After a confirmed merge the helper removes the clean worker checkout and local branch. From the project hub, run `python3 "$kit/workers/cleanup_worktrees.py" --hub "$hub"` to clean up earlier closed or merged PRs. Inspect the paths it keeps. Worker logs stay in `<repo>-wt/logs/`.
