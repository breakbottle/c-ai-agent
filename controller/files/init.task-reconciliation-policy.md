# Task Reconciliation Policy

`current-tasks.md` is reconciled against live standard memory before controller cleanup finishes.

Reconciliation steps:

1. Read checkbox tasks from `identity/current-tasks.md`.
2. Read live `standard` records from `memory/memory.jsonl`.
3. Remove tasks whose text matches resolved memory `request` values.
4. Collect unresolved `follow_up.question` values from memory.
5. Append unresolved follow-up questions that are not already present as tasks.
6. Preserve non-task lines in `current-tasks.md`.
7. Write the file only when the task list changed.

This keeps `current-tasks.md` aligned with unresolved work while removing tasks that have already been completed.

