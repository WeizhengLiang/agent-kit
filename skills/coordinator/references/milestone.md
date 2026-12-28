# Replace the resume note

1. Check current issue and PR states, running jobs, and outstanding owner decisions. The next session needs current facts.
2. Run the map again with `python3 "$kit/workers/kit_map.py" --hub "$hub"`.
   Fix a missing reason or a missing phase in the hub's own repos, as the [start reference](start.md) describes, or tell the owner.
   Neither blocks work. Close the milestone of a phase that the owner accepted.
3. Write a complete replacement in a temporary file beside `$hub/notes/coordinator-resume.md`.
   Give the current state, next actions, blockers, and links to evidence. Keep personal data local.
4. Count lines with `awk 'END {print NR}' "$draft"`. Keep at most 100 lines so a new session can read it quickly.
5. Replace the note with `mv "$draft" "$hub/notes/coordinator-resume.md"` after checking the draft.
   Never append or make dated copies. Git and GitHub hold history. One current note gives every session the same starting point.
