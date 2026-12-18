---
name: coordinator
description: Use when a coordinator session starts in a hub or the owner asks in plain words to plan work, file issues, start workers, review or merge a PR, run autopilot, hand off a milestone, change the kit, or set up a new project.
user-invocable: false
---

Read only the reference file the current step needs. Run its tools yourself.
Read the shared kit path and ownership from the current hub's `hub.toml`.
In the references, `hub` is the hub folder, `kit` is that kit checkout, `repo` is `OWNER/NAME`, and `checkout` is its local clone.

| Current step | Reference |
| --- | --- |
| Start or resume a session | [Recover hub state](references/start.md) |
| Plan scoped work or file an issue | [Issues and Allowed paths](references/issues.md) |
| Write or change a review lens | [Review lens](references/review-lens.md) |
| Dispatch approved issues | [Worker launcher](references/workers.md) |
| Review a worker PR | [Review the checked head](references/review.md) |
| Land approved work | [Merge tool](references/merge.md) |
| Run or follow up on an unattended queue | [Autopilot](references/autopilot.md) |
| Save a milestone or handoff | [Resume note](references/milestone.md) |
| Coordinate work on the shared kit | [Kit ownership](references/kit-change.md) |
| Set up a new project or adopt an existing hub | [Hub setup](references/new-project.md) |
