"""Slice 0c (gr514460, R-e): one normaliser for the pcb batch rows.

``precis.pcb.rows`` is the single row-shaping layer ``_pcb_apply`` and
the wheel-side ``batch_to_graph`` both call. These tests prove it: a
board applied through ``pcb_apply``/``pcb_graph`` on the dev DB emits the
same normalised rows as ``batch_to_graph`` on ``Board.to_batch()`` —
instances, nets (with members), unconnected pins, roles, stackup —
including the two store passes a mirror used to miss (pad-number →
pin-name remap, declare-all footprint completion, connection ghosts).
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.part import PartHandler
from precis.pcb import local as pcb_local
from precis.pcb import rows as pcb_rows
from precis.store import Store
from precis_geom import pcb

_SRC = Path(__file__).resolve().parents[1] / "src"


def _parity_board() -> Any:
    b = pcb.Board("rows-parity", stackup=4)
    fp = pcb.Footprint(
        "DIP4",
        [
            pcb.pad("1", "rect", 0.0, 0.0, w=1.0, h=2.0),
            {"number": "2", "shape": "rect", "x": 2.54, "y": 0.0, "w": 1.0, "h": 2.0},
            {"number": "3", "shape": "rect", "x": 5.08, "y": 0.0, "w": 1.0, "h": 2.0},
            {
                "number": "8",
                "shape": "circle",
                "x": 7.62,
                "y": 0.0,
                "w": 1.2,
                "h": 1.2,
                "drill": 0.8,
            },
        ],
        pin_map={"3": "GPIO2", "8": "GND1"},
    )
    u1 = b.part(
        "U1",
        footprint=fp,
        label="uC",
        roles={"vbat"},
        pins=[
            {
                "name": "VDD",
                "tags": ["power_in"],
                "etype": "power_in",
                "meta": {
                    "note": "rail pin",
                    "max_current_a": 0.5,
                    "max_voltage_v": 3.3,
                    "assume": "vdd rail",
                },
            },
            {"name": "GPIO1", "etype": "bidi"},
            {"name": "NC1", "nc": True},
            {
                "name": "SW1",
                "client_of": {"role": "vbat", "min_voltage_v": 2.7},
                "etype": "power_in",
                "meta": {
                    "max_current_a": 0.5,
                    "max_voltage_v": 3.3,
                    "assume": "vbat switch",
                },
            },
            {"name": "HS", "max_voltage_v": 3.6, "rail": "3v3"},
        ],
    )
    r1 = b.part("R1", lcsc="C25804", pins=["1", "2"])
    vbat = b.net("VBAT", cls="power", current=0.5, voltage=3.3)
    gnd = b.net("GND")
    sig = b.net("SIG", function="reset")
    b.role("vbat", voltage=3.3)
    u1["GND1"].etype("power_in", max_current_a=0.5, max_voltage_v=3.3, assume="ic gnd")
    u1["GPIO2"].etype("input", fmax_hz=0.0, assume="reset line")
    r1["1"].etype("passive", fmax_hz=0.0, assume="resistor")
    vbat.tie(u1["VDD"], u1["SW1"])
    gnd.tie(u1["GND1"], r1["1"])  # GND1 is the completed pin_map name for pad 8
    sig.tie(u1["GPIO2"])  # GPIO2 = completed name for pad 3
    return b


_CATALOG_FP = {
    "pads": [
        {
            "number": "1",
            "shape": "rect",
            "x": 0.0,
            "y": 0.0,
            "w": 1.0,
            "h": 1.6,
            "rot": 0,
        },
        {
            "number": "2",
            "shape": "rect",
            "x": 1.0,
            "y": 0.0,
            "w": 1.0,
            "h": 1.6,
            "rot": 0,
        },
    ],
    "pin_map": {},
    "courtyard": {"bbox": [-0.5, -0.8, 1.5, 0.8]},
    "centroid": {"x": 0.5, "y": 0.0},
    "holes": [],
}


def _fake_client(call: Callable[..., str]) -> Any:
    """A stand-in ``precis_client`` module — ``Any`` so the injected
    ``.call`` needs no ``type: ignore``."""
    client = cast(Any, types.ModuleType("precis_client"))
    client.call = call
    return client


def _apply_batch(store: Store, batch: dict[str, Any]) -> Any:
    ref, _created, _counts = store.pcb_apply(
        slug=str(batch.get("slug") or "rows-parity"),
        title="rows-parity",
        components=[dict(c) for c in batch.get("components") or []],
        nets=[dict(n) for n in batch.get("nets") or []],
        connections=[dict(k) for k in batch.get("connections") or []],
        measures=[dict(m) for m in batch.get("measures") or []],
        features=[dict(f) for f in batch.get("features") or []],
        footprints=[dict(f) for f in batch.get("footprints") or []],
        meta=dict(batch.get("meta") or {}),
    )
    roles = batch.get("roles") or {}
    if roles:
        store.pcb_upsert_roles(
            ref.id,
            [
                {
                    "name": name,
                    "voltage_v": r.get("voltage"),
                    **({"fanout": r["fanout"]} if "fanout" in r else {}),
                }
                for name, r in roles.items()
            ],
        )
    if isinstance(batch.get("net_classes"), dict) and batch["net_classes"]:
        store.pcb_upsert_net_classes(ref.id, batch["net_classes"])
    return ref


def test_pad_pin_alias_normalizes_to_number() -> None:
    by_pin = pcb_rows.normalize_pad(
        {"pin": "7", "shape": "rect", "x": 0, "y": 0, "w": 1}
    )
    by_num = pcb_rows.normalize_pad(
        {"number": "7", "shape": "rect", "x": 0, "y": 0, "w": 1}
    )
    assert by_pin == by_num
    assert by_pin["number"] == "7" and "pin" not in by_pin


def test_polygon_pad_keeps_explicit_origin_for_its_drill() -> None:
    """An asymmetric copper bbox is not the plated hole's origin."""
    pad = pcb_rows.normalize_pad(
        {
            "pin": "1",
            "shape": "polygon",
            "x": 0.0,
            "y": 0.0,
            "poly": [[-0.3, -0.5], [1.3, -0.5], [1.3, 0.5], [-0.3, 0.2]],
            "drill": 0.6,
        }
    )
    assert (pad["x"], pad["y"]) == (0.0, 0.0)
    assert (pad["w"], pad["h"]) == (1.6, 1.0)
    assert pcb_rows.normalize_pad(pad) == pad


