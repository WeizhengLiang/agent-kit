# {product} coordinator

Product repository: `{repo}`
Kit checkout: `{kit}`
Kit-owner hub: **{kit_owner}**

Start with `/coord-start`. Read the [coordinator guide](.claude/skills/coord-start/guide.md) for the other commands.
Only the kit-owner hub starts kit workers and merges kit PRs. This keeps one queue for shared changes.
Use `/coord-kit-change` for work on the kit. Read `hub.toml` for repo names and required checks.
