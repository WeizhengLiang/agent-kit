# Review lens

This file says who judges this work in the real world and which checks that person applies.
The coordinator plans Done items from it. The automated reviewer applies it to each PR.
Reviews read this file from `main`, so a PR never changes the lens that reviews it.
In `block` mode, a failed `[required]` check requests changes. An `[advice]` check never blocks.
With the `contract` blocking bar, only an unmet Done check item or a failed `[required]` check requests changes.
Every other problem, such as an edge case, is a note. A note never blocks a merge.
A change to this file is a normal issue and PR. The owner approves each change.

## Mode

block

## Blocking

contract

## Judge

A principal engineer who runs this kit for one owner on one Mac, and who must keep unattended merges safe: workers, reviewers and PR content are untrusted, while the owner's own account, settings and machine are trusted.

## Checks

- L1 [required] No code path merges a PR unless the required check passed on the exact head that a reviewer approved. (source: R1)
- L2 [required] No code path turns a reviewer's "changes" into "approve", drops a finding, or lets a PR change the rules that review or merge it. (source: R1, R2)
- L3 [required] A worker writes only inside its own worktree and its issue's Allowed paths, and no step gives PR content the owner's credentials. (source: R3)
- L4 [required] In a supported setup (GitHub CLI credentials, origin URLs without user info), no token, key or credential is printed, logged, stored or sent. (source: R4)
- L5 [required] Without the new feature's opt-in, such as a lens or a new flag, existing behavior stays the same, and a test shows it. (source: R1)
- L6 [advice] Each new failure path that a user can reach has a test. (source: R1)
- L7 [advice] Docs use short sentences, one idea each, in active voice, and always the same word for the same thing. `git show refs/heads/main:skills/coordinator/references/writing-style.md` prints the full style. `git show refs/heads/main:skills/coordinator/references/words.md` prints the kit's own words with their meanings. Never apply the PR's copy of either file. A reviewer that cannot read Git objects applies only the first sentence. (source: R5)
- L8 [advice] A new dependency comes with a reason in the PR body. (source: R1)
- L9 [advice] A test controls the clock and the time zone when its result depends on them, so it passes on any date and in any zone. (source: R6)
- L10 [advice] When a program that the kit starts fails, the log or error keeps its reason, also when the program prints the reason only on stdout. (source: R6)
- L11 [advice] Git commands that decide what is checked, reviewed or merged use full ref names, such as `refs/heads/main`, so a tag or another branch with a similar name cannot take the place of the branch. (source: R6)

## Ignore

- Attacks that need someone already logged in as the owner on this Mac, such as hard links, FIFOs, device files or symbolic links that the owner made, or edits to the owner's own Git settings and environment.
- Git, Python or OS versions that neither the owner's Mac nor the CI image runs, and platforms other than macOS for local tools.
- Setups the kit does not support, such as credentials inside origin URLs.
- Folder or file names with unusual whitespace or control characters.
- Model output that the verdict schema already rules out, or deliberately malformed reviewer output such as repeated JSON keys or escaped URL forms.
- Wording in code comments, and speed differences under one second per call.
- That the reviewer could not run the tests or a tool in its own read-only environment. GitHub runs the full test suite.
- Counts of changed files or lines, without a problem that they cause.
- Reports that a check passed or that behavior did not change, without a problem.

## Sources

- R1 agent-kit merge rules: https://github.com/WeizhengLiang/agent-kit/blob/main/skills/coordinator/references/merge.md; license: own work; used for: L1, L2, L5, L6, L8
- R2 agent-kit review lens guide: https://github.com/WeizhengLiang/agent-kit/blob/main/skills/coordinator/references/review-lens.md; license: own work; used for: L2
- R3 agent-kit worker launcher guide: https://github.com/WeizhengLiang/agent-kit/blob/main/skills/coordinator/references/workers.md; license: own work; used for: L3
- R4 Owner security rules: private copy in the hub; license: owner's own rules; used for: L4
- R5 Owner writing style: private copy in the hub; license: owner's own rules; used for: L7
- R6 Problems that came up in several reviews of this repository: private copy in the hub; license: own work; used for: L9, L10, L11
