# Copying links, names and tags

`precis.port.runner.Runner.run` installs dispatch core if absent, reserves
the legacy id range, then applies `precis.modules.host_modules`: job followed
by content, with core checked first by the package runner. All migrations
finish before step 01. The bootstrap needs a separate runner call on a fresh
target because content migrations allocate namespace records. Preinstalled
namespace ids must not overlap legacy thing or piece ids; a collision refuses
with a restore instruction rather than changing either identity.

Step 01 stages the old registry definitions and inserts only absent keys in
`core.type`, `core.link_type`, `core.actor`, `core.provider` and `core.embedder`.
Existing rows remain unchanged; `port.registry_kept` records each differing
registry, slug (embedder name) and sorted column list, including namespace
differences. `precis port status` names pending core/module migrations and
prints the count of kept rows with differences. Later content checks still
refuse source data incompatible with the retained definitions.

Piece slugs get `_piece` only when colliding with the copy's computed thing
types. Module presence alone never causes a suffix. `port.piece_type.code`
comes from the retained `core.type` row, so job summary/result use `js`/`jr`.
Old job records and their pieces remain excluded. Step 06 reuses existing
namespace aliases and their cardinality policy. Migration-created namespace
records, work and events remain intact; copy counts and no-new-work/event
checks exclude this initial baseline.

The table accounts for every column of the old tables used by
`src/precis/port/sql/04_links.sql`, `05_names.sql` and `06_tags.sql`.
“Earlier” means the thing/piece copy; “later” means the owning attachment,
event, derived-row, state or module copy. Source rows remain unchanged.

| Source | Columns | Destination or disposition |
|---|---|---|
| `links` | `link_id` | Winning `core.link.id`; every id maps through `port.link`, including duplicates and NULL exclusions. |
| `links` | `src_ref_id`, `src_chunk_id`, `dst_ref_id`, `dst_chunk_id` | `core.link.src/dst`, preferring piece ends through `port.piece`; versions follow their successor. Missing ends omit the edge. |
| `links` | `relation`, `set_by`, `meta`, `created_at` | Canonical `type` via `port.link_type_map`, trimmed `created_by` (blank → `unknown`), complete `note`, `created_at`. |
| `links` | `trust_origin`, `trust_confidence`, `trust_write_version` | Later provenance module; not content notes. |
| `ref_identifiers` | `id_kind`, `id_value`, `ref_id` | `core.alias.scheme/value/record`; uncopied targets omitted. |
| `ref_identifiers` | `source`, `created_at` | No alias audit columns; retained only in the untouched source. |
| `ref_aliases` | `scheme`, `value`, `ref_id` | `core.alias.scheme/value/record`; uncopied targets omitted. |
| `refs` | `ref_id`, `kind`, `handle`, `code` | Record lookup; handle/code aliases. Kind selects legacy piece prefixes and workflow priority. Things retain native numeric ids/type codes. |
| `refs` | `prio` | Todo/gripe/quest → numeric `PRIO` tagging; other kinds remain for their module (jobs excluded). |
| `refs` | `meta`, `set_by`, `created_at` | Priority attribution/time; `meta.converted_from_kind` supplies former addresses. Earlier content copy already preserves other durable metadata/authorship. |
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
| `chunk_supersede` | `old_chunk_id`, `new_chunk_id`, `src_ref_id`, `dst_ref_id`, `created_at` | Earlier successor map/record retirement; source owner supplies deleted pieces' legacy prefixes here. No duplicate core link. |
| `tags` | `tag_id` | New sequence-allocated record via `port.tag`; old `tg<id>` retained in alias scheme `handle`. |
| `tags` | `namespace`, `value`, `created_at` | Canonical `tag` alias, tag title/namespace parent and creation time; shared names use earliest creation time. No saved author: `unknown`. |
| `ref_tags` | `ref_id`, `tag_id`, `set_by`, `created_at`, `expires_at`, `principal` | `core.tagging.record/tag/set_by/created_at/expires_at`; nonblank principal takes precedence as registered actor, then trimmed setter, then `unknown`. The old setter remains in source when principal wins. |
| `chunk_tags` | `chunk_id`, `tag_id`, `set_by`, `created_at` | Same tagging through piece/tag maps; no old expiry column, so NULL. |
| `tag_embeddings` | `namespace`, `value`, `embedded_at` | Ensure a named tag exists even without a `tags` row; timestamp supplies creation only when earliest. |
| `tag_embeddings` | `vector`, `version`, `embedder` | Later derived-row copy, using `port.tag_name` to resolve names, including embedding-only identities. |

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

Names keep their source schemes. Added schemes are `handle` and `code`;
`tag` stores canonical tag/namespace names. Pieces retain `pc<old_id>`
and the applicable owner code from `port.legacy_piece_code`; converted
owners also retain the prior kind's code. Deleted pieces use their saved
owner/redirect evidence. CAD's `ca` names address `cad_nodes.node_id`, not
pieces, and remain module-owned. Two targets for one `(scheme, value)` refuse the
transaction; repeated names of one target collapse. Names of uncopied
records are counted by scheme, including computed names.

For tags, `OPEN` and `FLAG` values become the canonical name directly;
other namespaces prepend `namespace:`. A bare name has no parent. The
prefix before one colon is its namespace. Newly copied `STATUS`, `PRIO` and
`alert-state` are single-valued; all other namespaces are open, so a record
keeps every value it carries on an axis such as `MATERIAL`. Malformed
names (empty parts or additional colons) refuse with source names, because
`core.tag_id` cannot produce them. New namespace data is exactly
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
symmetrical ordering, allowed endpoint types, non-version endpoints,
cardinality, cycles, valid names, tag/namespace placement, matching alias
identities and copied namespace policy. Additional checks verify coverage,
counts, values, foreign-key targets, hashes, the sequence floor and absence
of copy-generated events/work. Retired non-version endpoints are possible after a normal
writer-created link is followed by retirement; no live-only historical
restriction is invented. Failed checks include at most ten witness rows.
