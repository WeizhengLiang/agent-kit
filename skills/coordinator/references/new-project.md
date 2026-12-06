# Set up a new project

For “set up a new project for OWNER/NAME,” take `repo` from the request and `kit` from the current hub's `hub.toml`. Set `hub` to the folder the owner named, or `/Volumes/DevSSD/dev/${repo##*/}` by default. Run these commands yourself, in order.

```sh
python3 "$kit/workers/new_hub.py" --hub "$hub" --repo "$repo" &&
  python3 "$kit/workers/new_hub.py" --check --hub "$hub"
```

For an existing hub, add `--adopt` to installation. Preserve its recorded ownership. New product hubs default to non-owner, even when the request comes from the kit-owner hub. Use `--kit-owner` only for the designated owner hub. Use `--required-check NAME` when the product requires a different job from the default (`ci` for products, `check` for agent-kit).

When refreshing an older hub, update obsolete startup instructions in its generated guide and resume note while preserving the owner's text and current handoff.

Report only failures and the owner's launch step. Summarize failures in plain words. Once the hub exists, say “Start `claude` in `<new hub folder>`,” using the actual folder.
