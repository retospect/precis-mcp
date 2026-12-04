"""put(kind='paper') stub-mint adapter — DB-free mapping tests.

``PaperHandler.put`` is a thin adapter that folds the ``doi=`` / ``arxiv=``
conveniences into the canonical ``identifier=`` form and delegates to
:meth:`PaperHandler.acquire`. These tests pin that mapping without a
database by stubbing ``acquire`` and asserting what it receives. The
end-to-end mint (S2 enrich → ``upsert_stub_paper`` → fetch_oa) is
covered by the DB-backed ``test_acquire.py`` / ``test_stubs.py``.
"""

from __future__ import annotations

import sys
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers import paper as paper_mod
from precis.handlers.paper import PaperHandler
from precis.response import Response


def _handler() -> PaperHandler:
    # __init__ only needs a non-None store + an embedder attribute.
    hub = SimpleNamespace(store=object(), embedder=None)
    return PaperHandler(hub=cast(Hub, hub))


def _capturing_handler() -> tuple[PaperHandler, dict]:
    h = _handler()
    captured: dict = {}

    def fake_acquire(**kw: object) -> Response:
        captured.update(kw)
        return Response(body="ok")

    h.acquire = fake_acquire  # type: ignore[method-assign]
    return h, captured


def test_put_maps_doi_to_identifier() -> None:
    h, cap = _capturing_handler()
    h.put(doi="10.1038/nature10352", title="X", year=2012)
    assert cap["identifier"] == "doi:10.1038/nature10352"
    assert cap["title"] == "X"
    assert cap["year"] == 2012


def test_put_maps_arxiv_to_identifier() -> None:
    h, cap = _capturing_handler()
    h.put(arxiv="2401.00001")
    assert cap["identifier"] == "arxiv:2401.00001"


def test_put_identifier_passthrough() -> None:
    h, cap = _capturing_handler()
    h.put(identifier="s2:abc123")
    assert cap["identifier"] == "s2:abc123"


def test_put_identifier_wins_over_doi() -> None:
    # An explicit identifier= takes precedence over the doi= convenience.
    h, cap = _capturing_handler()
    h.put(identifier="arxiv:2401.00001", doi="10.1/x")
    assert cap["identifier"] == "arxiv:2401.00001"


def test_put_title_only_backlog_stub() -> None:
    h, cap = _capturing_handler()
    h.put(title="Some niche paper")
    assert cap["identifier"] is None
    assert cap["title"] == "Some niche paper"


def test_put_requires_an_identifier_or_title() -> None:
    h = _handler()
    with pytest.raises(BadInput):
        h.put()
    with pytest.raises(BadInput):
        h.put(doi="   ", title="   ")


def test_put_args_carries_acquire_knobs() -> None:
    """gr483930/gr484234: ``args={'doi': …, 'verify': False}`` is the
    spelling the slim schema pushes — the handler must consume it, not
    drop it (the ARGS_KEYS gate already accepts these names)."""
    h, cap = _capturing_handler()
    h.put(args={"doi": "10.1038/nature10352", "verify": False})
    assert cap["identifier"] == "doi:10.1038/nature10352"
    assert cap["verify"] is False


def test_put_doi_without_pdf_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr740076: a DOI resolved by S2 and the registry works on core installs."""
    doi = "10.1038/nature10352"
    record = {"title": "Graphene transport measurements", "year": 2011, "doi": doi}
    monkeypatch.setattr(
        paper_mod, "_lookup_acquire_metadata", lambda *_: {**record, "s2_id": "abc123"}
    )
    monkeypatch.setattr(paper_mod, "_lookup_doi_registry", lambda _: record)
    monkeypatch.setitem(sys.modules, "precis.ingest.verify_metadata", None)
    store = MagicMock()
    conn = MagicMock()
    # acquire now title-folds a resolved stub into a held twin (gr784146);
    # a None first row means "not a PDF-less stub" → no fold.
    conn.execute.return_value.fetchone.return_value = None
    store.tx.return_value = nullcontext(conn)
    store.find_ref_by_identifier.return_value = None
    store.upsert_stub_paper.return_value = (42, True)
    store.pin_stub_for_fetch.return_value = True
    hub = cast(Hub, SimpleNamespace(store=store, embedder=None))

    response = PaperHandler(hub=hub).put(args={"doi": doi})

    assert "minted stub paper id=pa42" in response.body
    assert store.upsert_stub_paper.call_args.kwargs["identifiers"] == [
        ("doi", doi),
        ("s2", "abc123"),
    ]
    store.pin_stub_for_fetch.assert_called_once()


def test_put_args_verify_string_false() -> None:
    """``args=`` values can arrive JSON-stringified from non-slim
    profiles; 'false' must not read truthy into ``verify``."""
    h, cap = _capturing_handler()
    h.put(args={"doi": "10.1/x", "verify": "false"})
    assert cap["verify"] is False


def test_put_args_identifier_passthrough() -> None:
    h, cap = _capturing_handler()
    h.put(args={"identifier": "arxiv:2401.00001", "title": "T"})
    assert cap["identifier"] == "arxiv:2401.00001"
    assert cap["title"] == "T"


def test_put_args_keys_cover_acquire_knobs() -> None:
    """The dispatch extras gate must accept every knob acquire's own
    error hints name — ``verify``/``title`` being the historic miss."""
    keys = PaperHandler.ARGS_KEYS["put"]
    for name in ("identifier", "doi", "arxiv", "title", "verify", "citation"):
        assert name in keys


def test_put_forwards_tags_to_acquire() -> None:
    """gr492998: put(kind=paper, doi=..., tags=[...]) reaches acquire."""
    h, cap = _capturing_handler()
    h.put(doi="10.1038/nature10352", tags=["reading-list"], args={"verify": False})
    assert cap["tags"] == ["reading-list"]


@pytest.mark.parametrize("in_args", [False, True])
def test_put_forwards_authors_to_acquire(in_args: bool) -> None:
    h, cap = _capturing_handler()
    authors: list[str | dict[str, Any]] = [
        "Doe, Jane",
        {"given": "John", "family": "Smith"},
    ]
    if in_args:
        h.put(title="A book", args={"authors": authors})
    else:
        h.put(title="A book", authors=authors)
    assert cap["authors"] == authors
    assert "authors" in PaperHandler.ARGS_KEYS["put"]


@pytest.mark.parametrize("authors", [[], "", [""], [None], {"name": "Jane Doe"}])
def test_put_rejects_unusable_authors_before_acquire(authors: object) -> None:
    h, cap = _capturing_handler()
    with pytest.raises(BadInput, match="no usable author names") as caught:
        h.put(title="A book", args={"authors": authors})
    assert 'create {"path": "paper/put"' in str(caught.value.next)
    assert cap == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"text": "a note"},
        {"mode": "fetch-si"},
        {"record_type": "software"},
        {"args": {"pdf_url": "unused"}},
        {"args": {"pdf_upload_link": True}},
        {"args": {"pdf_upload": "unused"}},
        {"args": {"restore": {}}},
        {"args": {"restore_abort": True}},
    ],
)
def test_put_other_doors_refuse_authors(kwargs: dict) -> None:
    h, cap = _capturing_handler()
    with pytest.raises(BadInput, match="authors") as caught:
        h.put(id="pa1", authors=["Doe, Jane"], **kwargs)
    assert caught.value.next
    assert cap == {}
