# Set up a new project

The owner can run `/new-project OWNER/NAME [FOLDER]` in any Claude Code session. For a setup request in a hub, read `kit` from its `hub.toml` and run the same script from the session's start folder. Append the requested folder as one quoted argument when supplied.

```sh
uv run --project "$kit" python "$kit/skills/new-project/run.py" "$repo"
```

To adopt or refresh an existing hub, pass its folder and `--adopt`. Preserve its recorded ownership. Pass `--kit-owner` only for the designated owner hub. Use `--required-check NAME` when the required job differs from the default (`ci` for products, `check` for agent-kit).

On refresh, the script updates the repository list in a kit-generated guide. Preserve the owner's text and current handoff when updating obsolete startup instructions.

Adopt each existing hub to add its absolute folder to the kit-owner hub's `hubs.toml`. Installation refreshes the registered hubs' Claude deny rules and preserves their custom settings. If a project check reports a missing `from:<hub name>` label, run `python3 "$kit/workers/new_hub.py" --hub "$hub" --check --create-labels`.

Report only failures and the launch step printed by the script.
