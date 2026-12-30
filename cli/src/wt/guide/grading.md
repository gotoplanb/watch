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
- Each part of the case's first answer (ADR-085: `responsibility`, `impact`, `fault_domain`) is
  `correct`, `missed` or `undetermined`, once the case is closed or in review. That's answer
  quality, reported beside time to answer so a fast wrong answer shows up.

    wt --as t2a grade CASE-0000-0042                     # the record: exits, timing, triage, grades
    wt --as t2a grade CASE-0000-0042 escalation 381 warranted "the fix needed a DB failover T1 can't run"
    wt --as t2a grade CASE-0000-0042 answer impact missed "said low; a third of users were affected"

Grades are append-only; a later grade of the same thing replaces the earlier one in reports. T2 or
T3 records them. Reports show per-tier rates only; you see your own grades on your settings page.
Grades never change paging or permissions.

**One exception: triage grades steer the assistant's autonomy** (ADR-076). For each matrix entry
(verdict, cell, mode), `wt autonomy` shows the assistant's graded record over 30 days.
- A costly miss (the assistant acted and its decision is graded `missed`) narrows that entry at
  once: the assistant stops acting there until a T3 clears it (`wt autonomy clear <id> --reason …`).
- A strong record (20+ graded, 95%+ correct, no costly miss, an eval baseline on the same model and
  prompt) only *proposes* a widening; a person enacts it as a PR to `triage-matrix.yaml`.

    wt --as t2a autonomy
