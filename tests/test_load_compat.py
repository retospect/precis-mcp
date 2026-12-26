"""10.x compatibility while the portal and host roll independently."""

from __future__ import annotations

from importlib.metadata import distribution
from types import SimpleNamespace

import pytest

from precis.load import availability, kimi


def test_standalone_load_does_not_mount_over_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.load.plugin import Load
    from precis.load.view import PgLoadSource
    from precis.mcpd.kinds import all_kinds

    groups = {entry.group for entry in distribution("precis-load").entry_points}
    assert groups.isdisjoint({"mcp_dispatch.plugins", "mcp_dispatch.web"})
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "")
    assert all_kinds()["load"] is Load
    store = object()
    source = Load()._source(SimpleNamespace(store=store), live=False)
    assert isinstance(source, PgLoadSource) and source.store is store
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "load:operator")
    assert "load" not in all_kinds()


def test_vendor_and_decision_types_remain_importable() -> None:
    assert availability.URGENCY_BAND == 0.30
    assert availability.URGENCY_DAMPING == 0.25
    for name in ("Admission", "Freshness"):
        assert hasattr(availability, name)
    for name in ("ApiFetcher", "PtyRunner"):
        assert hasattr(kimi, name)


def test_web_keeps_the_store_first_helpers_and_exactly_one_service() -> None:
    pytest.importorskip("mcp_dispatch_web")
    from precis.web import load

    for name in [
        "_CADENCE_SHORT",
        "_PAGE_CSS",
        "_POOL_FILTERS",
        "_VALID_GROUPS",
        "_VENDOR_CHOICES",
        "_bar_numbers_for_row",
        "_e",
        "_fmt_fresh_compact",
        "_fmt_num",
        "_fmt_reset_compact",
        "_href",
        "_render_bar",
        "_render_footer",
        "_render_model_cell",
        "_render_offerings_table",
        "_render_pills",
        "_render_raw_pools",
        "_render_status_badge",
        "_selection",
        "_normalize_params",
        "_interpret_query",
        "_row_matches",
    ]:
        assert hasattr(load, name), name
    data = load._collect_filtered(
        None, billing="all", sort="pick", groups=None, excluded=(), text_tokens=()
    )
    assert data.availability.overlay_error
    app = load.build_web_app(store=None)
    assert app.check() == []
    assert [s.prefix for s in app.services] == ["/load"]
    assert app.services[0].scopes == frozenset({"load:read"})
