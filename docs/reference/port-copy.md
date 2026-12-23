# Copying links, names and tags

`precis.port.runner.Runner.run` installs dispatch core if absent, reserves
the legacy id range, then applies `precis.modules.host_modules`: job followed
by content, with core checked first by the package runner. All migrations
finish before step 01. The bootstrap needs a separate runner call on a fresh
target because content migrations allocate namespace records. Preinstalled
namespace ids must not overlap legacy thing or piece ids; a collision refuses
with a restore instruction rather than changing either identity.

After the copy's module migrations and after every `precis migrate` on the
new layout, `precis.modules.grant_service_roles` grants `agent_rw` schema usage,
table reads and writes, and sequence usage, reads and updates on `core` and
`job`; `agent_ro` receives schema usage and table and sequence reads.
An installation whose service logs in as the owner needs nothing.

Step 01 stages the old registry definitions and inserts only absent keys in
`core.type`, `core.link_type`, `core.actor`, `core.provider` and `core.embedder`.
Existing rows remain unchanged; `port.registry_kept` records each differing
registry, slug (embedder name) and sorted column list, including namespace
differences. `precis port status` names pending core/module migrations and
prints the count of kept rows with differences. Later content checks still
refuse source data incompatible with the retained definitions.

Content migration 0006 registers the author name `user:<abbrev>` for each
existing account, including accounts with no earlier writes. It preserves
existing author definitions and has no effect on access rights. On a fresh
copy these rows can add timestamp differences to `port.registry_kept`.
On a previously copied database the module upgrade runs once, without
replaying any port steps. A new or renamed account introduced after that
upgrade still needs its author name registered before its first write.

Piece slugs get `_piece` only when colliding with the copy's computed thing
types. Module presence alone never causes a suffix. `port.piece_type.code`
comes from the retained `core.type` row, so job summary/result use `js`/`jr`.
Old job and agentlog records and their pieces remain excluded. Step 06 reuses existing
namespace aliases and their cardinality policy. Migration-created namespace
records, work and events remain intact; copy counts and no-new-work/event
checks exclude this initial baseline.

`precis port check` and `run` refuse while any other session is connected to
the database, and name the roles that are. A read-only monitor may stay
connected: name its role with `--ignore-role ROLE` (repeatable). Nothing is
ignored unless named.

The copy must connect as the role that owns the old tables, so the new schemas
get the same owner and later migrations can change them; another role is
refused by name. An operator who can only connect as a superuser adds
`options=-c role=OWNER` to the connection string. The copy appends its own
time limits to the options given and keeps the rest.

The copy steps are 01 registries, 02 things, 03 pieces, 04 links, 05 names,
06 tags, 07 blobs, 08 derived rows and 09 state. The old log step 07 is
removed; former steps 08, 09 and 10 become 07, 08 and 09 respectively.

Not copied:

- Things selected by step 01's `port.left_out(ref_id, kind, reason)`:
  `job`, `agentlog`, any `retired_at`, then non-NULL metadata that is not
  a JSON object (`metadata`). That order chooses one reason on overlaps.
  `port.thing_source` is the old refs minus this table. Their pieces,
  names, taggings, links at either end, blobs, derived rows, state and read
  counters stay in the old tables with the same reason. A live child's
  parent pointer to an excluded thing is omitted and counted.
- Edit history and old logs. `public.revisions`, `public.ref_events`,
  `public.chunk_events` and `public.chunk_corrections` remain unchanged as
  the archive. No `legacy.*` event or version record is created. Current
  authorship and edit clocks still use the audit evidence in these tables.
- Superseded piece content and previous body pieces of memory, todo, gripe
  and finding things. `public.chunks` and `public.chunk_supersede` retain
  that history. Each predecessor aliases the terminal piece's new id through
  `port.piece`; an uncopied terminal makes the predecessor `skipped`. Old
  body pieces alias their live thing. Retired pieces without a live
  alias target leave nothing behind. No record enters core retired.

