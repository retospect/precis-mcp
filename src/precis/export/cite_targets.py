"""Which papers a block of draft text cites, in the export's own grammar.

:func:`retraction_targets` resolves every paper/patent cite in a chunk's
text (handles, ``§slug`` cites, ``paper:slug`` refs, and ``[fi]`` finding
cites mined through their evidence papers) to its source ref, the way the
LaTeX exporter reads the same text. The web reader's per-block retraction
triangle and the draft citation table (:mod:`precis.export.citation_table`)
both read it, so "where is this paper cited" and "what does this block
cite" cannot disagree.
"""

from __future__ import annotations

import re
from typing import Any

from precis.utils import handle_registry


def finding_cite(m: re.Match[str]) -> tuple[str, str | None] | None:
    """``(finding handle, pin)`` when the ``_COMBINED_BODY`` match ``m``
    cites a finding record (``[fi5]``, ``[label](fi5)``, ``fi5``), else
    ``None``."""
    finding = (
        (m.group("tgt") or "").strip()
        if m.group("disp")
        else (m.group("bare") or m.group("bcite") or "")
    )
    parsed = handle_registry.parse(finding)
    if parsed is None or parsed[0] != "finding" or parsed[1]:
        return None
    return finding, m.groupdict().get("pin")


def retraction_targets(
    store: Any, text: str, cache: dict[Any, Any]
) -> list[tuple[str, Any]]:
    """Resolve the papers cited in the block using the export grammar.

    Reads the LaTeX exporter's citation grammar (``_COMBINED_BODY`` via
    ``_iter_refs``, which skips bare ``pa<id>`` tokens inside verbatim
    spans: code, not a cite, td607394). A ``[fi]`` claim-hub or finding
    cite is mined through its evidence papers (``finding_retraction_keys``),
    so a retraction on a paper the finding rests on shows at the finding.

    The cache is shared across the rendered window so repeated handles and
    cite keys resolve once. Finding citations use the same derived and pinned
    evidence as the LaTeX renderer.
    """
    if not text:
        return []
    from precis.export import walker
    from precis.export.latex import (
        _COMBINED_BODY,
        _RAWCITE_HANDLE,
        _iter_refs,
        finding_retraction_keys,
    )
    from precis.export.sources import _resolve_source_ref
    from precis.utils import mentions

    si_cache = cache.setdefault("si_slug", {})
    si_target = cache.setdefault("si_target", {})

    def _handle_key(token: str) -> str | None:
        """A paper/patent handle token → its cite key, once per window."""
        k = ("h", token)
        if k not in cache:
            hit = walker.resolve_cite_handle(store, token)
            cache[k] = hit[0] if hit else None
        return cache[k]

    def _slug_key(slug: str) -> str:
        """A written cite slug → its canonical cite key (alias → slug, SI
        record → parent) — memoised inside ``si_cache``/``si_target``."""
        key, _is_si = walker.resolve_si_slug(
            slug,
            store,
            si_cache=si_cache,
            target_cache=si_target,
            warnings=[],
        )
        return key

    def _ref_for(key: str) -> Any | None:
        """A cite key → its paper/patent/datasheet ref, once per window."""
        k = ("r", key)
        if k not in cache:
            cache[k] = _resolve_source_ref(store, key)
        return cache[k]

    targets: list[tuple[str, Any]] = []
    for m in _iter_refs(text, _COMBINED_BODY):
        label: str | None = None
        key: str | None = None
        if m.group("rawcite") is not None:
            hm = _RAWCITE_HANDLE.match(m.group("rawcite"))
            if hm is not None:
                label = hm.group(0)
                key = _handle_key(label)
        elif m.group("disp") is not None:
            tgt = m.group("tgt").strip()
            if tgt.startswith("§"):
                cm = mentions.DRAFT_CITE_PATTERN.fullmatch(tgt)
                if cm is not None:
                    label = cm.group("slug")
                    key = _slug_key(label)
            else:
                base, _sel = handle_registry.split_selector(tgt)
                parsed = handle_registry.parse(base)
                if parsed is not None and parsed[0] in ("paper", "patent"):
                    label = base
                    key = _handle_key(tgt)
        elif m.group("bare") is not None:
            bare = m.group("bare")
            if bare[0] == "§":
                cm = mentions.DRAFT_CITE_PATTERN.fullmatch(
                    bare + (m.group("sel") or "")
                )
                if cm is not None:
                    label = cm.group("slug")
                    key = _slug_key(label)
            elif bare[0] != "¶":
                tgt = bare + (m.group("sel") or "")
                parsed = handle_registry.parse(bare)
                if parsed is not None and parsed[0] in ("paper", "patent"):
                    label = bare
                    key = _handle_key(tgt)
        elif m.group("ref") is not None:
            if m.group("kind") == "paper":
                label = m.group("id")
                key = _slug_key(label)
        elif m.group("bare_paper") is not None:
            label = m.group("bare_paper").split("~", 1)[0]
            key = _slug_key(label)
        elif m.group("bcite") is not None:
            token = m.group("bcite")
            parsed = handle_registry.parse(token)
            if parsed is not None and parsed[0] in ("paper", "patent"):
                label = token
                key = _handle_key(token)
        if key is None or label is None:
            hit = finding_cite(m)
            if hit is not None:
                finding, pin = hit
                cache_key = ("finding", finding, pin)
                if cache_key not in cache:
                    cache[cache_key] = (
                        finding_retraction_keys(store, finding, pin)
                        if store.resolve_handle(finding) is not None
                        else []
                    )
                for finding_key in cache[cache_key]:
                    ref = _ref_for(_slug_key(finding_key))
                    if ref is not None:
                        targets.append((finding, ref))
            continue
        ref = _ref_for(key)
        if ref is not None:
            targets.append((label, ref))

    return targets


__all__ = ["finding_cite", "retraction_targets"]