def test_polygon_pad_without_origin_uses_bbox_centre() -> None:
    pad = pcb_rows.normalize_pad(
        {"pin": "1", "shape": "polygon", "poly": [[0, 0], [2, 0], [0, 1]]}
    )
    assert (pad["x"], pad["y"], pad["w"], pad["h"]) == (1.0, 0.5, 2.0, 1.0)


def test_undrilled_polygon_keeps_its_existing_routing_representative() -> None:
    pad = pcb_rows.normalize_pad(
        {
            "pin": "1",
            "shape": "polygon",
            "x": 2.0,
            "y": 0.0,
            "poly": [[0, 0], [2, 0], [2, 1], [0, 1]],
        }
    )
    assert (pad["x"], pad["y"]) == (1.0, 0.5)
    assert pad["poly"] == [[0, 0], [2, 0], [2, 1], [0, 1]]


def test_pad_drill_offset_survives_authoring() -> None:
    pad = pcb_rows.normalize_pad(
        {
            "pin": "1",
            "shape": "rect",
            "x": 0,
            "y": 0,
            "w": 2,
            "drill": 0.6,
            "drill_offset": {"x": 0.254, "y": -0.127},
        }
    )
    assert pad["drill_offset"] == {"x": 0.254, "y": -0.127}
    assert pcb_rows.normalize_pad(pad) == pad


