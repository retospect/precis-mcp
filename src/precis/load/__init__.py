"""One load view: vendor quota windows, local inference and host load.

Spec me692970 (dark-factory Step 8, "quota remaining against time to reset
or deadline; pacing position"); the text form is the last paragraph of
me724512: one line per window with name, % used, % expected, hours to reset.
``precis load`` (:mod:`precis.cli.load`) prints it; ``--json`` prints the
same data; ``--record`` is the only write.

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

:mod:`~precis.load.view` joins readings to the ``llm:<account>:<window>``
pool rows for ``% expected`` (:func:`precis.utils.llm.accounts.pacing`) and
renders. Nothing here needs a database: file and CLI probes still print.
"""
