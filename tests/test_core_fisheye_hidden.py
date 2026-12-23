"""A record the caller may not see changes nothing a fisheye shows (gr8888386).

Two fixtures that differ only by a hidden record, or by what lies beyond
one, render byte-identical fisheyes for a caller who cannot see it: the
same records at the same steps, in the same order, under the same relation
names, with the same omitted line. A hidden record may still show as a
placeholder, which names nothing and is one line per step and relation
however many records it stands for, so each pair keeps one hidden record in
the differing group in both fixtures.

Covered here are the views the interim makes exact: a limit that returns
the focus alone, and a limit the walk stops short of, at every depth where
no visible record's distance runs through a hidden one. Until the gate's
scope is inside Content's walk (gate step (a), mcp-dispatch-pg 0.3), a
hidden record still takes a slot of a limit the walk fills, and a record's
step is its distance in the unfiltered walk; the full property over every
limit and depth is that step's acceptance test.

Fixture and helpers: ``tests/test_core_gate_pipeline.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from precis.content import gate
from precis.testing.content import ACTOR, register_type
from tests._issue_fixture import issue_registry as issue_registry
from tests.test_core_gate_pipeline import DiaryHandler, core

pytestmark = pytest.mark.db

__all__ = ["core"]

#: A limit that returns the focus alone, and one the walk stops short of.
ONLY_FOCUS, ROOMY = 1, 60

Built = tuple[Any, dict[str, Any]]


@pytest.fixture
def diary(core: SimpleNamespace) -> Any:
    """The owned toy kind, read as its owner "reader"; it nests anything."""
    register_type(core.db, type=DiaryHandler.type, code=DiaryHandler.code)
    return DiaryHandler(core.pool, actor=ACTOR, viewer="reader")


def _put(core: SimpleNamespace, title: str, **placement: Any) -> Any:
    return core.content.put(DiaryHandler.type, title=title, text=title, **placement)


def _card(core: SimpleNamespace, title: str) -> Any:
    """A record of a kind no door serves: hidden from every caller here."""
    return core.content.put("anki", title=title, text=title, owner="someone-else")


def _seen(diary: Any, built: Built, *, depth: int, limit: int) -> str:
    """The fisheye of the focus, with every record's handle named by its label."""
    focus, records = built
    body: str = diary.get(id=focus.id, view="fisheye", depth=depth, limit=limit).body
    for label, record in sorted(records.items(), key=lambda item: -len(item[1].handle)):
        body = body.replace(record.handle, f"<{label}>")
    return body


def _under_hidden_parent(core: SimpleNamespace, *, grand: bool) -> Built:
    """Child under a hidden parent, with visible neighbours; with grand, the
    hidden parent itself sits under a visible ancestor the caller reaches
    only through it."""
    records: dict[str, Any] = {}
    if grand:
        records["grand"] = _put(core, "Grand")
        records["middle"] = _put(
            core, "Middle", under=records["grand"].id, owner="someone-else"
        )
        child = _put(
            core,
            "Child",
            under=records["grand"].id,
            parent=records["middle"].id,
            owner="reader",
        )
    else:
        records["middle"] = _put(core, "Middle", owner="someone-else")
        child = _put(core, "Child", under=records["middle"].id, owner="reader")
    records["child"] = child
    for n in range(3):
        records[f"near{n}"] = _put(core, f"Near {n}")
        core.content.link(child.id, "related-to", records[f"near{n}"].id)
    records["far"] = _put(core, "Far")
    core.content.link(records["near0"].id, "related-to", records["far"].id)
    return child, records


