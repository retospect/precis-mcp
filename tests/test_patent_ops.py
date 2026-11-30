"""Tests for the ``OpsClient`` shim — upstream-error mapping.

gr648500: on the *search* endpoint EPO OPS answers a zero-hit query
with HTTP 404 (its server-side error name is literally
``OpsNotFound``). That is a result, not a failure — ``search()``
must return an empty ``OpsSearchResponse`` so callers see a real
no-match answer instead of an infra-looking ``Upstream`` error.
Document endpoints keep ``OpsNotFound`` (a 404 there genuinely
means "no such patent").

No network: a stub inner client stands in for ``epo_ops.Client``.
"""

from __future__ import annotations

import dbm
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from precis.patent.ops import (
    OpsAuthError,
    OpsClient,
    OpsClientMissing,
    OpsError,
    OpsHttpError,
    OpsLocalStorageError,
    OpsNotFound,
    OpsQuotaError,
)
from precis.patent.xml import parse_search_response


class _StubInner:
    """Stands in for ``epo_ops.Client`` — canned raise/response."""

    def __init__(
        self, *, exc: Exception | None = None, content: bytes = b"<x/>"
    ) -> None:
        self.exc = exc
        self.content = content

    def published_data_search(self, **_kwargs: Any) -> Any:
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(content=self.content)


def _ops(*, exc: Exception | None = None, content: bytes = b"<x/>") -> OpsClient:
    client = OpsClient(key="k", secret="s")
    client._inner = _StubInner(exc=exc, content=content)
    return client


def _http_error(status: int) -> requests.HTTPError:
    """A ``requests.HTTPError`` the way ``raise_for_status()`` builds it:
    the status lives on ``.response``, not on the exception itself."""
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} Client Error", response=response)


def test_readonly_throttle_history_is_local_storage_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    ops = OpsClient(key="k", secret="s")
    client = ops._client()
    history = client.middlewares[1].history
    root = tmp_path / "precis" / "patent-ops"
    assert Path(history.db_path) == root / "throttle_history.db"
    assert history.delay_for("retrieval") == 0
    history.db.execute("PRAGMA query_only = ON")

    def published_data(**_kwargs: Any) -> None:
        history.delay_for("retrieval")

    monkeypatch.setattr(client, "published_data", published_data)
    try:
        with pytest.raises(
            OpsLocalStorageError, match="local patent OPS throttle history"
        ):
            ops.biblio("us7480842b1")
    finally:
        history.db.close()


def test_readonly_response_cache_is_local_storage_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dogpile ``cache.dbm`` failure at request time is local too.

    The backend re-opens the dbm file on every get/set, so a cache
    that loses access after ``_client()`` init raises
    OSError/``dbm.error`` *inside* the OPS call — it must map to
    ``OpsLocalStorageError``, not generic ``OpsError`` (gr814614).
    """
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    ops = OpsClient(key="k", secret="s")
    client = ops._client()
    region = client.middlewares[0].region
    region.backend.filename = str(tmp_path / "gone" / "cache.dbm")

    def published_data(**_kwargs: Any) -> None:
        region.get("epo-ops-k")

    monkeypatch.setattr(client, "published_data", published_data)
    with pytest.raises(OpsLocalStorageError, match="local patent OPS cache"):
        ops.biblio("us7480842b1")


class TestSearchZeroHit404:
    """A 404 on ``published-data/search`` is OPS's zero-hits answer."""

    def test_404_returns_empty_response(self) -> None:
        ops = _ops(exc=_http_error(404))
        r = ops.search('cpc="B01J27/24"')
        assert r.xml == b""
        assert r.bytes_out == 0
        # …and the empty body parses as a clean no-hit result.
        assert parse_search_response(r.xml) == ([], 0)

    def test_404_body_sniff_without_status(self) -> None:
        # Exceptions that only *say* "not found" (no response
        # attached) hit the same mapping.
        ops = _ops(exc=Exception("OpsNotFound: no results"))
        r = ops.search("ti=test")
        assert r.xml == b""

    def test_non_404_still_raises(self) -> None:
        with pytest.raises(OpsHttpError):
            _ops(exc=_http_error(500)).search("ti=test")
        with pytest.raises(OpsAuthError):
            _ops(exc=_http_error(401)).search("ti=test")


class TestWrapExc:
    """``_wrap_exc`` — status extraction + error-class mapping."""

    def test_status_comes_from_response(self) -> None:
        # ``requests.HTTPError`` has no ``.status_code``; the code
        # lives on ``.response.status_code``.
        assert isinstance(OpsClient._wrap_exc(_http_error(404)), OpsNotFound)
        err = OpsClient._wrap_exc(_http_error(503))
        assert isinstance(err, OpsHttpError)
        assert err.status == 503

    def test_quota_exception_names_map(self) -> None:
        # Upstream's quota exceptions are HTTPError subclasses whose
        # message carries no "throttl" marker — the class name is the
        # signal (``IndividualQuotaPerHourExceeded`` et al.).
        class IndividualQuotaPerHourExceeded(requests.HTTPError):
            pass

        err = IndividualQuotaPerHourExceeded(
            "403 Client Error: Forbidden", response=requests.Response()
        )
        assert err.response is not None
        err.response.status_code = 403
        assert isinstance(OpsClient._wrap_exc(err), OpsQuotaError)

    def test_plain_403_is_http_error_not_quota(self) -> None:
        err = OpsClient._wrap_exc(_http_error(403))
        assert isinstance(err, OpsHttpError)
        assert err.status == 403

    @pytest.mark.parametrize(
        "exc",
        [
            PermissionError("cache.dbm is read-only"),
            dbm.error[0]("cache.dbm is read-only"),
            sqlite3.OperationalError("attempt to write a readonly database"),
        ],
    )
    def test_local_storage_errors_map(self, exc: Exception) -> None:
        # The same read-only-local-file faults the ``_client()`` init
        # guards against can surface at request time — the dogpile
        # backend re-opens ``cache.dbm`` on every get/set (gr814614).
        err = OpsClient._wrap_exc(exc)
        assert isinstance(err, OpsLocalStorageError)

    def test_untyped_exception_is_ops_error(self) -> None:
        assert isinstance(OpsClient._wrap_exc(Exception("boom")), OpsError)


class TestClientMissing:
    """An unimportable ``epo_ops`` raises its own class (gr746659), so
    callers tell it from an unclassified upstream error by type."""

    @pytest.fixture(autouse=True)
    def _no_epo_ops(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # ``None`` in ``sys.modules`` makes the import raise ImportError.
        monkeypatch.setitem(sys.modules, "epo_ops", None)
        monkeypatch.setitem(sys.modules, "epo_ops.models", None)

    def test_search_raises_client_missing(self) -> None:
        with pytest.raises(OpsClientMissing):
            OpsClient(key="k", secret="s").search("ti=test")

    def test_document_endpoint_raises_client_missing(self) -> None:
        with pytest.raises(OpsClientMissing):
            OpsClient(key="k", secret="s").biblio("ep1234567b1")
