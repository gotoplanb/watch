# Escalation correctness

ADR-050. Watch's operating model grades escalating *correctly*: not fast, not rarely. After an
incident resolves, review how it was escalated.

**Timing is measured for you**, per tier exit, against that tier's limit in the mode it ran in:
`on_time`, `late` (a person escalated after 80% of the limit) or `unattended` (the clock or
unanswered nudges escalated it).

**Judgment is a conversation.** Grading is usually done with an AI assistant following the
`grade_escalations` MCP prompt: it reads the record, proposes a grade with a one-line reason, and
records what you agree on.
- A person's escalation is `warranted`, `premature` (the fix was within their tier's role) or `undetermined`.
- A triage decision, the AI assistant's included, is `correct`, `missed` or `undetermined`.

    wt --as t2a grade CASE-0000-0042                     # the record: exits, timing, triage, grades
    wt --as t2a grade CASE-0000-0042 escalation 381 warranted "the fix needed a DB failover T1 can't run"

Grades are append-only; a later grade of the same thing replaces the earlier one in reports. T2 or
T3 records them. Reports show per-tier rates only; you see your own grades on your settings page.
Grades never change paging, routing or permissions.
