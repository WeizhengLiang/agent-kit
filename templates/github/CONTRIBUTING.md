# Contributing

This guide explains how a change reaches `main`. You need a clone of this repository and access to it on GitHub.

## One issue, one branch, one PR

Each change has one issue, one branch and one PR.

1. File the issue on the Task form first.
2. Under **Allowed paths**, list the files that you plan to change.
3. Make one branch for the issue.
4. Open one PR from that branch. Put `Closes #N` in the PR body, where `N` is the issue number. This links the PR to its issue.

## Before you push

Run the commands that `.github/workflows/ci.yml` runs. The README lists them.

## What reviewers check

Reviewers check each PR against the Done check in its issue. They also apply `.github/review-lens.md` on `main`. That file says who judges the work in the real world and which checks that person applies.

## Merge rules

GitHub merges a PR only when both of these are true:

- The required `ci` check is green.
- The branch is up to date with `main`.

When GitHub says that the branch is behind, use **Update branch**. Then wait for `ci` to turn green again.

Merges are squash merges. GitHub deletes the branch after the merge. A PR needs no approving review. These rules also apply to admins.

## Who merges

The repository owner merges PRs.

## Labels

These labels belong to the owner's automation. Never add or remove them.

- `autopilot`
- `needs-owner`
- `autopilot-fix-1`
- `autopilot-fix-2`
- `autopilot-invalid-review-1`
- `autopilot-invalid-review-2`

The `autopilot` label sends an issue to the owner's unattended workers.

## Private data

Never put credentials, personal data or private recordings in git, issues or PRs. Tests use synthetic data.

## Automated workers

The owner also runs automated workers. Their PRs follow the same rules.
