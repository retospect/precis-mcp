"""Garden scan positions and timeout streaks independent of run retention.

Callers supply Content in a short transaction. Saving a family replaces its
snapshot, including removing cursors pruned by the tick; an omitted family
is preserved. Neither family waits for a successful run finish.
"""

from __future__ import annotations

from mcp_dispatch_pg import Content

_CURSORS = "garden.cursor"
_STREAKS = "garden.skip"


def load(content: Content) -> tuple[dict[str, int], dict[str, int]]:
    """Return saved cursors and streaks, with absent keys starting at zero."""
    families: list[dict[str, int]] = []
    for prefix in (_CURSORS, _STREAKS):
        values: dict[str, int] = {}
        for key, value in content.states(prefix, id=None, prefix=True).items():
            try:
                values[key.removeprefix(prefix + ".")] = int(value)
            except (TypeError, ValueError):
                continue
        families.append(values)
    return families[0], families[1]


def save(
    content: Content,
    *,
    cursors: dict[str, int] | None = None,
    streaks: dict[str, int] | None = None,
) -> None:
    """Replace supplied families in the caller's Content transaction."""
    for prefix, values in ((_CURSORS, cursors), (_STREAKS, streaks)):
        if values is None:
            continue
        keys = {f"{prefix}.{name}": value for name, value in values.items()}
        for key in content.states(prefix, id=None, prefix=True).keys() - keys.keys():
            content.state(None, key, None)
        for key, value in keys.items():
            content.state(None, key, value)