def _routes(core: SimpleNamespace, *, shortcut: bool) -> Built:
    """hub → v1 → v2 → x is visible; with shortcut, a second hidden card
    beside the first also reaches x: hub → card2 → x, two hops."""
    records: dict[str, Any] = {"hub": _put(core, "Hub", owner="reader")}
    hub = records["hub"]
    records["card"] = _card(core, "Card")
    core.content.link(hub.id, "related-to", records["card"].id)
    for name in ("v1", "v2", "x"):
        records[name] = _put(core, name.upper())
    core.content.link(hub.id, "related-to", records["v1"].id)
    core.content.link(records["v1"].id, "related-to", records["v2"].id)
    core.content.link(records["v2"].id, "fixes", records["x"].id)
    if shortcut:
        records["card2"] = _card(core, "Card 2")
        core.content.link(hub.id, "related-to", records["card2"].id)
        core.content.link(records["card2"].id, "cites", records["x"].id)
    return hub, records


@pytest.mark.parametrize(
    ("depth", "limit"),
    [(depth, limit) for depth in (1, 2, 3) for limit in (ONLY_FOCUS, ROOMY)],
)
def test_an_ancestor_above_a_hidden_ancestor_changes_nothing_shown(
    core: SimpleNamespace, diary: Any, depth: int, limit: int
) -> None:
    """Content counts every ancestor among the omitted; with grand, one more
    the caller may not reach. Neither the count nor anything else differs."""
    plain = _seen(
        diary, _under_hidden_parent(core, grand=False), depth=depth, limit=limit
    )
    extra = _seen(
        diary, _under_hidden_parent(core, grand=True), depth=depth, limit=limit
    )
    assert plain == extra
    assert "Omitted: not counted" in extra and "<grand>" not in extra, extra


@pytest.mark.parametrize(
    ("depth", "limit"),
    [(1, ONLY_FOCUS), (2, ONLY_FOCUS), (3, ONLY_FOCUS), (1, ROOMY), (2, ROOMY)],
)
def test_a_short_route_through_a_hidden_record_changes_nothing_shown(
    core: SimpleNamespace, diary: Any, depth: int, limit: int
) -> None:
    plain = _seen(diary, _routes(core, shortcut=False), depth=depth, limit=limit)
    extra = _seen(diary, _routes(core, shortcut=True), depth=depth, limit=limit)
    assert plain == extra
    assert "Omitted: not counted" in extra and "cites" not in extra, extra


def test_a_walk_that_hides_nothing_and_stops_short_still_counts(
    core: SimpleNamespace, diary: Any
) -> None:
    hub, _ = _routes(core, shortcut=False)
    lone = _put(core, "Lone", owner="reader")
    friend = _put(core, "Friend")
    core.content.link(lone.id, "related-to", friend.id)
    body = diary.get(id=lone.id, view="fisheye", depth=1, limit=ROOMY).body
    assert "Omitted: 0 one-step records" in body, body
    assert hub.handle not in body, body


@pytest.mark.parametrize("filler", ["retired", "self"])
def test_a_short_walk_does_not_count_a_hidden_record_its_link_cap_left_out(
    core: SimpleNamespace, diary: Any, filler: str
) -> None:
    """Content caps each source's links as raw rows (the walk's limit) before
    it drops retired destinations and ones already walked. Two newer links
    fill that cap, the walk returns the focus alone (short of limit=2), and
    the older link to a hidden card is counted among the omitted without the
    gate seeing it."""
    focus = _put(core, "Focus", owner="reader")
    card = _card(core, "Card")
    core.content.link(focus.id, "fixes", card.id)
    if filler == "retired":
        gone = [_put(core, f"Gone {n}") for n in range(2)]
        for other in gone:
            core.content.link(focus.id, "related-to", other.id)
        core.content.retire([other.id for other in gone])
    else:
        for relation in ("related-to", "cites"):
            core.content.link(focus.id, relation, focus.id)
    body = diary.get(id=focus.id, view="fisheye", depth=1, limit=2).body
    # The card never reached the gate: no placeholder stands for it.
    assert gate.HIDDEN not in body, body
    assert "Omitted: 1" not in body and "Omitted: not counted" in body, body