@pytest.mark.parametrize(
    "offset",
    [{"x": 0}, {"x": float("nan"), "y": 0}, {"x": 0, "y": float("inf")}, [0, 0]],
)
def test_pad_drill_offset_rejects_incomplete_or_nonfinite_coordinates(offset) -> None:
    with pytest.raises(ValueError, match="drill_offset"):
        pcb_rows.normalize_pad(
            {
                "pin": "1",
                "shape": "rect",
                "x": 0,
                "y": 0,
                "w": 2,
                "drill": 0.6,
                "drill_offset": offset,
            }
        )


def test_pad_vendor_shape_spellings_map_to_canonical() -> None:
    """gr536876: a stored EasyEDA pad (``OVAL``/``ELLIPSE`` tokens) or an
    export row written before export-side normalisation re-authors —
    the vendor dialect maps onto the canonical shape vocabulary."""
    for spelling, canonical in (
        ("OVAL", "obround"),
        ("oval", "obround"),
        ("ELLIPSE", "circle"),
        ("ellipse", "circle"),
        ("RECT", "rect"),
        ("polygon", "polygon"),
    ):
        pad = {"number": "1", "shape": spelling, "x": 0.0, "y": 0.0, "w": 1.0}
        if canonical == "polygon":
            pad["poly"] = [[0, 0], [1, 0], [0, 1]]
        assert pcb_rows.normalize_pad(pad)["shape"] == canonical
    with pytest.raises(ValueError, match="shape must be one of"):
        pcb_rows.normalize_pad(
            {"number": "1", "shape": "trapezoid", "x": 0.0, "y": 0.0, "w": 1.0}
        )


def test_normalize_supply_validates_the_procurement_record() -> None:
    """gr519925: a component ``supply`` record — the consign side of
    ``Board.part(consign=…)``. consign/non-assembled need an ``mpn``; the
    optional fields are typed; an unknown mode refuses."""
    s = pcb_rows.normalize_supply(
        {
            "mode": "consign",
            "mpn": " DMT334R2S474M3DTA0 ",
            "mfr": "Murata",
            "lead_time_days": 21,
        },
        "C9",
    )
    assert s == {
        "mode": "consign",
        "mpn": "DMT334R2S474M3DTA0",
        "mfr": "Murata",
        "lead_time_days": 21,
    }
    # mode defaults to consign and then requires an mpn.
    with pytest.raises(ValueError, match="needs a non-empty string 'mpn'"):
        pcb_rows.normalize_supply({}, "C9")
    with pytest.raises(ValueError, match="mode 'bogus' is not one of"):
        pcb_rows.normalize_supply({"mode": "bogus", "mpn": "X"}, "C9")
    with pytest.raises(ValueError, match="lead_time_days"):
        pcb_rows.normalize_supply(
            {"mode": "consign", "mpn": "X", "lead_time_days": -1}, "C9"
        )


def test_export_footprint_row_is_the_authoring_document() -> None:
    """gr536876: ``export_footprint_row`` turns a stored cache row —
    vendor shape tokens, NULL ``pin_map``, unrounded vendor floats,
    ``drill: null`` — into the exact dict ``args.footprint`` accepts,
    and the output is a fixed point of ``normalize_footprint`` so
    export -> author -> export is byte-identical."""
    stored = {
        "pads": [
            {
                "number": "1",
                "shape": "OVAL",
                "x": 1.2000000000000002,
                "y": 0.0,
                "w": 1.0,
                "h": 0.5,
                "rot": 0.0,
                "layer": "F.Cu",
                "drill": None,
            },
            {
                "number": "2",
                "shape": "RECT",
                "x": 0.0,
                "y": 0.0,
                "w": 0.5,
                "h": 0.5,
                "rot": 0.0,
                "layer": "F.Cu",
                "drill": None,
            },
        ],
        "pin_map": {"2": {"name": "GND", "tags": ["gnd"]}},
        "courtyard": {"bbox": [-0.5, -0.5, 1.5, 0.5]},
        "centroid": {"x": 0.5, "y": 0.0},
        "holes": [],
        "graphics": [],
    }
    exported = pcb_rows.export_footprint_row("C1", stored)
    assert set(exported) == set(pcb_rows.EXPORT_FOOTPRINT_KEYS)
    assert exported["pads"][0]["shape"] == "obround"
    assert exported["pads"][0]["x"] == 1.2
    # pin_map is completed, never NULL: the authored entry rides through,
    # the pad it doesn't name gets the identity entry.
    assert exported["pin_map"] == {
        "1": {"name": "1", "tags": []},
        "2": {"name": "GND", "tags": ["gnd"]},
    }
    # Feeding the export back through the authoring normaliser yields
    # exactly the same document — the round-trip the MCP test asserts.
    _name, reauthored = pcb_rows.normalize_footprint({"name": "C1", **exported})
    assert {k: reauthored[k] for k in pcb_rows.EXPORT_FOOTPRINT_KEYS} == exported


