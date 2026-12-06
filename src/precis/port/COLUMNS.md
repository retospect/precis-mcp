# Auxiliary copy columns

Source tables are read under share locks and never changed. The numbered
resources in `sql/` own the transformations below. “Module” means a later
module-table transfer; these steps leave the source value available for it.
“Dropped” describes omission from the new auxiliary tables, never source deletion.

| Source table | Every source column and disposition |
| --- | --- |
| `ref_events` | `event_id` → payload `old_id`; `ref_id` → event record; `ts` → `at`; `source` → actor; `event` → `legacy.ref.<event>`; `payload`, `duration_ms`, `cost_usd` → payload envelope, preserving JSON nulls. |
| `chunk_events` | `event_id` → payload `old_id` and version lookup; `chunk_id` → piece map and payload `old_chunk_id`; `ts` → `at`; `event_kind` → `legacy.chunk.<event_kind>`; `content_sha`, `source` → payload; `prev_text` → saved version from step 03, named by payload `previous_record`; when no version exists the text remains in payload `prev_text`. |
| `revisions` | `revision_id` → payload `old_id` and version lookup; `target_kind`, `target_id` → routing and payload; `at` → event time; `event` → `legacy.revision.<event>`; `actor` → actor; `xact`, `model`, `reason`, `prev_sha`, `new_sha`, `trust_acts`, `writer` → payload; `prev_state` of refs → step 02/03 versions, their number in `previous_record`, remaining non-content fields in `previous_fields`; link snapshots → payload `previous_link`. Ref snapshot `meta` is already record data except deferred transient keys, which are not historical current state. |
| `chunk_corrections` | `id` → payload `old_id`; `ref_id`, `chunk_id` → record routing and payload `old_ref_id`, `old_chunk_id`; `created_by` → actor; `created_at` → event time; `page`, `extracted_span`, `corrected_span`, `tier`, `reader`, `approved_by`, `source_file`, `note` → payload. |
| `links` | `link_id`, `src_ref_id`, `src_chunk_id` locate the source record of link revisions. The current link and all its columns belong to step 04: `link_id`, `src_ref_id`, `src_chunk_id`, `dst_ref_id`, `dst_chunk_id`, `relation`, `set_by`, `meta`, `created_at`, `trust_origin`, `trust_confidence`, `trust_write_version`. |
| `chunk_blobs` | `chunk_id` → owner through piece map; `bytes` → blob bytes and actual SHA-256; `sha256`, `size_bytes` → checked against actual bytes; `mime` → blob media; `width`, `height` → owner's data keys of the same name; `created_at` → blob time. |
| `pdfs` | `pdf_sha256` → decoded blob hash; `size_bytes` → blob size; `storage_path` → blob path; `ingested_at` → blob time. `content_hash`, `page_count` remain for the paper module; the former hashes extracted content rather than PDF bytes. |
| `pdf_locations` | `pdf_sha256` → PDF join; `path` → fallback when canonical storage path is empty; `seen_at`, `host` → deterministic newest-location selection. All four columns remain available for the paper module's distributed presence ledger. Checked absence (`path = ''`) never becomes a blob source. |
| `chunk_summaries` | `chunk_id` → mapped record; `summarizer` → summary kind and `legacy.summarizer:<name>` actor; `text` → summary text; `created_at` → summary time; `content_sha` → freshness gate; `status` → failed-row exclusion. `prompt_hash`, `token_count`, `attempts`, `last_error` are dropped from auxiliary output: the target has neither prompt/token columns nor retry state, and the copy schedules no work. |
| `chunk_embeddings` | `chunk_id` → mapped record; `embedder`, `vector` → embedding; `status` → failed-row exclusion; `content_sha` → freshness gate. `ref_id`, `kind` are replaced by authoritative mapped record root/type, never trusted as routing inputs. `attempts`, `last_error`, `created_at` are dropped: the target has no retry or derivation-time columns and work stays empty. |
| `ref_embeddings` | `ref_id` → thing; `embedder`, `embedding` → embedding, part `title`; `created_at` dropped because the target has no derivation-time column and time alone cannot establish source freshness. |
| `claim_embeddings` | `hub_ref_id` → thing; `embedder`, `vector` → embedding, part `claim`; `claim_sha` cannot be translated from the old BLAKE2b title stamp into a whole-record source hash with the installed SQL primitives, so provenance stays explicitly unknown; `embedded_at` dropped because the target has no corresponding column. |
| `tag_embeddings` | `namespace`, `value` join the tag's canonical alias `tag:<namespace>:<value>`; `embedder`, `vector` → embedding, part `tag`; `version` is extractor version, not record provenance, and is dropped; `embedded_at` dropped because the target has no corresponding column. Tags without copied aliases are omitted and counted. |
| `tags` | `tag_id` → vector source identity/tie breaker; `namespace`, `value` → tag alias lookup; `created_at` and the complete tag record belong to step 06. |
| `summarizers` | `name` registers actor `legacy.summarizer:<name>` in step 01. `prompt_template`, `config`, `is_default`, `description`, `deprecated_at`, `created_at` describe the old derivation engine and are not copied into content or work. |
| `ref_body_bytes` | `ref_id` → thing; `body_bytes` → state `core.body_bytes`; `computed_at` → that state's `updated_at`. This is a byte-count cache, not blob bytes or record tokens. |
| `ref_reads` | `ref_id` → thing; `n_agent`, `n_human` add to attention reads; `last_agent_at`, `last_human_at` contribute to `read_at`. Those four values plus `prev_agent_at`, `prev_human_at`, `last_agent_reader`, `last_human_reader`, `first_read_at` remain together in state `core.ref_reads`; state time is the greatest last/first read time. |

