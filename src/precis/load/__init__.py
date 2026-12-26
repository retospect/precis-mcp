"""Read model availability, local inference and host load.

The CLI reads the shared pool ledger and the ``config:model-availability``
overlay. It ranks the offerings with the same evaluator as shadow routing.
``precis load --toon`` prints compact tables. Use ``--json`` for the
structured report or ``--all`` to include metered offerings. Only ``--live``
runs local probes, and their readings stay in memory.

The optional worker passes ``quota_probe`` (Kimi, AGY and Codex) and
``quota_check`` (Claude) record measurements in the shared ledger. The
``/load`` web view and the CLI read it independently of those passes.

``view.PgLoadSource`` assembles an overlay, pools, heartbeats, serving
samples and optional live readings once per request. The shared report,
picker and renderers take these inputs without opening a store. Packaged
defaults are for seeding. An existing overlay remains authoritative.

The standalone distribution owns the pure APIs under ``precis_load``.
The hosted kind binds the caller's store. The old pure imports remain
available until 11.0. Keep ``python -m precis.load.collect`` for workers.
"""
