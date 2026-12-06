# agent-kit

Shared tooling for the owner's product repositories. Each product hub uses the same kit checkout. Start Claude Code in a hub and ask for work in plain words. The coordinator skill handles planning, issues, workers, review, and merging the checked PR head.

To create a hub, say “set up a new project for OWNER/NAME.” The coordinator installs and checks it. Start `claude` in the new folder.

The kit's only slash command is `/tidy-memory`. It audits the hub's memory and resume note and asks before applying changes. See the [coordinator guide](skills/coordinator/guide.md) for the hub layout and pstack commands.
