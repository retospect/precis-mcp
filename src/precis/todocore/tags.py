"""Tags of known records: OPEN tags, claims and clusters; attempt ordinals.

Replaces part of the ``tags_of`` group of ``precis.todorows.tags``:
``open_tags_of`` and ``open_tags_with_visibility`` (``open_tags``),
``live_claims_of`` (``claimed``), ``other_live_claim`` (``other_claim``),
``latest_unexpired_claim`` (``latest_claim``), ``open_value_marker``
(``has_open``), ``next_attempt`` and ``live_gripe_clusters`` (``clusters``).

The old tables kept free-form tags under the ``OPEN`` and ``FLAG`` namespaces
and closed axes such as ``STATUS:done`` under their own. On core every tag is
one name, and a name with a colon sits in the namespace before it, so
``claimed-by:x`` and ``STATUS:done`` look alike. An old OPEN value is a name
outside the closed axes: those whose prefix is upper case, as the old parser
read them, and ``alert-state``. OPEN and FLAG share their names on core.

Core returns unexpired taggings only; the old readers without an expiry
condition also returned expired ones.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from mcp_dispatch_pg import Content, Record

from precis.todocore import read

CLAIM_NAMESPACE = "claimed-by"
CLUSTER_NAMESPACE = "cluster"

#: Closed axes of the old tables whose name is not upper case.
_LOWER_CASE_AXES = frozenset({"alert-state"})


def closed(name: str) -> bool:
    """Whether the name was a closed-axis tag on the old tables, not an OPEN value."""
    prefix, colon, _ = name.partition(":")
    return bool(colon and prefix) and (prefix.isupper() or prefix in _LOWER_CASE_AXES)


def open_names(row: Record) -> list[str]:
    """The record's unexpired tags that were OPEN (or FLAG) values, in name order."""
    return sorted(name for name in row.tags if not closed(name))


def open_tags(content: Content, ids: Iterable[int]) -> dict[int, list[str]]:
    """``{id: open names}`` for the readable records among ids that carry any."""
    return {
        id: names
        for id, row in read.records(content, ids).items()
        if (names := open_names(row))
    }


def has_open(content: Content, id: int, name: str) -> bool:
    """Whether the record carries the OPEN tag ``name``."""
    row = read.one(content, id)
    return row is not None and name in open_names(row)


def _claims(content: Content, ids: Iterable[int]) -> list[tuple[int, str, datetime]]:
    """``(id, claim, expires_at)`` for every unexpired claim with an expiry."""
    asked = list(dict.fromkeys(ids))
    if not asked:
        return []
    return [
        (t.record, t.name, t.expires_at)
        for t in content.tags(asked, namespaces=CLAIM_NAMESPACE)
        if t.expires_at is not None
    ]


def claimed(content: Content, ids: Iterable[int]) -> set[int]:
    """The ids among ``ids`` that carry a live claim lease (an expiry in the future).

    A claim without an expiry predates leases and does not count.
    """
    return {id for id, _, _ in _claims(content, ids)}


def other_claim(content: Content, id: int, holder: str) -> str | None:
    """A live claim on the record held by anyone but ``holder``: the lowest name."""
    others = sorted(name for _, name, _ in _claims(content, [id]) if name != holder)
    return others[0] if others else None


def latest_claim(content: Content, id: int, now: datetime) -> str | None:
    """The claim with the latest expiry after ``now``, or None."""
    live = [
        (expires, name) for _, name, expires in _claims(content, [id]) if expires > now
    ]
    return max(live)[1] if live else None


def next_attempt(row: Record) -> int:
    """This run's 1-based attempt ordinal: one more than the burned attempts.

    The old tables kept them as ``attempt:<n>`` tags; core keeps the count in
    the ``factory.attempt`` state key (``read.attempt``).
    """
    return (read.attempt(row) or 0) + 1


def clusters(content: Content, types: str = "gripe") -> list[str]:
    """The ``cluster:`` slugs on live records of the given types, sorted."""
    counts = content.find(types=types, count=CLUSTER_NAMESPACE)
    assert isinstance(counts, dict)
    return sorted(counts)
