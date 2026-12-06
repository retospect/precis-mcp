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

Links normalize inverse and symmetrical directions before deduplication;
the smallest old link id supplies the complete note and attribution. A
single-slot conflict or cycle refuses the step instead of discarding an
edge. ``port.link`` retains the identity route for later provenance work.
Names preserve identifier schemes, with ``handle`` for old stored and
computed addresses and ``code`` for symbolic codes. A contested name
refuses atomically and reports source witnesses. Piece versions resolve
to their one-hop successors because link, alias and tagging writers refuse
historical targets. Retired non-version records remain addressable.

Tag values and namespaces are ordinary things with canonical ``tag``
aliases. Source OPEN/FLAG sentinels disappear; open prefixes become open
namespaces, as do uppercase axes; only ``STATUS``, ``PRIO`` and
``alert-state`` are single-valued, so no other tagging is dropped. Latest
taggings win deterministic conflicts after body folding; numeric workflow
priority wins over old PRIO taggings. This reproduces replacement by the
tag writer while counting displaced rows and preserving winning expiries.
Tag principals become registered actors, falling back to set_by/unknown.
Overflow tags retain their ordinal names and copied content; old tag
merges already repointed taggings and removed losing identities.
The source-column disposition is in ``docs/reference/port-copy.md``.

Sequence allocation is intentionally monotonic, including excluded ids and
the old sequences' high water marks. PostgreSQL sequence increments survive
rollback; a failed step can leave harmless gaps, but no copied rows or
completed ledger entry. Blobs and module columns remain in the source for
the later attachment and module steps; their absence here is provisional.
"""
