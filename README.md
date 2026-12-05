# agent-kit

How work gets done in the owner's product repos. Product repos install the kit.

Each top-level folder is one unit of one kind:

| Unit | Kind | Holds |
|---|---|---|
| `stack.toml` | data | One row per agent job: tool, version pin, source, why, conflicts. |
| [`rules.toml`](rules.toml) | data | Each rule, the incident behind it, and its enforcer or judgment review date. |
| `skills/` | language | Vendored, pinned skills. The only place for prose. |
| `checks/` | code | Deterministic lint and test scripts, each with its tests. |
| `hooks/` | code | Guard hooks for agent sessions. |
| `workflows/` | automation | GitHub Actions templates for product repos. |
| `workers/` | code | Runs one Codex worker per product issue, in parallel, from issue to PR. |
| `templates/` | data | Files a product repo copies on purpose, such as the issue form. |

Work unit: 1 issue = 1 branch = 1 PR = 1 agent context. The owner merges.

The kit never lives inside a product repo. Tools such as pstack install into the agent tool's own folders;
worker worktrees and logs live beside the product repo (`<repo>-wt/`).

Run `uv run python checks/rules_check.py rules.toml` to check the rule table locally.
