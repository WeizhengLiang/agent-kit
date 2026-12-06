---
name: coord-issue
description: Use when a product or the shared kit needs a change and the coordinator must file a scoped issue.
---

1. Choose the repo that owns the files. Its reviewed PR provides the record for the change.
2. Draft a local Markdown body from `$kit/templates/github/ISSUE_TEMPLATE/task.yml`. Use each label as a level-three heading.
   Give a measurable done check and the proof to show. Use English and the owner's writing style.
3. In Allowed paths, list repo-relative globs. Separate globs with spaces or commas. Quote paths containing spaces or commas with backticks.
   In Blocked by, write issue numbers such as `#12 #15`, or `none`. The launcher uses these fields to schedule work.
4. For real-data work, name the local acceptance command and expected measurements.
   Give workers measured numbers and synthetic inputs. Keep recordings, screenshots, and personal names in local gitignored folders.
   Published issue bodies and worker logs persist.
5. Run the checker below. Correct errors. Resolve overlap warnings by narrowing the paths or sequencing the issues.
   File the validated body and record the returned issue number.

```sh
python3 "$kit/workers/issue_check.py" --repo "$repo" "$draft"
gh issue create --repo "$repo" --title "$title" --body-file "$draft"
```
