"""Read model availability, local inference and host load.

The CLI reads the shared pool ledger and the ``config:model-availability``
overlay. It ranks the offerings with the same evaluator as shadow routing.
``precis load --toon`` prints compact tables. Use ``--json`` for the
structured report or ``--all`` to include metered offerings. Only ``--live``
runs local probes, and their readings stay in memory.

The optional worker passes ``quota_probe`` (Kimi and Codex) and
``quota_check`` (Claude) record measurements in the shared ledger. The
``/load`` web view and the CLI read it independently of those passes.
"""
