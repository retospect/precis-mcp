"""``/drive?q=<identifier>`` jumps straight to the item (gr462129).

An exact universal handle (``pa5``, ``fi12``), a retired handle with a live
successor, a whole DOI, or a unique DOI prefix 302s to the item page the web
UI already uses for that kind, before any chunk search. An ambiguous DOI
prefix, an unknown handle/DOI, or anything else falls through to the normal
200 search page. Real-PG, like ``test_drive_sql.py`` (the FakeStore doesn't
parse SQL, so the DOI-prefix lookup needs the live ``store``).
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.store import ChunkInsert
from precis.utils import handle_registry
from precis_web.app import create_app
from precis_web.config import WebConfig
from precis_web.ref_urls import ref_url


@pytest.fixture
def drive_client(runtime_with_store: Any, tmp_path: Any) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def _paper(store: Any, slug: str, doi: str | None = None) -> int:
    ref = store.insert_ref(kind="paper", slug=slug, title=f"paper {slug}", meta={})
    if doi is not None:
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO ref_identifiers (ref_id, id_kind, id_value) "
                "VALUES (%s, 'doi', %s)",
                (ref.id, doi),
            )
            conn.commit()
    return int(ref.id)


def _handle(kind: str, ref_id: int) -> str:
    return handle_registry.format_handle(kind, ref_id)


def _assert_redirect(resp: Any, kind: str, ref_id: int) -> None:
    assert resp.status_code == 302, f"expected 302, got {resp.status_code}"
    assert resp.headers["location"] == ref_url(kind, ref_id)


def _assert_search_page(resp: Any) -> None:
    assert resp.status_code == 200
    assert "location" not in resp.headers


def test_paper_handle_redirects(store: Any, drive_client: TestClient) -> None:
    pid = _paper(store, "alpha2024")
    resp = drive_client.get(
        "/drive", params={"q": _handle("paper", pid)}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", pid)


def test_non_paper_handle_redirects(store: Any, drive_client: TestClient) -> None:
    ref = store.insert_ref(kind="finding", slug=None, title="a finding", meta={})
    resp = drive_client.get(
        "/drive", params={"q": _handle("finding", ref.id)}, follow_redirects=False
    )
    _assert_redirect(resp, "finding", ref.id)


def test_handle_with_surrounding_whitespace_redirects(
    store: Any, drive_client: TestClient
) -> None:
    pid = _paper(store, "padded2024")
    resp = drive_client.get(
        "/drive", params={"q": f"  {_handle('paper', pid)} \t"}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", pid)


def test_other_query_params_do_not_block_redirect(
    store: Any, drive_client: TestClient
) -> None:
    pid = _paper(store, "facets2024")
    resp = drive_client.get(
        "/drive",
        params={
            "q": _handle("paper", pid),
            "k": "paper",
            "paper_chunks": "both",
            "state": "all",
            "folder": "*",
        },
        follow_redirects=False,
    )
    _assert_redirect(resp, "paper", pid)


def test_unknown_handle_falls_through_to_search(drive_client: TestClient) -> None:
    resp = drive_client.get(
        "/drive", params={"q": "pa99999999"}, follow_redirects=False
    )
    _assert_search_page(resp)


def test_retired_handle_redirects_to_live_successor(
    store: Any, drive_client: TestClient
) -> None:
    old = _paper(store, "dup-old2024")
    live = _paper(store, "dup-live2024")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET retired_at = now(), "
            "meta = meta || jsonb_build_object('superseded_by', %s::text) "
            "WHERE ref_id = %s",
            (live, old),
        )
        conn.commit()
    resp = drive_client.get(
        "/drive", params={"q": _handle("paper", old)}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", live)


def _chunk(store: Any, kind: str, slug: str, text: str) -> tuple[int, int]:
    ref = store.insert_ref(kind=kind, slug=slug, title=f"{kind} {slug}", meta={})
    rows = store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text=text)])
    return int(ref.id), int(rows[0].id)


def test_draft_chunk_handle_redirects_through_c_resolver(
    store: Any, drive_client: TestClient
) -> None:
    """gr517806: ``/drive?q=dc<N>`` bounces through ``/c/<handle>`` — the
    one resolver that lands every chunk kind in its reader at the chunk
    (a draft chunk → ``/smartdraft/<slug>?focus=dc<N>``)."""
    _, cid = _chunk(store, "draft", "deepd1", "anchored paragraph")
    resp = drive_client.get("/drive", params={"q": f"dc{cid}"}, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == f"/c/dc{cid}"
    land = drive_client.get(f"/c/dc{cid}", follow_redirects=False)
    assert land.status_code == 303
    assert land.headers["location"] == f"/smartdraft/deepd1?focus=dc{cid}"


def test_paper_chunk_handle_redirects_through_c_resolver(
    store: Any, drive_client: TestClient
) -> None:
    """The same for a non-draft chunk code (``pc<N>``) — generalised over
    every chunk prefix the registry knows, not only ``dc``."""
    _, cid = _chunk(store, "paper", "deepp1", "quoted passage")
    resp = drive_client.get("/drive", params={"q": f"pc{cid}"}, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == f"/c/pc{cid}"


def test_unknown_chunk_handle_falls_through_to_search(
    drive_client: TestClient,
) -> None:
    resp = drive_client.get(
        "/drive", params={"q": "dc99999999"}, follow_redirects=False
    )
    _assert_search_page(resp)


def test_whole_doi_redirects(store: Any, drive_client: TestClient) -> None:
    pid = _paper(store, "whole2023", doi="10.1021/acscatal.3c01963")
    resp = drive_client.get(
        "/drive", params={"q": "10.1021/acscatal.3c01963"}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", pid)


def test_doi_org_url_redirects(store: Any, drive_client: TestClient) -> None:
    """A pasted ``https://doi.org/<doi>`` unwraps to the DOI and resolves
    to the paper — the form an operator actually copies from a browser
    address bar (gr537783)."""
    pid = _paper(store, "urlpaste2023", doi="10.1038/41284")
    resp = drive_client.get(
        "/drive",
        params={"q": "https://doi.org/10.1038/41284"},
        follow_redirects=False,
    )
    _assert_redirect(resp, "paper", pid)


def test_cite_key_redirects(store: Any, drive_client: TestClient) -> None:
    """A bare cite_key (``krishnan97`` — the slug the operator cites by)
    resolves straight to the paper, no chunk search (gr537783)."""
    pid = _paper(store, "krishnan97")
    resp = drive_client.get(
        "/drive", params={"q": "krishnan97"}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", pid)


def test_unique_doi_prefix_redirects(store: Any, drive_client: TestClient) -> None:
    pid = _paper(store, "prefix2023", doi="10.1021/acscatal.3c01963")
    _paper(store, "other2023", doi="10.1038/nature12345")
    resp = drive_client.get(
        "/drive", params={"q": "10.1021/acscatal.3c0196"}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", pid)


def test_ambiguous_doi_prefix_is_not_a_redirect(
    store: Any, drive_client: TestClient
) -> None:
    _paper(store, "twin-a2023", doi="10.1021/acscatal.3c01963")
    _paper(store, "twin-b2023", doi="10.1021/acscatal.3c01964")
    resp = drive_client.get(
        "/drive", params={"q": "10.1021/acscatal.3c0196"}, follow_redirects=False
    )
    _assert_search_page(resp)
    # The matching papers are listed first, though no chunk matches the DOI.
    assert "paper twin-a2023" in resp.text
    assert "paper twin-b2023" in resp.text
    # A prefix with live candidates is not a "new paper" — no acquire panel.
    assert 'action="/drive/acquire"' not in resp.text


def test_unknown_doi_shows_acquire_panel(store: Any, drive_client: TestClient) -> None:
    """gr540807: a DOI matching nothing falls through to the search page
    but names a paper the corpus has never seen — the page offers the
    acquire door (POST /drive/acquire) instead of a bare "not found"."""
    _paper(store, "known2023", doi="10.1021/acscatal.3c01963")
    resp = drive_client.get(
        "/drive", params={"q": "10.9999/does.not.exist"}, follow_redirects=False
    )
    _assert_search_page(resp)
    assert "not ingested" in resp.text
    assert 'action="/drive/acquire"' in resp.text
    assert 'name="doi" value="10.9999/does.not.exist"' in resp.text


def test_unknown_doi_org_url_shows_acquire_panel(
    store: Any, drive_client: TestClient
) -> None:
    """The same panel for the pasted ``https://doi.org/<doi>`` form —
    the resolver unwraps it, so the form posts the bare DOI."""
    resp = drive_client.get(
        "/drive",
        params={"q": "https://doi.org/10.9999/does.not.exist"},
        follow_redirects=False,
    )
    _assert_search_page(resp)
    assert 'action="/drive/acquire"' in resp.text
    assert 'name="doi" value="10.9999/does.not.exist"' in resp.text


def test_acquire_route_mints_stub(
    store: Any, drive_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel's form dispatches the existing stub-mint door
    (``put(kind='paper', identifier='doi:…')``). The S2/registry
    lookups are patched out — same offline stub test_acquire.py uses."""
    from precis.handlers import paper as paper_mod

    monkeypatch.setattr(
        paper_mod, "_lookup_acquire_metadata", lambda *_: {"_resolved": True}
    )
    monkeypatch.setattr(paper_mod, "_lookup_doi_registry", lambda *_: None)
    resp = drive_client.post(
        "/drive/acquire",
        data={"doi": "10.9999/brand.new", "back": "/drive?q=10.9999/brand.new"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/drive?q=10.9999/brand.new"
    ref_id = store.find_ref_by_identifier("doi", "10.9999/brand.new", kind="paper")
    assert ref_id is not None
    # …and the DOI now resolves: the same search 302s to the minted stub.
    resp = drive_client.get(
        "/drive", params={"q": "10.9999/brand.new"}, follow_redirects=False
    )
    _assert_redirect(resp, "paper", ref_id)
