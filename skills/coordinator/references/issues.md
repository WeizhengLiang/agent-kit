# Plan and file issues

Plan with the owner in the repo responsible for each change. For engineering design use pstack's architect skill. When filing, draft the body from `$kit/templates/github/ISSUE_TEMPLATE/task.yml`, with each form label as a level-three heading. Include the done check and its proof.

## Agree the phases

A phase is a part of the project with a result that the owner can check. Agree the phases with the owner before you file a repo's first issue.
Create one GitHub milestone for each phase in each repo that it changes:

```sh
gh api "repos/$repo/milestones" -f title="$phase"
```

Create them in the order of the work. The map orders phases by milestone number, and shows the first open one as `now`.
When the owner accepts a phase, close its milestone with `gh api --method PATCH "repos/$repo/milestones/$number" -f state=closed`.
Give an open issue its phase with `gh issue edit "$n" --repo "$repo" --milestone "$phase"`.
An issue in another hub's repo, such as a kit request, gets its phase from that hub.

## Write and file the issue

Read the [review lens](review-lens.md) on `main`, when the repo has one. Turn its relevant `[required]` checks into Done items.

Give repo-relative globs under **Allowed paths**. Separate them with spaces or commas. Put globs containing either in backticks. Under **Blocked by**, give issue numbers such as `#12 #15`, or `none`.

For real-data acceptance, name the local check and expected measurements. Share only measurements and synthetic inputs with workers. Keep personal names, recordings and screenshots in local gitignored folders, outside issues, worker worktrees and logs.

```sh
python3 "$kit/workers/issue_check.py" --repo "$repo" "$draft"
```

Correct errors. Resolve warnings about active work by narrowing paths or sequencing issues. File the validated body with `gh issue create --repo "$repo" --title "$title" --body-file "$draft" --milestone "$phase"` and record the issue number.

## Test the context with a fresh agent

Do this test before the first worker of a repo starts, and after a large change to its `AGENTS.md`. It shows what a worker cannot learn from the repo and its issue.

1. Clone the repo's `main` to a temporary folder outside the hub.
2. Start one subagent with only the folder path and the draft issue. Tell it to read nothing else and to change nothing.
3. Ask it to return three lists:
   - Facts that it needs but cannot find.
   - Statements that disagree.
   - Facts that stand in more than one place.
4. Put each missing fact in its place:
   - Put a fact that most tasks need in `AGENTS.md` through an issue.
   - Put a fact for this task in the draft issue.
   - Keep a private fact in `$hub/notes/`, out of the issue and the repo. Check it when you review the PR.
5. Repeat the test once at most.
