# Briefing an agent — scope a no-write constraint to writes

How a caller words a constraint in a brief — the prompt a session or
subagent starts from (a dispatch prompt, a todo body, a remit line).

gr677004: an unqualified "do not write / do not file" brief also silences
the report — the agent obeys literally, and a needed-but-missing
affordance then surfaces only in `scripts/mine-sessions` detour counts,
after the fact.

## Say "writes" or "files", never an unqualified "do not"

"Do not touch anything" forbids the observation channel as well as the
writes. The constraint's scope is writes and filings; the report line
stays open — name that scope in the brief itself.

## Leave the report line open

A write-constrained agent that needed an affordance it lacked (an MCP
verb, a writable path, a command it may not run) closes its report with
one line per gap:

    MISSING AFFORDANCE: <what you needed>; used <detour>

Position matters: a first-line `validated:`/`no-op:`/`moot:` verdict
stays the first line, and a builder's `tests:` marker stays the last —
the report lines sit between them, never above the verdict and never
after `tests:`; where the contract also mints a `skills:` line they sit
next to it (a conflict-only or foreign-repo brief requests none, so
telling its session "next to `skills:`" names a line it was never
asked to write). The caller files
them — the affordance-shaped `FRICTION` report (`precis-gripe-help`).
Briefs the factory mints carry the sentence already:
`run_slice._MISSING_AFFORDANCE_HINT` (the no-MCP, reader and triage
scope paragraphs; the reviewer and analyst closes; the repo-review
rules), and builder variants add the ordering clause —
`run_slice._MISSING_AFFORDANCE_ORDER_SKILLS` where the contract mints a
`skills:` line, else `run_slice._MISSING_AFFORDANCE_ORDER`.

A brief writer puts the report lines last in its final message, after
the brief, refusal or split. The node's handoff comment keeps the full
message. `todo_chain.parse_brief` drops the report lines before reading
the outcome, so they stay out of the builder's brief, refusal text and
split part fields.