def test_local_has_no_row_shaping_mirror() -> None:
    """local.py imports precis.pcb.rows and defines none of the deleted
    mirror functions (the AST check the spec asks for)."""
    tree = ast.parse((_SRC / "precis" / "pcb" / "local.py").read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        a.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for a in node.names
    }
    from_names = {
        (node.module, a.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for a in node.names
    }
    assert (
        "precis.pcb.rows" in imported
        or (
            "precis.pcb",
            "rows",
        )
        in from_names
    )
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    } | {
        t.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    }
    assert defined.isdisjoint({"_pin_facts", "_norm_pad", "_INSTANCE_PASSTHROUGH"})


def test_batch_to_graph_matches_pcb_graph(store: Store) -> None:
    """The wheel's preview and the store's truth emit identical rows."""
    b = _parity_board()
    batch = b.to_batch()
    # The catalog half of the footprint join: R1's C25804 resolves its
    # part_footprints row on the store side; the wheel gets the same row
    # handed in via footprints=.
    store.part_footprint_put("C25804", dict(_CATALOG_FP))
    batch["connections"].append({"net": "SIG", "refdes": "U1", "pin": "3"})
    batch["connections"].append({"net": "SIG2", "refdes": "U1", "pin": "GHOST"})

    ref = _apply_batch(store, batch)
    store_side = store.pcb_graph(ref.id)
    fp_row = store.part_footprint_get("C25804")
    assert fp_row is not None
    wheel_side = pcb_local.batch_to_graph(batch, footprints={"C25804": fp_row})

    assert wheel_side["instances"] == store_side["instances"]
    assert wheel_side["nets"] == store_side["nets"]
    assert wheel_side["unconnected"] == store_side["unconnected"]
    assert wheel_side["roles"] == store_side["roles"]
    assert wheel_side["board"]["stackup"] == store_side["board"]["stackup"]


def test_meta_etype_rides_meta_and_earns_no_tag(store: Store) -> None:
    """gr514460 seam review: ``etype`` is top-level only — the store
    rule (``p['etype']``, never ``meta['etype']``). An etype authored
    under ``meta`` rides meta verbatim and earns NO tag, identically on
    the store path and the wheel's ``batch_to_graph``."""
    b = pcb.Board("etype-meta")
    b.part(
        "U1",
        pins=[
            {"name": "P1", "meta": {"etype": "bidi"}},
            {"name": "P2", "etype": "bidi"},
        ],
    )
    batch = b.to_batch()
    ref = _apply_batch(store, batch)
    sides = (
        store.pcb_graph(ref.id)["unconnected"],
        pcb_local.batch_to_graph(batch)["unconnected"],
    )
    for unconnected in sides:
        pins = {(u["refdes"], u["pin"]): u for u in unconnected}
        assert "bidi" not in pins[("U1", "P1")]["tags"]
        assert pins[("U1", "P1")]["meta"]["etype"] == "bidi"
        assert pins[("U1", "P2")]["tags"] == ["bidi"]


