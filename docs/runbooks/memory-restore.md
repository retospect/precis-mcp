# Restoring repo-dev memory nodes

**When.** A memory node was deleted or overwritten by mistake, or the graph is
unreachable and you need the text. Three sources, cheapest first: undelete in
place, the node cache (if someone refreshed it), the nightly dump.

## 0. Outage (MCP down): outage-memory.md

Reto 2026-10-22, 2026-11-14. While the MCP is down the task stops: retry the
connection with growing waits and resume when it answers. Read the node copies
under `~/.cache/precis/memory-nodes*` as stale scratch; they are overwritten.
To keep a fact, append a heading that starts with the UTC date and time,
`## 2026-11-14T19:35Z <session name>`, plus the fact to
`<harness memory dir>/outage-memory.md` (nothing else in that file). When the
graph is back the SessionStart hook prints `outage-memory.md has N entries`;
the session that wrote an entry integrates it (remember skill) and removes that
entry, leaving other sessions' entries alone. An entry older than 24 hours, or
one with no date and time, may be integrated by any interactive session. A
per-node restore tool was considered and not built (Reto 2026-10-22).

## 1. Undelete a soft-deleted node (prod, in place)

`destroy {"path": "memory/delete", "id": "<id>"}` only sets `refs.retired_at = now()`
(`Store.retire_ref`, `src/precis/store/_refs_ops.py`). Nothing else is touched:
body chunks, tags and `links` rows stay, so clearing the flag brings the whole
node back with its handle, links and tags (`Store.restore_ref` documents the
same). A restore like this is not destructive, so it needs no extra ask.

Find it (read-only):

    scripts/prod-psql --ro "SELECT ref_id, title, retired_at FROM refs
      WHERE kind='memory' AND retired_at IS NOT NULL
      ORDER BY retired_at DESC LIMIT 20"

`ref_id` is the number in the handle (`me<ref_id>`). Restore, inside a
transaction with a verify:

    scripts/prod-psql "BEGIN;
      UPDATE refs SET retired_at = NULL, updated_at = now()
        WHERE ref_id = <id> AND kind = 'memory' AND retired_at IS NOT NULL;
      SELECT ref_id, title, retired_at FROM refs WHERE ref_id = <id>;
      COMMIT;"

Then `get {"path": "memory/get", "id": "me<id>", "view": "fisheye", "depth": 1}` and check the links
are present. Caveat: a node that was *superseded* (merged into a survivor) had
its links migrated to the survivor at that time; undeleting the original
restores only what is still on it, and the survivor keeps the migrated links.
`updated_at` moves, so the node reads as freshly edited (live-thread lists
sort by it).

The precis web app has the same operation: `POST /refs/<kind>/<id>/undelete`
(the Undelete button on the tombstone page, `src/precis_web/routes/refs.py`).

## 2. Restore from a node-cache export

`scripts/prod-precis memory index --export-dir ~/.cache/precis/memory-nodes`
writes every topic node to `<handle>.md` (`# title`, blank line, body) plus
`_sections.tsv`. Nothing runs it on a schedule: the SessionStart hook stopped
exporting on 2026-11-28 (it cost ~37 s a start), so the cache is as old as
the last manual run, and dated `memory-nodes.<UTC stamp>` dirs are no longer
made. `memory-nodes.old.<pid>` / `.tmp.<pid>` dirs are CLI debris, safe to
delete.

**There is no import path from this format.** `precis memory import` reads a
harness directory (`MEMORY.md` plus topic files) and refuses a graph-pointer
`MEMORY.md`; `precis memory mirror import` needs YAML frontmatter (`name`,
`description`, `metadata.type`) per file and a source `MEMORY.md`
(`src/precis/cli/memory_mirror.py::_parse`). The cache files have neither. So:

- If the node still exists (live or retired), prefer section 1; to put back
  old text use `create {"path": "memory/edit", "id": "me<id>"}` with the cached body.
- If the row is gone, recreate with `create {"path": "memory/put"}` from the cached
  title and body. It gets a new handle; inbound links and the old handle are
  not recovered (rebuild them with `memory/link` calls; `_sections.tsv` has the old
  section and parent columns).
- Do not run `precis memory import` / `--sync` against the pre-cutover
  `MEMORY.md.pre-cutover` snapshot: it would revive retired threads.

`precis memory mirror export <new dir> --namespace <ns> --no-stamp` writes a
full YAML/Markdown snapshot of native nodes without touching the graph; that
format *is* importable by `mirror import`. Taking one before a risky bulk edit
is the supported way to get a restorable file backup (no schedule runs it).

## 3. Selective restore from the nightly dump (last option)

Restore the dump into a throwaway container per
[`backup-restore-drill`](./backup-restore-drill.md) (about 2 hours; the dump is
taken 03:30 UTC, so it is up to a day old), then copy only the rows you need
into prod: the `refs` row, its `chunks` (append-only: INSERT, never UPDATE),
`ref_tags`, and `links` for those ids. Keep the original `ref_id` only if it is
free in prod. Never restore the whole dump over prod for a node.

## 4. Gardener undo refuses a missing link chunk

`src/precis/graph/garden/apply.py::_restore_memory_link` reports the link ID,
source and destination ref IDs, and the missing chunk IDs. The undo needs
those exact chunk IDs because the saved link points to specific passages.

1. Give the database recovery owner the failed command, garden reversal
   record ID, link and ref IDs, and every missing chunk ID. Use the saved
   link to map each ID to its source or destination ref.
2. In the isolated backup from section 3, look up each ID with
   `SELECT * FROM chunks WHERE chunk_id IN (<missing IDs>)`. Verify the
   owning ref, chunk ordinal and body against the saved garden state and
   passage evidence. Have the owner check live IDs and ref/ordinal slots
   for conflicts and verify that inserting the original rows is consistent
   with the current bodies.
3. If verified and conflict-free, the owner can insert only the exact
   missing rows with their original IDs in a transaction, verify the IDs
   and owners, then retry the original undo. If any row is unavailable,
   ambiguous or conflicts with live content, leave the undo blocked and
   have the owner reconcile the link against the current passage. A text
   edit creates a new chunk ID and cannot repair the saved pin.
