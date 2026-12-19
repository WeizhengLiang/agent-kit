# Review lens

This file says who judges this work in the real world and which checks that person applies.
The coordinator plans Done items from it. The automated reviewer applies it to each PR.
Reviews read this file from `main`, so a PR never changes the lens that reviews it.
In `shadow` mode, a failed check is a note. A note never blocks a merge.
In `block` mode, a failed `[required]` check requests changes. An `[advice]` check never blocks.
`## Blocking` sets which problems block a merge. With `contract`, only an unmet Done check item, or a failed
`[required]` check in `block` mode, requests changes. Every other problem, such as an edge case, is a note.
With `all`, or without the section, a problem outside the checks, such as an edge case, can also request changes.
The checks keep the mode rules above.
A change to this file is a normal issue and PR. The owner approves each change.

## Mode

shadow

## Blocking

contract

## Judge

Replace this line with one sentence about who judges this work in the real world.

## Checks

<!-- One check per line: - L<n> [required] <check> (source: R<n>). Use [advice] for a check that never blocks.
     Cite more than one source with commas: (source: R1, R2). -->

## Ignore

<!-- One item per line: - <what the judge does not care about>. Reviewers never raise these. -->

## Sources

<!-- One source per line: - R<n> <title>: <link, or "private copy in the hub">; license: <text>; used for: <text>
     Many repositories are public. Name no person, and keep private or paid files out of git. -->
