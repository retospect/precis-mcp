"""The one RENAMES table: handler argument keys that cannot be wrapper names.

The table, ``RESERVED_KEYS`` and ``to_wrapper`` live in
:mod:`precis.utils.callform` (stdlib only, shipped in the geom wheel) and are
re-exported here, so every existing import keeps working. The wrapper classes
(``precis.mcpd.kinds.<kind>``) take their ``RENAMES`` from :func:`for_kind`;
the translator and :func:`precis.mcpd.verbcall.render_verb` read the same
table, so a wrapper and the call text cannot drift. The shape and the reasons
for each rename are documented on ``RENAMES`` there.
"""

from __future__ import annotations

from precis.utils.callform import RENAMES as RENAMES
from precis.utils.callform import RESERVED_KEYS as RESERVED_KEYS
from precis.utils.callform import to_wrapper as to_wrapper


def for_kind(kind: str) -> dict[str, dict[str, str]]:
    """``{verb: {wrapper name: handler key}}`` for ``kind`` (``{}`` when none).

    A fresh plain dict of plain dicts, safe to mutate and to pass to
    ``forward(..., RENAMES.get("<verb>"))``.
    """
    return {verb: dict(pairs) for verb, pairs in RENAMES.get(kind, {}).items()}
