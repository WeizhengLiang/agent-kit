---
name: coord-kit-change
description: Use when a product needs a change to shared kit scripts, templates, rules, or skills.
---

1. Read `kit_owner` and the kit path from `$hub/hub.toml`. Check the kit origin with `git -C "$kit" remote get-url origin`.
   All hubs use this checkout, so one coordinator controls kit workers and merges.
2. In a product hub with `kit_owner = false`, use `/coord-issue` to file the request in agent-kit.
   Include the product need, evidence, and kit-relative Allowed paths. Give the issue number to the kit-owner coordinator.
   Leave kit edits, worker dispatch, autopilot, and merges to that coordinator.
3. In the kit-owner hub, use the same issue procedure. Dispatch through `/coord-workers`, review through `/coord-review`, and merge through `/coord-merge`.
   Pull the merged kit main into the shared checkout. Hub skill links then resolve to the updated procedures.
