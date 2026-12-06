"""Offline, resumable copies from the last 9.0 schema into dispatch core.

Each numbered SQL resource owns its inserts, validation and count report.
The runner commits a step and its checksum together; it never invokes a
content writer, generates audit events or schedules derived work. Source tables stay
untouched so a stopped installation can inspect or restart the copy.

Step 01 stages one ordered ``port.left_out`` decision for jobs, agentlogs,
retired things and non-object metadata. Every dependent copy inherits that
reason; ``thing_source`` contains only copied things. No retired record is
carried. Retired things and pieces retain only applicable handle aliases to
live content, because the archive keeps historical links, taggings and state.
Tag cuts live in ``port.tag_cut``; retry/job marks and tags with no copied
carrier are left for regeneration. Read-only preflight reuses the step's
decision query. ``port.report`` commits counts with each step, so status
can repeat omission reports without rescanning millions of source rows.

Host modules own their registry definitions. Core is bootstrapped before
reserving the legacy id range, then job and content migrations run before
copying. The extra bootstrap prevents module-created namespaces from taking
legacy record ids. Existing namespace id collisions refuse rather than move
either identity. Registries insert absent keys and record differing columns
in ``port.registry_kept``. Namespace records and their migration-created work
and events remain intact; copy checks compare against that initial baseline.
After module migrations, the copy's connection applies the explicit service
grants from ``precis.modules`` so separate service logins can use core and job.

``port.piece`` distinguishes records, bodies folded into things, cards
awaiting summaries, aliases to surviving content, and exclusions.
This avoids inventing lost text or treating a card as a second content row.
Only current state is copied: edit snapshots and logs remain in the untouched
source tables. Superseded pieces have no record; their old ids map directly
to the terminal piece's new id, or are skipped if no terminal is copied.
Old body pieces alias their thing, whose current body is already folded in.
Current creation attribution and edit clocks still use the source audit rows.
Unknown authors stay explicitly unknown. New writes retain type history policy.

Links normalize inverse and symmetrical directions before deduplication;
the smallest old link id supplies the complete note and attribution. A
single-slot conflict or cycle refuses the step instead of discarding an
edge. ``port.link`` retains the identity route for later provenance work.
Names preserve identifier schemes, with ``handle`` for old stored and
computed addresses and ``code`` for symbolic codes. A contested name
refuses atomically and reports source witnesses. Piece aliases resolve before
names are deduplicated. Copied links and taggings report merged counts.
Retired records without successors have no address in core.
Thing handle redirects belong only to retired things and stop at the first live
thing. Live things retain ``data.superseded_by``: a scientific successor
(for example, a pathway) does not imply retirement.

Tag values and namespaces are ordinary things with canonical ``tag``
aliases. Source OPEN/FLAG sentinels disappear; open prefixes become open
namespaces, as do uppercase axes; only ``STATUS``, ``PRIO`` and
``alert-state`` are single-valued. Uncut taggings on other axes coexist. Latest
taggings win deterministic conflicts after body folding; numeric workflow
priority wins over old PRIO taggings. Tags whose last carrier is displaced
are finally classified unused and removed before vectors are routed.
This reproduces replacement by the
tag writer while counting displaced rows and preserving winning expiries.
Tag principals become registered actors, falling back to set_by/unknown.
Overflow tags retain their ordinal names and copied content; old tag
merges already repointed taggings and removed losing identities.
The source-column disposition is in ``docs/reference/port-copy.md``.

Sequence allocation is intentionally monotonic, including excluded ids and
the old sequences' high water marks. PostgreSQL sequence increments survive
rollback; a failed step can leave harmless gaps, but no copied rows or
completed ledger entry. Installed numbers may have gaps; ordering and resume
use installed file identities rather than list positions.
Failed SQL steps expose server diagnostics, with row-bearing DETAIL limited
to 300 characters, so operators can repair the cause without server-log access.

Blobs are content-addressed, with image dimensions on their owner and external
PDF paths retained without filesystem access.
Aliased pieces' historical attachments do not replace survivor attachments.
Attachments change the owner's content hash before derived rows are copied.

A matching legacy text stamp certifies a derived row only when the mapped
record still holds that text. Otherwise a 32-byte zero ``of_hash`` explicitly
marks unknown provenance as stale; cards and unstamped title/claim vectors
cannot certify their original input. Retired records and aliased source pieces
receive no derived rows; omissions keep their staged source reasons.
Vector routing stages only narrow metadata, builds partitions per type, and
reports index calls for the operator after loading. Types whose
slugs the partition writer refuses keep the shared partition.

State uses module-prefixed keys. Folded attention counters add and clocks take
maxima; the old focused reader split and quantity spellings remain available
as state. Numeric arrays accept unitless numbers, while terms retain full
quantity strings. No step schedules work. Source-column dispositions and
the exact keys and stale marker live in ``COLUMNS.md`` beside this module.
"""
