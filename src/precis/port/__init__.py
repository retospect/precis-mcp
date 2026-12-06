"""Offline, resumable copies from the last 9.0 schema into dispatch core.

Each numbered SQL resource owns its inserts, validation and count report.
The runner commits a step and its checksum together; it never invokes a
content writer, emits events or schedules derived work. Source tables stay
untouched so a stopped installation can inspect or restart the copy.

``port.piece`` distinguishes records, bodies folded into things, cards
awaiting summaries, redirects without surviving content, and exclusions.
This avoids inventing lost text or treating a card as a second content row.
``port.version`` identifies historical snapshots independently of old ids.
Unknown authors stay explicitly unknown. Historical snapshots retain only
fields the source actually saved, rather than borrowing a later editor.

Sequence allocation is intentionally monotonic, including excluded ids and
the old sequences' high water marks. PostgreSQL sequence increments survive
rollback; a failed step can leave harmless gaps, but no copied rows or
completed ledger entry. Blobs and module columns remain in the source for
the later attachment and module steps; their absence here is provisional.
"""
