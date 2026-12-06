---
name: tidy-memory
description: Audit this hub's Claude Code memory and resume note, propose cleanup, and apply approved edits.
disable-model-invocation: true
---

Use the current hub's `hub.toml` for `kit`. Set `hub` to the hub folder and `memory` to this session's Claude Code memory directory (`~/.claude/projects/<key>/memory/`). Use the path supplied by the session for this hub.

1. Run the read-only audit locally. It checks the `MEMORY.md` index against topic files, validates YAML front matter, and reports broken wiki links, index lines over 150 characters and resume notes over 100 lines.

   ```sh
   uv run --project "$kit" python "$kit/checks/memory_check.py" --memory-dir "$memory" --resume "$hub/notes/coordinator-resume.md"
   ```

2. Read the notes and the resume even when the checker passes. Propose specific edits with evidence. For duplicates, identify the surviving file and links to update. For stale facts, verify the named file, flag or issue against the current checkout, CLI help or issue tracker. For facts already recorded in the repo, cite the canonical path. Keep unresolved facts for the owner's decision.
3. List each memory rule that should become code, with the check or test that could enforce it. Keep the rule until that enforcement exists. Propose any index, link, metadata or resume repairs alongside the content edits.
4. Show the proposal and wait for the owner's agreement before editing or deleting anything. Apply only the agreed edits locally, repair affected index entries and links, rerun the audit, and report edits and remaining findings.
