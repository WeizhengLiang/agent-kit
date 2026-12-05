# agent-kit

How work gets done in the owner's product repos. Product repos install the kit.

Each top-level folder is one unit of one kind:

| Unit | Kind | Holds |
|---|---|---|
| `stack.toml` | data | One row per agent job: tool, version pin, source, why, conflicts. |
| `skills/` | language | Vendored, pinned skills. The only place for prose. |
| `checks/` | code | Deterministic lint and test scripts, each with its tests. |
| `hooks/` | code | Guard hooks for agent sessions. |
| `workflows/` | automation | GitHub Actions templates for product repos. |

Work unit: 1 issue = 1 branch = 1 PR = 1 agent context. The owner merges.