The wide content tables also participate. Each column is accounted for here,
including those the auxiliary steps deliberately leave to another owner.

| `refs` columns | Destination |
| --- | --- |
| `ref_id`, `kind` | Record identity/routing; step 02 owns their content representation. |
| `title`, `set_by`, `meta`, `retired_at`, `created_at`, `parent_id`, `owner_login` | Step 02 content, author and lifecycle. Step 10 extracts only `port.state_keys()` from `meta`; all other fields retain step 02's disposition. |
| `updated_at`, `auto_refresh_days`, `refreshed_at` | State `core.updated_at`, `core.auto_refresh_days`, `core.refreshed_at`; absent optional values create no row. |
| `human_verified_at`, `human_verified_by`, `human_verified_note`, `trust_origin`, `trust_confidence`, `trust_write_version` | State `provenance.<column>`; verification applies to every kind. |
| `last_viewed_at`, `last_recalled_at` | Attention `read_at`, `recalled_at`; read time takes the maximum with the reader ledger. |
| `pdf_sha256` | Step 08 blob attachment; missing PDF metadata fails the step. Saved ref versions receive their own saved PDF attachment. |
| `authors`, `year`, `provider`, `retraction_status`, `retracted_at`, `retraction_reason`, `retraction_url`, `retraction_checked_at`, `pdf_pages`, `pdf_role`, `doi_status`, `doi_validated_at` | Paper module transfer. |
| `alert_source`, `fingerprint`, `resolved_at` | Alert module transfer. |
| `prio` | Priority tagging for todo/gripe in step 06; other kinds remain for their modules. |
| `handle`, `code` | Step 05 names/aliases. |

| `chunks` columns | Destination |
| --- | --- |
| `chunk_id`, `ref_id`, `chunk_kind` | Piece mapping; cards become summaries of their thing. Summary kind is the original `chunk_kind`; vector part is `summary:<chunk_kind>`. |
| `text`, `set_by`, `created_at` | Step 03 content/attribution, or step 09 card summary text/author/time. |
| `ord`, `block_ids`, `token_count`, `section_path`, `page_first`, `page_last`, `pos`, `parent_chunk_id`, `retired_at` | Step 03 positions, locator data, tokens, structure and lifecycle. |
| `meta` | Step 03 data except `no_index`. The exact `no_index` value goes to `search.legacy_no_index.<old_chunk_id>` state; non-summary owners also get the boolean `search.no_index`, true if any mapped body/piece explicitly stored JSON true. Card flags never suppress a whole thing. |
| `content_sha` | Freshness gate; SHA-256 of mutable source text is verified. NULL stamps retain the legacy immutable-text contract. |
| `keywords` | Keyword terms, unioned with raw numeric spellings. NULL members are excluded; equal terms are deduplicated. |
| `numerics` | Full spellings in keyword terms and state `derive.numerics.<old_chunk_id>`; unitless finite decimal/scientific spellings additionally become keyword `numbers`. Units are never silently stripped. Scientific exponents accept one to three decimal digits. |
| `keywords_meta` | Legacy text hash gates keyword freshness; the full envelope, including scores, extractor/version and long forms, is preserved in state `derive.keywords_meta.<old_chunk_id>`. |
| `last_seen`, `last_dreamt`, `last_watched`, `accesses` | Attention `seen_at`, `dreamt_at`, `watched_at`, `reads`; positive accesses also contribute `last_seen` to `read_at`. Mapped counters sum and clocks take maxima, including cards. |
| `handle` | Step 05 aliases. |
| `tsv` | Dropped generated column: `core.record.tsv` is generated from target title/text. |

