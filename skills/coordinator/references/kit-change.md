# Change the shared kit

Read `kit_owner` and the kit path from the hub's `hub.toml`. Identify the kit repo with `git -C "$kit" remote get-url origin`.

A product hub with `kit_owner = false` files an issue in agent-kit with the product need, evidence and kit-relative Allowed paths. Apply `from:<hub name>`, using the hub folder's basename (for example, `from:pokerlab`). If the label is missing, run `python3 "$kit/workers/new_hub.py" --hub "$hub" --check --create-labels`. The owner adds `autopilot` to approve an issue for the production queue.

Only the kit-owner hub edits the shared kit, starts kit workers, runs kit autopilot and merges kit PRs. Use the corresponding reference at each step. After merge, fast-forward the shared checkout to the merged main. Hub skill links then use the new procedures.