Retired things retain only stored and computed handle aliases when their
successor chain reaches a copied live thing. The walk stops there even if
that thing names its own successor. Missing/excluded ends and cycles leave
no alias; retired things without successors answer not found. Live things keep
`superseded_by` in `data` unchanged: for pathways it describes the science
without retiring the thing. Step 02 reports live things naming a successor
per copied kind.

Metadata objects and SQL NULL remain unchanged. Non-object metadata causes
the whole thing to be left out; no envelope is created. The old tables
retain the original values for repair or re-filing.

Retired and aliased pieces retain handle aliases but none of their links,
taggings, attachments, derived results, state or counters moves to the
successor. Deduplication of copied rows happens after mapping: the link step keeps the smallest old link id's full
note and attribution, names use distinct `(scheme, value, record)` rows, and
taggings keep the existing deterministic winner. Their reports count merged
rows as duplicate links, names and taggings. Every exclusion has a named
reason. Step reports count cuts per reason and kind or old table, and
`precis port status` repeats the reports for completed steps. Read-only
`precis port check` prints planned thing totals per reason and kind using
step 01's decision query before anything is written.

Step 01 also defines `port.tag_cut(pattern, reason)`, one regex row per
pattern on the full stored `namespace:value`, including OPEN/FLAG.
Namespaces ending in `ATTEMPT` and OPEN values starting `attempt:` are
`attempt`; OPEN values starting `child-failed:` are `child-failed`. Namespaces ending in `CASCADE`, `BIBMARK` and `CHASETRIG` are `marker` (a worker's "looked at this" mark; the value tag or a sweep position in state says the same). OPEN `plan:`, `topic:`, `interest:` and `cluster:` prefixes are `one-off`. OPEN `quest:`, `release-main:`, `rescue-sig:`, `release-review-wait:` and `discovered-via:cite:` prefixes are `id`: a tag does not carry the id of a record, a job or a commit; a relation to a record is a link. These
are retry/job marks whose work is regenerated. A tag with no copied
carrier is `unused`; a vector alone does not keep a tag alive. Step 06
also removes tags whose last carrier loses a cardinality conflict. Tag
vectors follow the tag's cut reason. Add or remove a patterned cut with
one table row. Preinstalled module namespace records are retained.

The table accounts for every column of the old tables used by
`src/precis/port/sql/04_links.sql`, `05_names.sql` and `06_tags.sql`.
“Earlier” means the thing/piece copy; “later” means the owning attachment,
derived-row, state or module copy. Source rows remain unchanged.

| Source | Columns | Destination or disposition |
|---|---|---|
| `links` | `link_id` | Winning `core.link.id`; every id maps through `port.link`, including duplicates and NULL exclusions. |
| `links` | `src_ref_id`, `src_chunk_id`, `dst_ref_id`, `dst_chunk_id` | `core.link.src/dst`, preferring copied piece ends through `port.piece`; excluded or aliased piece ends omit the edge with their reason. Endpoint type limits accept the endpoint's type or its root thing's type. |
| `links` | `relation`, `set_by`, `meta`, `created_at` | Canonical `type` via `port.link_type_map`, trimmed `created_by` (blank → `unknown`), complete `note`, `created_at`. |
| `links` | `trust_origin`, `trust_confidence`, `trust_write_version` | Later provenance module; not content notes. |
| `ref_identifiers` | `id_kind`, `id_value`, `ref_id` | `core.alias.scheme/value/record`; uncopied targets omitted. |
| `ref_identifiers` | `source`, `created_at` | No alias audit columns; retained only in the untouched source. |
| `ref_aliases` | `scheme`, `value`, `ref_id` | `core.alias.scheme/value/record`; uncopied targets omitted. |
| `refs` | `ref_id`, `kind`, `handle`, `code` | Record lookup; handle/code aliases. Kind selects legacy piece prefixes and workflow priority. Things retain native numeric ids/type codes. |
| `refs` | `prio` | Todo/gripe/quest → numeric `PRIO` tagging; other kinds remain for their module (jobs excluded). |
| `refs` | `meta`, `set_by`, `created_at` | Priority attribution/time; `meta.converted_from_kind` supplies former addresses. Earlier content copy preserves durable object metadata/authorship; non-object metadata excludes the whole thing. |
| `refs` | `title`, `parent_id`, `owner_login`, `retired_at`, `updated_at` | Earlier record content, placement, ownership, retirement and audited edit clock. No extra edit on tagging. |
| `refs` | `authors`, `year`, `provider`, `human_verified_at`, `human_verified_by`, `human_verified_note`, `retraction_status`, `retracted_at`, `retraction_reason`, `retraction_url`, `retraction_checked_at`, `doi_status`, `doi_validated_at` | Later paper/provenance module columns. |
| `refs` | `pdf_sha256`, `pdf_pages`, `pdf_role` | Later attachment/paper copy. |
| `refs` | `auto_refresh_days`, `refreshed_at`, `last_viewed_at`, `last_recalled_at`, `alert_source`, `fingerprint`, `resolved_at` | Later attention/state/alert module copy. |
| `refs` | `trust_origin`, `trust_confidence`, `trust_write_version` | Later provenance module. |
| `chunks` | `chunk_id`, `ref_id`, `handle` | Piece-map lookup, owner-specific computed aliases and stored handle aliases. |
| `chunks` | `set_by`, `ord`, `chunk_kind`, `text`, `block_ids`, `token_count`, `section_path`, `page_first`, `page_last`, `meta`, `created_at`, `pos`, `parent_chunk_id`, `retired_at` | Earlier piece/body/summary mapping; overflow tag names keep their source `ord`. |
| `chunks` | `tsv`, `content_sha` | Generated search/content fingerprints; core regenerates `tsv` and `hash` from copied content. |
| `chunks` | `numerics`, `keywords`, `keywords_meta` | Later keyword/derived-row copy. |
| `chunks` | `last_seen`, `last_dreamt`, `accesses`, `last_watched` | Later attention copy. |
| `chunk_supersede` | `old_chunk_id`, `new_chunk_id`, `src_ref_id`, `dst_ref_id`, `created_at` | Earlier terminal alias map; source owner supplies deleted pieces' legacy prefixes here. No predecessor record or duplicate core link; time and destination owner stay in the source. |
| `tags` | `tag_id` | New sequence-allocated record via `port.tag`; old `tg<id>` retained in alias scheme `handle`. |
| `tags` | `namespace`, `value`, `created_at` | Canonical `tag` alias via `port.tag_full_name`, first-colon title/namespace split and creation time; empty tag parts become `unnamed`, unusable names are omitted subject to `tag_map`. Shared names use earliest creation time. No saved author: `unknown`. |
| `ref_tags` | `ref_id`, `tag_id`, `set_by`, `created_at`, `expires_at`, `principal` | `core.tagging.record/tag/set_by/created_at/expires_at`; nonblank principal takes precedence as registered actor, then trimmed setter, then `unknown`. The old setter remains in source when principal wins. |
| `chunk_tags` | `chunk_id`, `tag_id`, `set_by`, `created_at` | Same tagging through piece/tag maps; no old expiry column, so NULL. |
| `tag_embeddings` | `namespace`, `value`, `embedded_at` | Resolve a kept tag; a vector alone supplies no carrier, so an embedding-only name is unused. Timestamp supplies creation only when earliest. |
| `tag_embeddings` | `vector`, `version`, `embedder` | Later derived-row copy through the staged tag decision; cut vectors are counted under the tag's reason. |

`identifier_schemes` has only `scheme`: names carry their scheme directly;
an empty registration has no core alias counterpart. `tag_axes` has
`namespace/display_rank`: display order is not namespace cardinality and
has no core column. Neither table is queried by these steps.

Links use the stored direction from the registry and sort symmetrical
ends by id. Duplicates keep the smallest old link id's entire note,
creator and time; `port.link` maps the other ids onto it. Uncopied job or
piece ends omit the edge and are reported by old relation. These source
edges have no unresolved outside-name destination, so none invents
`dst_name` or a content pin. Bibliography, outside citation graphs,
printed authors and module-specific graph tables remain module data.

The `endpoint_types` check accepts a piece through its root thing's kind.
A paragraph, table or figure of a paper can therefore meet a paper-only
limit when linked to a finding. A piece whose own type and root kind are
both disallowed fails the check. The rule applies at either end of a link.

Names keep their source schemes. Added schemes are `handle` and `code`;
`tag` stores canonical tag/namespace names. Pieces retain `pc<old_id>`
and the applicable owner code from `port.legacy_piece_code`; converted
owners also retain the prior kind's code. Deleted predecessors use their
redirect's source owner. CAD's `ca` names address `cad_nodes.node_id`, not
pieces, and remain module-owned. Two targets for one `(scheme, value)` refuse the
transaction; repeated names of one target collapse. Names of uncopied
records are counted by scheme, including computed names.

For tags, `OPEN` and `FLAG` values become the canonical name directly;
other namespaces prepend `namespace:`. A bare name has no parent. The
prefix before the first colon is its namespace; the rest is the title,
including further colons. `alert-source:budget:quota` is one tag titled
`budget:quota` under `alert-source`, found by that full `tag` alias.
Newly copied `STATUS`, `PRIO` and `alert-state` are single-valued; all
other namespaces are open, so a record
keeps every value it carries on an axis such as `MATERIAL`.
An empty tag part becomes `unnamed`: `thread:` arrives as `thread:unnamed`
with its taggings. An empty name or a name with nothing before the first
colon (`:`) is left out. The `tag_map` check fails if either
old tagging table carried an unusable tag on copied content; an unused unusable name is safe
to omit. `tag_names` checks nonempty names, titles and namespace prefixes.
Reports include `tags left out for an unusable name` and
`tags given the tag part unnamed`; the latter currently counts every changed
canonical name, including omissions. New namespace data is exactly
`{"single": boolean}`, and each namespace has a `tag:<namespace>:` alias.

Tagging conflicts use priority-column rows first, then latest creation
time, then source name, old subject id, old tag id and new tag id. These
tie breakers are deterministic; winning expiry and attribution stay
together. Numeric priority is copied for todo, gripe and quest. Missing
targets, duplicate taggings and displaced single-namespace taggings each
have reports. Expired taggings remain expired, without running a sweep.
Long yield redirects keep `ask-user:see-chunk-N` or `halt:see-chunk-N` and
their already copied overflow content. Historical merges have already
repointed surviving taggings and deleted the losing tag row; the copy does
not recreate it.

Checks mirror `core._link_check`, `core.link_put`, `core.alias_put`,
`core.tag_namespace`, `core.tag_id` and `core.tag`: stored direction,
symmetrical ordering, allowed endpoint types, absence of version records,
cardinality, cycles, valid names, tag/namespace placement, matching alias
identities and copied namespace policy. The copy inserts and checks
its rows directly, including root-based endpoint limits and first-colon
tag names. See `pyproject.toml` for the required `mcp-dispatch-pg` range
and `uv.lock` for the selected release. Additional checks verify coverage,
counts, values, foreign-key targets, hashes, the sequence floor and absence
of copy-generated events/work. Every count remains exact, with source
coverage checks and a no-retired-records invariant. Failed checks include at most ten witness rows.
SQL failures report SQLSTATE, the primary message, available constraint,
table and column names, DETAIL limited to 300 characters, and the statement
position when supplied. The failed step's rows and ledger still roll back together.
