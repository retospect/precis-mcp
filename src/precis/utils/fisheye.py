"""Render a skill section with nearby headings, summaries and wikilinks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from precis.workers.working_set import Extent

#: Graduated forward-biased span for a fidelity eye: ±5 full / ±10 summary /
#: ±15 kwd, measured over reading-order neighbours (not just siblings). The
#: backward reach is half the forward reach.
_FIDELITY_FULL = 5
_FIDELITY_SUMMARY = 10
_FIDELITY_KWD = 15

#: One-line summary cap: a toc/ancestor/skirt line stays a bookmark, not a
#: node's prose body. The verbatim body is what a ``full`` eye is for.
_SUMMARY_LINE_CAP = 100


class _Chunk(Protocol):
    # Read-only properties, not plain attributes — frozen dataclasses
    # (DraftChunk) don't satisfy a mutable-attribute protocol.
    @property
    def chunk_id(self) -> int: ...
    @property
    def ref_id(self) -> int: ...
    @property
    def handle(self) -> str: ...
    @property
    def chunk_kind(self) -> str: ...
    @property
    def text(self) -> str: ...
    @property
    def parent_chunk_id(self) -> int | None: ...
    @property
    def depth(self) -> int: ...
    @property
    def dc(self) -> str: ...


def _summary_line(chunk: _Chunk, views: dict[str, dict[str, str]]) -> str:
    """A one-line summary for a node: summary → keywords → first text line,
    whitespace-collapsed and capped so a prose body can't spill the bookmark."""
    v = views.get(chunk.dc, {})
    g = v.get("summary") or v.get("keywords") or chunk.text or ""
    flat = " ".join(g.split())
    return (
        flat
        if len(flat) <= _SUMMARY_LINE_CAP
        else flat[: _SUMMARY_LINE_CAP - 1].rstrip() + "…"
    )


def _summary_text(chunk: _Chunk, views: dict[str, dict[str, str]]) -> str:
    """The summary body for a ``summary`` render — the llm-v1 summary, else a
    keyword line, else the (possibly truncated) first paragraph."""
    v = views.get(chunk.dc, {})
    if v.get("summary"):
        return v["summary"]
    if v.get("keywords"):
        return f"[keywords] {v['keywords']}"
    line = chunk.text.strip().splitlines()[0] if chunk.text.strip() else ""
    return line[:300]


def _ancestors(by_id: Mapping[int, _Chunk], target: _Chunk) -> list[_Chunk]:
    """The ancestor branch root→…→parent (the ``section_path``), by walking
    ``parent_chunk_id`` up. Excludes the target."""
    chain: list[_Chunk] = []
    pid = target.parent_chunk_id
    seen: set[int] = set()
    while pid is not None and pid in by_id and pid not in seen:
        seen.add(pid)
        node = by_id[pid]
        chain.append(node)
        pid = node.parent_chunk_id
    chain.reverse()
    return chain


def render_fisheye_span(
    chunks: Sequence[_Chunk],
    target: _Chunk,
    views: dict[str, dict[str, str]],
    extent: Extent | str | int = Extent.FULL,
    *,
    ring: Callable[[], str] | None = None,
) -> str:
    """Show the requested section, adding neighbouring text at wider extents."""
    ext = Extent.parse(extent)

    # Content-only rungs: the node *alone* — ``summary`` renders a summary of
    # it, ``verbatim`` its full text. No surroundings; the spatial ring is
    # what the ``fisheye`` rung is for.
    if ext is Extent.SUMMARY:
        return f"▸ {target.dc} [{target.chunk_kind}]\n{_summary_text(target, views)}"
    if ext is Extent.FULL:
        return f"▸ {target.dc} [{target.chunk_kind}]\n{target.text}"

    # Surroundings rungs share the ancestor branch (section_path), so the node
    # never floats free of its heading.
    lines: list[str] = []
    by_id = {c.chunk_id: c for c in chunks}
    anc = _ancestors(by_id, target)
    if anc:
        crumb = " › ".join(_summary_line(a, views) or a.dc for a in anc)
        lines.append(f"↑ {crumb}")

    # kwd (or a collapsed NONE) — a one-line bookmark under its ancestor path.
    if ext <= Extent.TOC:
        lines.append(f"▸ {target.dc}  {_summary_line(target, views)}")
        return "\n".join(lines)

    lines.extend(_render_fidelity_span(chunks, target, views))
    if ext >= Extent.HOP1 and ring is not None:
        ring_text = ring()
        if ring_text:
            lines.append("")
            lines.append(ring_text)
    return "\n".join(lines)


def _render_fidelity_span(
    chunks: Sequence[_Chunk],
    target: _Chunk,
    views: dict[str, dict[str, str]],
) -> list[str]:
    """Show closer sections in full and look farther forward than back."""
    pos = next((i for i, c in enumerate(chunks) if c.chunk_id == target.chunk_id), 0)
    out: list[str] = []
    # Backward reach is half the forward reach (forward-biased).
    lo = max(0, pos - _FIDELITY_KWD // 2)
    hi = min(len(chunks), pos + _FIDELITY_KWD + 1)
    for i in range(lo, hi):
        c = chunks[i]
        dist = abs(i - pos)
        indent = "  " * c.depth
        if dist == 0:
            out.append(f"{indent}▸ {c.dc} [{c.chunk_kind}]\n{c.text}")
        elif dist <= _FIDELITY_FULL:
            out.append(f"{indent}{c.dc} [{c.chunk_kind}]\n{c.text}")
        elif dist <= _FIDELITY_SUMMARY:
            out.append(
                f"{indent}· {c.dc}  {_summary_text(c, views)}{_chunk_size_cell(c)}"
            )
        else:
            out.append(
                f"{indent}· {c.dc}  {_summary_line(c, views)}{_chunk_size_cell(c)}"
            )
    return out


def _chunk_size_cell(c: _Chunk) -> str:
    """`` · <n>kB`` — the chunk's own text size at ≥1 kB (text is loaded)."""
    from precis._result_budget import size_cell

    sz = size_cell(len((c.text or "").encode("utf-8")))
    return f" · {sz}" if sz else ""
