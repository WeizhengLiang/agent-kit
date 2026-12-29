# Parallel work

Two issues can run at the same time only if neither one changes what the other one changes or uses.
Each issue lists these names: functions, classes, variables and headings. The [issues reference](issues.md) says how to write the two lists.

A lock makes one issue wait until another one is merged. Today the lock compares files, the Allowed paths of the issues.
The kit only watches what a lock on names would do. It warns and counts, and it stops nothing.
After 15 issues with a list, the owner decides whether the lock moves from files to names.

## The four rules

The numbers come from the merged changes of two projects, measured on 2026-12-29.

### One topic, one worker

Keep follow-ups on the same function in one line of work.
Add the follow-up to the open issue, or name that issue under **Blocked by**.

- **Reason:** 59% and 70% of the conflict regions were follow-ups. The later change rewrote lines that the earlier one had just written.
- **Checked by:** `workers/issue_check.py`. It warns `follow-up of #N` when an approved open issue changes the same name.

### Lock functions, not files

Let two issues share a file when they change different functions of it.

- **Reason:** of 58 neighbouring pairs that share a function or a section, 48 conflict in Git. Of 12 pairs that share only a file, 1 conflicts.
- **Checked by:** `workers/names.py`. It only watches this rule. `workers/run_workers.py` and `workers/autopilot.py` still lock files.

### Connection first

When two topics meet in a function, make a tiny first change that fixes this function. Give it an issue of its own, and name it under **Blocked by** in both issues.

- **Reason:** without it, one worker builds on a function while the other worker changes it.
- **Checked by:** `workers/issue_check.py`. It warns `agree on the connection with #N first` when one issue changes a name that the other one uses.

### Grouped merges

When several finished changes wait for the merge, merge them as one group.

- **Reason:** each merge moves `main`. Every other finished PR then needs an update and a new run of the required check.
- **Checked by:** two scripts, which only show the PRs that wait. `workers/autopilot_merge.py` records a `wait` row in the audit log when an approved PR waits for its merge (`MergeStep.merge`). `workers/kit_map.py` reads this row and shows the PR in the step Merge (`work_item`).
- **Not built yet:** the group. `workers/merge_pr.py` merges one PR at a time.

## Read the plan

`workers/issue_check.py` ends with one line about the approved open issues:

```text
plan: 4 approved issues are open. At once: 3 by names, 1 by files. Longest chain: 2 (#7 → #9)
```

An issue counts as approved when it has the label `autopilot` without `needs-owner`, or when it has active work.

- **By names:** the largest group that could run at once with a lock on names. An issue without a `Changes` list can change each file in its Allowed paths. Its `Uses` list still counts.
- **By files:** the largest group that can run at once with today's lock.
- **Longest chain:** the longest row in which each issue waits for the one before it, because of a name or **Blocked by**.

An issue that waits for an open blocker is in neither group.
An issue can use a name that `main` does not have, and that another one of these issues changes or adds. It cannot start before that issue is merged, so it is not in the group by names.

Three rules give the order of the chain. An earlier rule wins:

1. An issue waits for the issues under **Blocked by**.
2. An issue that uses a name that `main` does not have waits for the issue that adds or changes this name.
3. Of two other issues that meet in a name, the one with the higher number waits.

`new *` meets each name that `main` does not have, also when the other issue forgot the word `new`.
So two issues that both list `new *` for a file meet too: they can add the same name. To let both run at once, list the new names.

## Read the watch report

```sh
python3 "$kit/workers/names.py" --repo "$checkout"
```

The report reads the merged PRs whose issues have a `Changes` list. For each PR, it shows the names that changed but were not listed.
A line outside every name counts as `*`. `new *` covers such a line only in a new file.
A comment belongs to the statement below it. Imports and empty lines do not count.
When one of the two commits has a script or a guide that cannot be read, the whole file counts as one name.

Two PRs are neighbours when their commits follow each other on `main`. For neighbours that share a file, the report compares the lock with Git.
A name counts as new when `main` did not have it before the earlier one of the two PRs.
The report applies the later change without the earlier one, and Git shows whether that conflicts:

| | Git conflicts | Git does not conflict |
| --- | --- | --- |
| The lock says wait | right to wait | waited for nothing |
| The lock lets both run | missed a conflict | right to run at once |

The last line has the totals of the first three, and the number of issues so far. The daily report shows this line for the kit under "Merges".
