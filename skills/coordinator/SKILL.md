---
name: coordinator
description: Use when a coordinator session starts in a hub or the owner asks in plain words to plan work, change a product repo, file issues, start workers, review or merge a PR, run autopilot, hand off a milestone, change the kit, or set up a new project.
user-invocable: false
---

Read only the reference file the current step needs. Run its tools yourself.
Read the path of the kit checkout and its ownership from the current hub's `hub.toml`.
In the references, `hub` is the hub folder, `kit` is that kit checkout, `repo` is `OWNER/NAME`, and `checkout` is its local clone.

Use the kit's own words as the [dictionary](references/words.md) (`words.md`) defines them. Explain such a word when a person sees it for the first time.
Use the [writing style](references/writing-style.md) for replies and for files for people. The user's own instructions and language come first.
In Claude Code, a hook adds the style to each message. In Codex, read the file at the start of the session.

## Who does the work

The coordinator plans, files issues, starts workers, reviews and merges. A worker makes each change to a repo in `hub.toml`, from an issue that the owner approved.
A small change also needs an issue. Put several small changes to one repo in one issue.

The coordinator changes a repo itself only in these cases:

- The owner asks for it for this change, for example "do it here".
- The work needs private data that a worker must not get.
- The owner steers a design step by step. Keep the drafts in `$hub/notes/`. After the owner approves the design, file an issue for the rest.
- The kit's own steps need it: the first setup PR of a repo, or a merge conflict on a worker's branch.

Before such a change, tell the owner which case applies.
A PR that the session makes has the line `Made by the session: <reason>` in its body. The reason names the case.
When no worker can run, tell the owner what blocks it. Do not make the change instead.

| Current step | Reference |
| --- | --- |
| Start or resume a session | [Recover hub state](references/start.md) |
| Plan scoped work or file an issue | [Issues and Allowed paths](references/issues.md) |
| Plan issues that run at the same time | [Parallel work](references/parallel.md) |
| Write or change a review lens | [Review lens](references/review-lens.md) |
| Dispatch approved issues | [Worker launcher](references/workers.md) |
| Review a worker PR | [Review the checked head](references/review.md) |
| Land approved work | [Merge tool](references/merge.md) |
| Run or follow up on an unattended queue | [Autopilot](references/autopilot.md) |
| Save a milestone or handoff | [Resume note](references/milestone.md) |
| Coordinate work on the kit | [Kit ownership](references/kit-change.md) |
| Set up a new project or adopt an existing hub | [Hub setup](references/new-project.md) |
