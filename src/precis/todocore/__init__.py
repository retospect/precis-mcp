"""The factory's reads and writes on core content, through mcp_dispatch_pg.Content.

Each helper takes a bound ``Content`` first and replaces one or more
``precis.todorows`` functions, which read the old content tables. A caller
moves to a helper only after ``scripts/todorows-diff`` shows the helper
answers as the old function did on the copied data (``precis.todocore.check``).
A ``todorows`` function is deleted with its last caller.

Helpers batch: one ``get`` for any number of ids. Most return ``Record``
values and plain Python values; a shared tuple adapter keeps the two plan
loaders and their comparison on the same row shape. Ids of things are the
old ``ref_id``s, which the copy kept.

Callers gate on the kind of the queried records, including gripe sources
whose targets are todos. Reads under old-table row locks stay with their
old-table writes until those locks and writes move together.

Plan templates choose the todo layout once per mint and borrow one worker
Content in one transaction. Core roots carry only ``plan-root``; children
inherit membership through parents. Metadata splits by ``read.STATE_KEYS``
and comments become pieces. Templates with old content readers refuse;
quest-linked mints also refuse because the quest logbook still writes old
chunks. A plain comment append needs no ordinal lock, but a check-and-append
marker keeps a core record lock to serialize concurrent dispatch ticks.
Old comment numbers (``hidden_comments``) are history and are not read: a
comment is hidden by its own record. Mint metadata stamps refuse null values;
the tick explicitly removes transient markers because Content removes null
keys rather than preserving the old merge's present JSON null.

``score`` follows the SQL arithmetic, including zero severity and future
age, rather than the older Python helper's clamps. ``writecheck`` compares
writers only on an explicitly enabled disposable database and rolls back
every old and core case separately; the read comparison remains read-only.

The plan tick reads todo paths through ``plan.subtree`` and attaches direct
child runs through jobapi. This keeps queue storage out of content traversal;
the tick retains its ten-edge limit and merges nested roots. The read-only
``check`` harness alone imports the worker loader to compare both gates.

Tick writes borrow Content on one connection per unit; done receipts use
``mcp_dispatch_pg.event.event_put`` on the STATUS connection. Atomic tick
scopes pin that connection for nested template and writer checkouts. Ask mints keep
their parent and edges, omitting plan tags. A coordinator ask beside a root
task consequently loses that root's membership; host-gap asks already lived
outside plans. The tick refuses legacy STATUS-identity recovery, expired
gripe-lease scans, rescue-lane failover, source-chain closes and replacement
brief posts until those contracts have matching core readers and writers.
Quest log annotations also refuse served plans instead of writing old chunks.
Release-scope and release-hold policy readers remain with the release layer.
The job mint stays with the job layer. Core audit events, comment attribution,
tag creators and clocks follow Content's own write contract.
"""
