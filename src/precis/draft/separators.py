"""Silent-separator heading styles (a scene break, the ``* * *`` divider).

A separator heading carries no title text, contributes no ToC entry and
consumes no section number; the export backends render a centered break
glyph. Lives here (not in ``export``) so the store's ToC query, the draft
handler and the exporters share one set. v1 ships ``scene-break``; a
future part-divider is the same shape and joins the set.
"""

from __future__ import annotations

SEPARATOR_STYLES: frozenset[str] = frozenset({"scene-break"})
