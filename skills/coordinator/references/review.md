# Review a worker PR

Use the shipping playbook in pstack's poteto-mode skill for the verdict. It counts only when an independent agent runs the change as a user would.

1. Read the linked issue, its Allowed paths, and the worker report in the PR body.
   Record the base and head with `gh pr view "$pr" --repo "$repo" --json body,baseRefOid,headRefOid,closingIssuesReferences`.
2. Get CI evidence with `gh api "repos/$repo/commits/$head/check-runs" --paginate`.
   Match the required check from `hub.toml`, its head SHA, and a completed success. An older green run can survive a push.
3. Fetch the PR head and base into the local checkout. Read `git -C "$checkout" diff --stat "$base...$head"`.
   Save the issue body with `gh issue view "$n" --repo "$repo" --json body --jq .body >"$body"`.
   Run the scope check below, which also checks both sides of renames.
   Inspect code where the report, stats, or acceptance evidence leaves a question.
   A coordinator review also applies the [review lens](review-lens.md) on `main`, never the PR's copy.
4. Run any named real-data check yourself in a local review checkout. Keep personal data in gitignored folders outside worker worktrees.
   Compare measurements with the issue.
5. Choose one outcome. **Merge** with the merge reference when the evidence meets the done check.
   **Merge and file a fix issue** for an accepted partial result. Include the measured findings and remaining acceptance criteria.
   **Close with findings** when the change fails acceptance or introduces a regression. Leave evidence on the PR.
6. After a merge, repeat the named real-data check on merged main. Record measurements and file any newly observed failure.
   Edit a worker branch only to resolve a merge conflict. A review finding or fix issue preserves responsibility for other changes.

```sh
python3 - "$kit" "$checkout" "$base...$head" "$body" <<'PY'
import sys
from pathlib import Path
kit, checkout, revisions, body = sys.argv[1:]
sys.path.insert(0, str(Path(kit) / "workers"))
import run_workers as launcher
allowed = launcher._allowed_paths(Path(body).read_text(encoding="utf-8"))
changed = launcher._changed_paths(Path(checkout), launcher._run, revisions)
launcher._check_changed_paths(changed, allowed)
PY
```