## State key ownership

State timestamps for ref fields/meta use the old `updated_at`, not an invented
content-edit time. Piece metadata uses the mapped edit time when available,
otherwise piece creation time. JSON null remains a state value.

| Prefix | Keys taken from `refs.meta` |
| --- | --- |
| `paper.` | `bib_parse_version`, `bib_retag_version`, `si_fetch`, `si_checked_at`, `pdf_preview_refetch`, `markup_refetch`, `oa_requeued` |
| `structure.` | `last_relax`, `last_electronic`, `last_tc` |
| `provenance.` | `claim_review_required` |
| `quest.` | `tick_count`, `asked_count`, `plan_tick_resume_streak` |
| `factory.` | `pipeline`, `dispatch`, `halt`, `breaker`, `llm_tier`, `llm_band_claimed_at`, `llm_band_failures`, `last_parked_at`, `unpark_attempts` |
| `core.` | `auto_check`, `conflict_search_claimed_at`, `tagline_claimed_at` |

## Provenance, selection and omissions

`of_hash = decode(repeat('00', 32), 'hex')` means the old source hash is
unknown, rather than a fabricated claim of freshness. Its mismatch with the
record hash uses the ordinary stale-row convention. Cards, summaries of
cards and their vectors have unknown whole-thing input. Ref/title and claim
vectors also have unknown provenance. A matching source text stamp certifies
piece summaries, keywords and body vectors only if the mapped record still
holds exactly that source text. Unstamped nonnegative-ordinal body text follows
the old immutable-text rule; negative-ordinal notes without a stamp cannot
certify freshness. A single folded body must equal the whole thing text;
multi-piece folded vectors remain unknown. Unknown rows are counted in reports.

Cards with the same mapped record/kind choose the newest creation time,
then greatest old chunk id. Other summary collisions use that order, then
source name in byte order. Keyword collisions choose greatest old chunk id.
Vector collisions prefer known provenance, then greatest old id and source
name in byte order. Losers are omitted and counted. Card vectors follow the
winning card. No result points at retired/version records; failed artifacts
are omitted and counted. No failure, claim or old retry schedules new work.

Logs of excluded jobs/pieces are omitted and counted by source/kind. Missing
blob owners are omitted and counted by kind. All PDF descriptors are kept,
including unowned ones. A shared hash chooses inline bytes before a path,
then earliest time and byte-ordered media/path; its media is immutable. Two
distinct attachments or conflicting dimensions on one owner fail and roll
back rather than discard bytes. Canonical PDF paths win; only an empty path
uses the newest nonempty location, ties by host then path in byte order.

No dedicated vector partition is attempted for a slug that
`core.embedding_partition` refuses; those rows use `core.embedding_shared`.
Other types get their own partition before insertion. Reports print
`SELECT core.index(<type>, <embedder>);` per populated pair, for
execution by the operator after bulk loading. No vector index is built here.

`dream_log`/`dream_transcripts`, reviews and trust ledgers remain module tables.
Old structured-design revision tables remain with the exported design archive;
they do not become versions or events of a newly imported document.
`llm_blob` and nanopublication bytes also remain with their modules; they are
not attachments of these copied records. The remaining paper metadata and
distributed PDF-location ledger are left for the paper module. `chunk_claims`,
old failed-artifact retry fields and embedding-index readiness describe the
old work engine and are deliberately not imported into `core.work`.

The largest write is the set-based `INSERT INTO core.embedding ... SELECT`.
Its source choices use narrow `port.derived_piece`, `port.card_choice` and
`port.embedding_source` rows with indexes created before the join, never
duplicated vector storage. Sorting choices and log chronology can spill to
temporary disk when `work_mem` is small; heap, ordinary-index and WAL writes
dominate the vector load. HNSW build memory is needed only for later index calls.