def test_footprint_view_returns_json_row(store: Store) -> None:
    store.part_footprint_put("C1", dict(_CATALOG_FP))
    body = PartHandler(hub=Hub(store=store)).get(id="C1", view="footprint").body
    row = json.loads(body)
    assert row["lcsc"] == "C1"
    assert row["pads"] == _CATALOG_FP["pads"]
    geometry = {
        k: row[k] for k in ("pads", "pin_map", "courtyard", "centroid", "holes")
    }
    assert (
        row["sha"]
        == hashlib.sha256(
            json.dumps(geometry, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )
    assert row["part_id"] is None  # no ref minted by a read


def test_catalog_resolves_via_precis_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under a staged ``precis_client`` (``precis_access: read``),
    ``pcb.catalog`` populates the part and the manifest's parts block."""
    payload = {
        "lcsc": "C1",
        "part_id": "pn123",
        "package": "0402",
        "height_mm": 0.5,
        **_CATALOG_FP,
        "sha": "abc123",
    }
    monkeypatch.setitem(
        sys.modules,
        "precis_client",
        _fake_client(lambda *a, **kw: json.dumps(payload)),
    )
    pcb._CATALOG_READS.clear()

    b = pcb.Board("m")
    part = pcb.catalog("C1", board=b)
    assert part.resolved
    assert part.pads == _CATALOG_FP["pads"]
    assert part.part_id == "pn123"
    assert part.footprint_sha == "abc123"
    assert part.read_at is not None and part.read_at.endswith("+00:00")

    manifest = b.manifest()
    assert manifest["parts"] == [
        {
            "lcsc": "C1",
            "part_id": "pn123",
            "footprint_sha": "abc123",
            "read_at": part.read_at,
        }
    ]
    assert manifest["precis_geom"]["version"]


def test_catalog_stays_unresolved_without_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "precis_client", raising=False)
    monkeypatch.setattr(
        "importlib.import_module",
        lambda name: (_ for _ in ()).throw(ImportError(name)),
    )
    pcb._CATALOG_READS.clear()
    part = pcb.catalog("C9")
    assert not part.resolved
    assert pcb.Board("m2").manifest()["parts"] == []


def test_catalog_reads_scope_per_board(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr514460 seam re-review: one board's reads cannot leak into
    another board's manifest — a module-level ``catalog()`` read binds
    at read time to the board named by ``board=`` or the enclosing
    ``with`` block (gr515495: explicit binding, not a global last-built
    board); ``b.catalog`` binds its read outright."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}
    monkeypatch.setitem(
        sys.modules,
        "precis_client",
        _fake_client(lambda *a, **kw: json.dumps(payload)),
    )
    pcb._CATALOG_READS.clear()

    a = pcb.Board("a")
    pcb.catalog("C1", board=a)
    b = pcb.Board("b")
    pcb.catalog("C2", board=b)
    b.catalog("C3")  # bound method — binds to b

    assert pcb.Board("c").manifest()["parts"] == []
    assert [p["lcsc"] for p in a.manifest()["parts"]] == ["C1"]
    assert [p["lcsc"] for p in b.manifest()["parts"]] == ["C2", "C3"]


def test_module_catalog_binds_inside_with_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr515495: ``with b:`` is the explicit current-board context —
    reads inside bind to b, and exiting resets the binding so a stale
    board can never claim a later read."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}
    monkeypatch.setitem(
        sys.modules,
        "precis_client",
        _fake_client(lambda *a, **kw: json.dumps(payload)),
    )
    pcb._CATALOG_READS.clear()

    a = pcb.Board("a")
    with pcb.Board("b") as b:
        pcb.catalog("C1")
    # After __exit__ the binding is gone — a board-less read is pending
    # again (deprecated), not bound to the stale b.
    with pytest.warns(DeprecationWarning, match="no board"):
        pcb.catalog("C2")

    assert [p["lcsc"] for p in a.manifest()["parts"]] == ["C2"]
    assert [p["lcsc"] for p in b.manifest()["parts"]] == ["C1"]


def test_module_catalog_without_board_warns_and_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deprecation shim (gr515495): ``pcb.catalog()`` with no board=
    and no ``with`` block still lands on the next manifest — but warns."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}
    monkeypatch.setitem(
        sys.modules,
        "precis_client",
        _fake_client(lambda *a, **kw: json.dumps(payload)),
    )
    pcb._CATALOG_READS.clear()

    with pytest.warns(DeprecationWarning, match="deprecated"):
        pcb.catalog("C1")
    assert [p["lcsc"] for p in pcb.Board("a").manifest()["parts"]] == ["C1"]


def test_board_catalog_does_not_steal_a_pending_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read made before any board exists stays pending for the next
    manifest; ``b.catalog`` of the same part number does its own read
    bound to b — it must not consume the pending entry."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}
    monkeypatch.setitem(
        sys.modules,
        "precis_client",
        _fake_client(lambda *a, **kw: json.dumps(payload)),
    )
    pcb._CATALOG_READS.clear()

    with pytest.warns(DeprecationWarning):
        pcb.catalog("C1")  # no board bound — pending for the next manifest
    b = pcb.Board("b")
    b.catalog("C1")  # b's own read; the pending one survives
    assert [p["lcsc"] for p in pcb.Board("a").manifest()["parts"]] == ["C1"]
    assert [p["lcsc"] for p in b.manifest()["parts"]] == ["C1"]


def test_catalog_read_failure_records_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read is not silent — the manifest's parts entry records
    ``provenance: 'unresolved'`` plus the error."""

    def boom(*a: Any, **kw: Any) -> str:
        raise RuntimeError("prod read timed out")

    monkeypatch.setitem(sys.modules, "precis_client", _fake_client(boom))
    f = pcb.Board("f")
    part = f.catalog("C7")
    assert not part.resolved and part.error
    entry = f.manifest()["parts"][0]
    assert entry == {"lcsc": "C7", "provenance": "unresolved", "error": part.error}


def test_catalog_paged_reply_names_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    """A body cut mid-JSON by the frame cap ends in a ``more(cursor=...)``
    footer — the recorded manifest error must name paging, not read as a
    generic parse failure."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}

    def paged(*a: Any, **kw: Any) -> str:
        return json.dumps(payload)[:80] + (
            "\n\n---\n⚠️ **Truncated** — Call `more(cursor='pg2')` to fetch it."
        )

    monkeypatch.setitem(sys.modules, "precis_client", _fake_client(paged))

    b = pcb.Board("p")
    with b:
        part = pcb.catalog("C1")
    assert not part.resolved
    assert part.error == "paged response, more() not followed"
    entry = b.manifest()["parts"][0]
    assert entry["provenance"] == "unresolved"
    assert "paged" in entry["error"] and "more()" in entry["error"]


def test_catalog_footer_wrapped_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read MCP may hand back the JSON row with a ``Next:`` footer —
    the row still parses."""
    payload = {"lcsc": "C1", "part_id": "pn1", **_CATALOG_FP, "sha": "a1"}

    def wrapped(*a: Any, **kw: Any) -> str:
        return json.dumps(payload) + '\nNext: get {"path": "pcb/get", "view": "check"}'

    monkeypatch.setitem(sys.modules, "precis_client", _fake_client(wrapped))
    w = pcb.Board("w")
    part = pcb.catalog("C1", board=w)
    assert part.resolved and part.pads == _CATALOG_FP["pads"]
    assert w.manifest()["parts"][0]["lcsc"] == "C1"


def test_footprint_graphics_validate_and_reject_bad_kind() -> None:
    """gr520150: an authored ``graphics`` entry is validated like the pads
    — a kind outside the alphabet, a non-list, or missing required
    geometry all refuse instead of being stored as read-back garbage."""
    base = {
        "name": "GFX",
        "pads": [{"pin": "1", "shape": "rect", "x": 0, "y": 0, "w": 1}],
    }
    _name, data = pcb_rows.normalize_footprint(
        {
            **base,
            "graphics": [
                {
                    "kind": "polygon",
                    "layer": "F.SilkS",
                    "width_mm": 0.1,
                    "points": [[-1, -1], [1, -1], [1, 1], [-1, -1]],
                },
                {
                    "kind": "text",
                    "layer": "F.SilkS",
                    "x": 0,
                    "y": 1,
                    "text": "NO COPPER",
                    "height_mm": 1.0,
                },
                {
                    "kind": "region",
                    "layer": "F.Cu",
                    "keepout": True,
                    "points": [[0, 0], [1, 0], [1, 1]],
                },
            ],
        }
    )
    assert [g["kind"] for g in data["graphics"]] == ["polygon", "text", "region"]
    assert data["graphics"][2]["keepout"] is True
    for bad in (
        {"kind": "spline", "layer": "F.SilkS", "points": [[0, 0], [1, 1]]},
        {"kind": "polygon", "layer": "F.SilkS", "points": [[0, 0]]},
        {"kind": "text", "layer": "F.SilkS", "x": 0, "y": 0, "height_mm": 1.0},
        {"kind": "line", "layer": "", "points": [[0, 0], [1, 1]]},
        {"kind": "circle", "layer": "F.Cu", "center": [0, 0], "radius_mm": -1},
    ):
        with pytest.raises(BadInput):
            pcb_rows.normalize_footprint({**base, "graphics": [bad]})


def test_footprint_graphics_lenient_drops_bad_keeps_good() -> None:
    """gr520150 FIX: on a vendor-import path (``dropped=`` a list) one
    malformed graphic is dropped with a warning instead of rejecting the
    whole footprint — strict mode stays the default for authored input."""
    good = {
        "kind": "polyline",
        "layer": "F.SilkS",
        "width_mm": 0.1,
        "points": [[0, 0], [1, 1]],
    }
    bad = {"kind": "circle", "layer": "F.Cu", "center": [0, 0], "radius_mm": -1}
    dropped: list[str] = []
    out = pcb_rows.normalize_footprint_graphics("FP", [bad, good], dropped=dropped)
    assert [g["kind"] for g in out] == ["polyline"]
    assert len(dropped) == 1 and "radius_mm must be > 0" in dropped[0]
    # Non-graphic shape errors still refuse even in lenient mode.
    with pytest.raises(BadInput):
        pcb_rows.normalize_footprint_graphics("FP", {"not": "a list"}, dropped=[])


def test_footprint_graphics_caps_strict_raises_lenient_drops() -> None:
    """gr520150 FIX: the 500-graphics / 2000-points ceilings bind in the
    row validator too — strict mode (agent-authored input) refuses, the
    vendor-import ``dropped=`` mode drops the overflow into the list."""
    good = {
        "kind": "polyline",
        "layer": "F.SilkS",
        "width_mm": 0.1,
        "points": [[0, 0], [1, 1]],
    }
    with pytest.raises(BadInput, match="at most 500 graphics per footprint"):
        pcb_rows.normalize_footprint_graphics("FP", [good] * 501)
    dropped: list[str] = []
    out = pcb_rows.normalize_footprint_graphics("FP", [good] * 501, dropped=dropped)
    assert len(out) == 500
    assert len(dropped) == 1 and "500-per-footprint cap" in dropped[0]
    huge = {**good, "points": [[0, i] for i in range(2001)]}
    with pytest.raises(BadInput, match="the cap is 2000"):
        pcb_rows.normalize_footprint_graphics("FP", [huge])
    dropped = []
    assert pcb_rows.normalize_footprint_graphics("FP", [huge], dropped=dropped) == []
    assert "cap is 2000" in dropped[0]
