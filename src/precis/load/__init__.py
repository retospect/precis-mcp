"""One load view: model availability, live quota probes, local inference and host load.

Specs me692970 and me8892398. ``precis load`` (:mod:`precis.cli.load`) prints
the cleverness-ordered availability table that
:func:`~precis.load.availability.evaluate_availability` builds from the
display overlay (:mod:`~precis.load.overlay`, stored at
``config:model-availability``) and the cached ``llm:<account>:<window>``
pool rows; ``GET /llm/pools`` renders the same report. ``--json`` prints
the same data; ``--live`` runs the probes below and folds their readings
in; ``--record`` is the only write.

Sources, each of which fails closed (a reading with ``percent_left=None``
and a plain ``reason``, never a raised error and never a guess):

* **Quota windows**, one :class:`~precis.load.readings.QuotaProbe` per vendor:
  :mod:`~precis.load.claude` (the ``claude_quota_snapshot`` row that
  ``workers.quota_check`` writes), :mod:`~precis.load.codex` (the newest
  rollout file the ``codex`` CLI wrote), :mod:`~precis.load.agy`
  (``agy usage --json``), :mod:`~precis.load.kimi` and
  :mod:`~precis.load.devin` (no machine-readable plan figure: always unknown
  with the reason).
* **Local inference**, :mod:`~precis.load.serving`: the newest
  ``host_heartbeat_log`` row per serving host (SGLang gauges scraped by
  ``workers.serving_metrics``).
* **Hosts**, :mod:`~precis.load.hosts`: ``Store.recent_heartbeats()`` (load,
  memory, slices running).

Binding rule (me543832): a probe runs the vendor's own CLI or reads a file
that CLI wrote. It never opens ``auth.json``, credentials, an OAuth or
keyring entry, never calls a vendor backend, never types into a pane, and
tokens or account emails never reach output (a static scan in
``tests/test_load_view.py`` holds the first part).

:mod:`~precis.load.view` folds live readings into the pool rows, runs the
evaluator and renders. Nothing here needs a database: without one the
overlay banner, the live probe lines and transient pools still print.

The host-local probe core (:mod:`~precis.load.readings`, :mod:`~precis.load.agy`,
:mod:`~precis.load.codex`, :mod:`~precis.load.pools`, :mod:`~precis.load.collect`)
is standard library only (an import-linter contract holds it): the per-host
``quota_probe`` job runs it and :mod:`~precis.load.manifest` declares its
``tool:agy`` / ``tool:codex`` needs (me8892397).
"""
