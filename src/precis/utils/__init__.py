"""Shared leaf helpers — everything handlers, workers, the store and the
web/bridge packages need that has no domain of its own.

**Shape.** Flat modules plus two subpackages (``llm``, ``prompt``). Meant as
the bottom layer: most modules are leaves, but a few that render or merge
across kinds (``kind_facts``, ``handle_registry``, ``search_merge``, the eye
renderers) import from ``handlers/`` — treat those as the exceptions, not the
pattern. Module docstrings own the detail; this one only groups them.

The eye renderer assembles todo ``parent_id`` tree neighbours before its
empty-hop decision: link edges alone cannot establish an empty first hop.

Anchored edit resolution rejects unchanged text so a preview or write
cannot report an edit when the splice leaves the buffer intact.

Mention kinds derive lazily from the handle registry plus codeless caches.
Lazy discovery avoids cycles when handle-code plugins import mention consumers.

``link_target.canonical_python_target`` gives dotted root aliases precedence
over module paths, and refuses an alias the roots setting configures whose
checkout is missing. Python link sources use the same availability check.
Resolution on booted hubs uses the boot setting even when no roots were
supplied, and a booted hub with no python handler never accepts a dotted
alias its boot skipped — a checkout appearing later does not register it.
Hand-built hubs can consult process configuration and the on-disk probe
for ambiguous addresses.

**Groups.**

- *Outbound network + LLM seams.* :mod:`~precis.utils.safe_fetch` (SSRF guard —
  every agent-supplied-URL fetch goes through ``safe_get``/``safe_stream``;
  raw redirect-following ``httpx`` is a vulnerability), :mod:`~precis.utils.http`
  (the one shared client seam for network-reaching kinds), :mod:`~precis.utils.rate_limit`,
  :mod:`~precis.utils.outbound_policy` (the one policy resolver every
  outbound call goes through — rate bucket + slot hold, class defaults
  and DB overrides; its module docstring owns the model),
  :mod:`~precis.utils.deadline` (the ambient deadline every admission
  wait shortens under), :mod:`~precis.utils.url`, :mod:`~precis.utils.inject_scan` (tier-0
  prompt-injection scan). :mod:`precis.utils.llm` is the LLM routing layer
  (tiers, chains, transports; every routed call goes through ``route``);
  :mod:`precis.utils.prompt` is the prompt-assembly model. The ``claude -p``
  wrappers are :mod:`~precis.utils.claude_p` (worker judge calls),
  :mod:`~precis.utils.claude_agent` (agentic calls),
  :mod:`~precis.utils.claude_oauth` / :mod:`~precis.utils.claude_quota`.
- *Text and parsing.* Block parsers for the prose kinds (``md_parse``,
  ``tex_parse``, ``plaintext_parse``), :mod:`~precis.utils.chunk_ingest` (the
  parsed-blocks to ``ChunkInsert`` pipeline — embeddings stay NULL, the worker
  fills them), :mod:`~precis.utils.chunk_slug`, :mod:`~precis.utils.fractional`
  (sibling-scoped chunk ordering), :mod:`~precis.utils.edit_resolve` (anchored
  edits), sentence/keyword/segmentation helpers (``sentences``, ``rake``,
  ``semantic_keywords``, ``segmentation``, ``abbreviations``), the LaTeX
  hardening/fix layers (``tex_hardening``, ``tex_mechanical_fix``,
  ``compile_guard``), and the draft helpers (``draft_markup``,
  ``draft_regex``, ``house_style``, ``wordcount``).
- *Identity and addressing.* :mod:`~precis.utils.handle_registry` (the single
  source of universal handles), :mod:`~precis.utils.draft_markup` (draft
  chunk handles), :mod:`~precis.utils.mentions` (bare prose handles accept
  either case for autolinks and write receipts, in step with the retirement
  guard), :mod:`~precis.utils.slug`,
  :mod:`~precis.utils.authors`, :mod:`~precis.utils.short_cite`,
  :mod:`~precis.utils.file_id` / :mod:`~precis.utils.workspace` (prose-file
  kinds under ``PRECIS_ROOT``).
- *Search and render plumbing.* :mod:`~precis.utils.search_merge`,
  :mod:`~precis.utils.ref_hybrid`, :mod:`~precis.utils.embed_query` (degrades
  to lexical on a bad embedder), :mod:`~precis.utils.toc` / ``toc_db``,
  :mod:`~precis.utils.fisheye` / ``refeye`` / ``eye_render``,
  (chunk rollup eyes place stored links at their record or chunk attachment
  before collapsing neighbours, so distinct passages keep their own links;
  attachment groups share batched neighbour metadata reads),
  :mod:`~precis.utils.entity_courtesy` (one batched read of entity state for
  memory bodies and neighbour rows; reads tombstones without following redirects
  so old mentions disclose their successor, with no stored state copy;
  render lookups log and omit the overlay on failure so source reads survive,
  while the underlying lookup stays strict for SQL regression tests),
  :mod:`~precis.utils.next_block` (the ``Next:`` hint block),
  :mod:`~precis.utils.search_header`, :mod:`~precis.utils.reaction_graph`
  (a missing route barrier makes the whole-path span unavailable; treating
  a failed NEB as barrierless would fabricate a favorable objective),
  :mod:`~precis.utils.pathway_kinetics_summary` (ten-value axis summaries
  plus exact remainder counts keep distinct basis hashes within transport
  limits; axis pagination preserves access to every value and count).
- *Units, time, env.* :mod:`~precis.utils.units` (ingest-any, SI internally),
  :mod:`~precis.utils.timeutil` (coerce to tz-aware UTC),
  :mod:`~precis.utils.utc_logging`, :mod:`~precis.utils.env`.
- *Process plumbing.* :mod:`~precis.utils.db_log_handler` (centralised worker
  logs), :mod:`~precis.utils.db_retry`, :mod:`~precis.utils.load_gate`,
  :mod:`~precis.utils.container_limits` (rlimit refusals are returned to the
  spawn caller so the pre-exec path avoids logging locks),
  :mod:`~precis.utils.optional_deps`
  (lazy-import guards for extras).

Table rows may omit all formula cells, mapping inputs in data-column order
to match the documented formula example. Full-width inputs remain valid;
only caller-supplied formula values produce discard notes, so re-evaluating
stored results stays quiet. ``table_data.normalize_table`` owns expansion
and note collection for both creation and row insertion.
Table reads render canonical cells with verbatim backslashes; stored Markdown
keeps reversible escaping for fallback recovery without canonical metadata.

Gripe provenance uses ``gripe_origin_class.classify_origin`` at intake, triage
and operator backfill. A single deterministic rule set preserves explicit
classifications and leaves unknown origins empty rather than guessing from
an agent identity.

Gripe progress uses ``gripe_stats.rolling_stats`` on both surfaces. Verification
evidence must share the current closure's transaction clock so an earlier pass
cannot carry across a reopen; duplicate closures require a gripe successor,
timed by the STATUS attachment on a live wontfix close or by ``retired_at``
on a retirement.

Workers and the CLI share ``gripe_ops`` for filing, commenting, closing,
waking and returning gripes to triage. The active gripe handler owns filings
and plain comments. Core status changes use ``todocore.verify.move`` to keep
the status check, comment and transition together under the gripe's lock.

**Seams.** Most helpers are pure; the DB-touching ones (``db_log_handler``,
``rate_limit``, ``handle_registry``) take their connection or store from the
caller. A generic helper wanted by two or more packages belongs here — look for
an existing home before adding a private copy; a helper with one domain owner
stays with that owner. Conventions that bite: ``docs/conventions/``.
"""
