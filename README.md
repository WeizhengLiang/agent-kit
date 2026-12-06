# agent-kit

Shared tooling for the owner's product repositories. Keep the kit outside product checkouts. Install plugins in the agent tool's own directory and copy only the templates a product needs.

Give each top-level folder one purpose. Put judgment calls that need a playbook in `skills/`. Keep checks deterministic and shared Actions templates in `workflows/`. The coordinator merges worker PRs with `workers/merge_pr.py` after the required check passes on the exact head.

See the [coordinator guide](skills/coord-start/guide.md) to install a hub and use its skills.
