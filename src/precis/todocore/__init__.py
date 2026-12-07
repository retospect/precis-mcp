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
"""
