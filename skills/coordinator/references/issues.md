# Plan and file issues

Plan with the owner in the repo responsible for each change. For engineering design, ask the owner to type `/pstack:architect`, because an agent cannot start that skill. When filing, draft the body from `$kit/templates/github/ISSUE_TEMPLATE/task.yml`, with each form label as a level-three heading. Include the done check and its proof.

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
A kit issue for a new script also needs `workers/kit_map.py` in its Allowed paths, because the table there gives each script its place.

In a kit issue, add the section `### Used by`. The kit starts no worker without it.
For a new feature, give two lines: `- Started by: <path>`, the kit file that starts it (never a `.md` guide), and `- First use: <project>`.
For a fix, a removal or a text change, give the one line `Adds no feature`.

In a kit issue, also list the names that the work changes under `### Changes`, and the names that it only calls or reads under `### Uses`.
The kit then sees which issues can run at the same time. [Parallel work](parallel.md) gives the rules. In another repo, both lists are optional.
Each line is `- <file>: <name>, <name>`. With any other text in the two sections, the kit reads neither list.

```text
### Changes

- workers/daily.py: daily, new report_line
- workers/test_daily.py: new *
- skills/coordinator/references/issues.md: ## Write and file the issue

### Uses

- workers/new_hub.py: command, read_hub
```

- A name is a function, `Class.method`, a class, a variable at the top level of a file, or a heading of a guide with its `#` signs.
- `new <name>` marks a name that does not exist yet. `new *` stands for every name of the file that does not exist yet.
- `*` is the whole file. Use it for a file that is neither Python nor Markdown, and for text outside every name, such as the docstring of a script.
- Do not list imports.

For real-data acceptance, name the local check and expected measurements. Share only measurements and synthetic inputs with workers. Keep personal names, recordings and screenshots in local gitignored folders, outside issues, worker worktrees and logs.

```sh
python3 "$kit/workers/issue_check.py" --repo "$repo" "$draft"
```

Correct errors. Resolve warnings about active work by narrowing paths or sequencing issues.
Resolve the warnings about names as [parallel work](parallel.md) says. The last line shows the plan of the approved open issues.
File the validated body with `gh issue create --repo "$repo" --title "$title" --body-file "$draft" --milestone "$phase"` and record the issue number.

## Suggest pstack for an issue

The `pstack` label makes autopilot start the issue's worker and fix rounds in pstack's poteto-mode.
Suggest the label, with your reason, when you show the owner the draft issue. The owner approves it with the issue.

- **Yes:** a bug with an unknown cause, a new design, or a change across many parts.
- **No:** text, media, settings, or a small change with clear steps.

After the owner approves the label, create it if the repo does not have it, and add it to the issue.
Do this before you add the `autopilot` label, because a queue that runs can start the worker at once.

```sh
gh label list --repo "$repo" --limit 1000000 --json name --jq '.[].name' | grep -qx pstack ||
  gh label create pstack --repo "$repo" --description "Autopilot starts workers in pstack poteto-mode"
gh issue edit "$n" --repo "$repo" --add-label pstack
```

Only autopilot reads the label. When you start the worker with `run_workers.py`, add `--pstack "$n"`.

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
