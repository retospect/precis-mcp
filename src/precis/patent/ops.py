"""Thin shim around `python-epo-ops-client` for the ``patent`` kind.

Why a shim:

* ``epo_ops`` is an optional dependency. The shim's import-side is
  intentionally lazy so ``import precis.handlers.patent`` works even
  when the package isn't installed; the registry hides the kind in
  that case before any client method is called.
* The handler needs a small, testable surface (four methods); the
  upstream library exposes a much wider one. Wrapping it gives us a
  ``Protocol`` to mock in unit tests without spinning up a fake HTTP
  server.

Public surface:

    OpsClient(key, secret, *, user_agent=None)
        .biblio(docdb)        -> bytes (XML)
        .description(docdb)   -> bytes (XML)
        .claims(docdb)        -> bytes (XML)
        .search(cql, *, range=...) -> bytes (XML)

All methods return raw XML bytes — ST.36 / SMI XML for the document
endpoints, OPS search response XML for the search endpoint. Parsing
lives in ``_patent_xml.py``.

Errors:
    OpsClientMissing — ``epo_ops`` cannot be imported; its own class so
                     callers tell it apart by type, not message text.
    OpsLocalStorageError — the local middleware cache or throttle
                     history is unavailable (unwritable Precis cache
                     dir); a local fault, not an OPS one (gr814614).
    OpsAuthError   — bad/expired credentials.
    OpsHttpError   — any other non-2xx, with status + body preview.
    OpsQuotaError  — fair-use quota exceeded (X-Throttling-Control).
    OpsNotFound    — document endpoints only: the patent doesn't exist.
                     On the *search* endpoint OPS answers a zero-hit
                     query with HTTP 404 too (its upstream error name
                     is literally ``OpsNotFound``), so ``search()``
                     maps a 404 to an empty ``OpsSearchResponse``
                     rather than raising (gr648500).

The live integration test (``PRECIS_PATENT_TEST_LIVE=1``) hits real
OPS; unit tests use a ``FakeOpsClient`` from this module.
"""

from __future__ import annotations

import dbm
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol

import requests

from precis.config import cache_root

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class OpsError(Exception):
    """Base class for OPS-shim errors."""


class OpsClientMissing(OpsError):
    """``python-epo-ops-client`` cannot be imported (broken venv)."""


class OpsLocalStorageError(OpsError):
    """The local middleware cache or throttle history is unavailable."""


class OpsAuthError(OpsError):
    """Bad/expired EPO_OPS credentials."""


class OpsQuotaError(OpsError):
    """OPS reports fair-use quota exceeded (HTTP 403 with throttling)."""


class OpsHttpError(OpsError):
    """Any other OPS HTTP failure."""

    def __init__(self, status: int, body_preview: str) -> None:
        super().__init__(f"OPS HTTP {status}: {body_preview[:200]}")
        self.status = status
        self.body_preview = body_preview


class OpsNotFound(OpsError):
    """OPS returned 404 — the patent doesn't exist (or isn't published)."""


#: Exceptions the middlewares' local storage raises when the Precis
#: cache dir is unwritable: dogpile's ``cache.dbm`` (``dbm.error`` is a
#: tuple of every backend's error class, all OSError-flavoured) and the
#: throttler's SQLite history.
_LOCAL_STORAGE_EXC = dbm.error + (sqlite3.Error,)


# ---------------------------------------------------------------------------
# Result type for search()
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OpsSearchResponse:
    """Search response — raw XML + cheap byte count for fair-use accounting."""

    xml: bytes
    bytes_out: int  # response size for $WEEK quota tracking


# ---------------------------------------------------------------------------
# Protocol — what the handler depends on
# ---------------------------------------------------------------------------


class OpsClientProto(Protocol):
    """Subset of the live OPS client used by the handler.

    Tests pass an instance of ``FakeOpsClient`` (below) implementing
    the same shape. Live code constructs ``OpsClient`` (also below)
    which wraps ``python-epo-ops-client``.
    """

    def biblio(self, docdb: str) -> bytes: ...

    def description(self, docdb: str) -> bytes: ...

    def claims(self, docdb: str) -> bytes: ...

    def search(
        self, cql: str, *, range_start: int = 1, range_end: int = 25
    ) -> OpsSearchResponse: ...


# ---------------------------------------------------------------------------
# Live client — lazy import of the upstream library
# ---------------------------------------------------------------------------


class OpsClient:
    """Real client. Lazy-imports ``epo_ops`` on first use.

    The constructor doesn't talk to OPS — that happens on first
    method call (the upstream ``Client`` is also lazy on its own
    OAuth dance).
    """

    def __init__(
        self,
        key: str,
        secret: str,
        *,
        user_agent: str | None = None,
    ) -> None:
        if not key or not secret:
            raise OpsAuthError(
                "EPO_OPS_CLIENT_KEY and EPO_OPS_CLIENT_SECRET must be set"
            )
        self._key = key
        self._secret = secret
        self._user_agent = user_agent or "precis-mcp/6.0 (patent kind)"
        self._inner: Any | None = None

    # -- lazy bootstrap -------------------------------------------------

    def _client(self) -> Any:
        if self._inner is not None:
            return self._inner
        try:
            import epo_ops
            from dogpile.cache import make_region
            from epo_ops.middlewares.cache.dogpile.dogpile import DEFAULT_TIMEOUT
            from epo_ops.middlewares.throttle.storages import SQLite
        except ImportError as e:
            raise OpsClientMissing(
                "python-epo-ops-client is not installed (core dep — broken "
                "venv?); reinstall with `pip install --force-reinstall "
                "precis-mcp`"
            ) from e

        try:
            root = cache_root("patent-ops")
            root.mkdir(parents=True, exist_ok=True)
            region = make_region().configure(
                "dogpile.cache.dbm",
                expiration_time=DEFAULT_TIMEOUT,
                arguments={"filename": str(root / "cache.dbm")},
            )
            self._inner = epo_ops.Client(
                key=self._key,
                secret=self._secret,
                accept_type="xml",
                middlewares=[
                    epo_ops.middlewares.Dogpile(region=region),
                    epo_ops.middlewares.Throttler(
                        history_storage=SQLite(
                            db_path=str(root / "throttle_history.db")
                        )
                    ),
                ],
            )
        except _LOCAL_STORAGE_EXC as e:
            raise OpsLocalStorageError("local patent OPS cache is unavailable") from e
        return self._inner

    # -- public methods -------------------------------------------------

    def biblio(self, docdb: str) -> bytes:
        return self._published_data(docdb, endpoint="biblio")

    def description(self, docdb: str) -> bytes:
        return self._published_data(docdb, endpoint="description")

    def claims(self, docdb: str) -> bytes:
        return self._published_data(docdb, endpoint="claims")

    def search(
        self,
        cql: str,
        *,
        range_start: int = 1,
        range_end: int = 25,
    ) -> OpsSearchResponse:
        # ``self._client()`` is responsible for surfacing a missing
        # ``epo_ops`` package (it lazy-imports the top-level module).
        # ``search`` itself doesn't need anything from ``epo_ops.models``.
        client = self._client()
        try:
            # ``constituents=['biblio']`` asks OPS to return the full
            # biblio record for each hit — ``<invention-title>``,
            # ``<applicants>``, publication date, CPC classes —
            # inline, instead of just ``<publication-reference>``
            # stubs. Without this the parser sees no title and
            # every remote hit renders as ``_(untitled)_`` (MCP
            # critic 2026-05). The trade-off is payload size: a
            # biblio-enriched search response is ~5–10x larger
            # than the bare one, but OPS quota accounting is at
            # the "API endpoint" level and both variants charge
            # the same. Titles are table-stakes for agents;
            # bigger responses are the right trade.
            response = client.published_data_search(
                cql=cql,
                range_begin=range_start,
                range_end=range_end,
                constituents=["biblio"],
            )
        except Exception as e:
            wrapped = self._wrap_exc(e)
            if isinstance(wrapped, OpsNotFound):
                # A 404 on the *search* endpoint is OPS's "zero hits"
                # answer, not the retrieval-path "no such patent"
                # (gr648500 — every remote-leg query surfaced as an
                # infra failure; zero-hit phrase queries are the
                # common case). Return an empty response so callers
                # see a real no-match result, distinguishable from a
                # network/auth/quota failure. ``parse_search_response``
                # reads empty bytes as ``([], 0)``.
                return OpsSearchResponse(xml=b"", bytes_out=0)
            raise wrapped from e
        body = bytes(response.content)
        return OpsSearchResponse(xml=body, bytes_out=len(body))

    # -- helpers --------------------------------------------------------

    def _published_data(self, docdb: str, *, endpoint: str) -> bytes:
        try:
            import epo_ops.models
        except ImportError as e:
            raise OpsClientMissing(
                "python-epo-ops-client missing (core dep — broken venv?); "
                "reinstall with `pip install --force-reinstall precis-mcp`"
            ) from e

        # Split lowercased docdb slug back into the parts OPS wants.
        # We import here rather than at module scope to keep the
        # split helper next to its only caller.
        from precis.patent.slug import parse_docdb_id

        parsed = parse_docdb_id(docdb)
        client = self._client()
        try:
            response = client.published_data(
                reference_type="publication",
                input=epo_ops.models.Docdb(
                    parsed.number,
                    parsed.country.upper(),
                    parsed.kind_full.upper(),
                ),
                endpoint=endpoint,
            )
        except Exception as e:
            raise self._wrap_exc(e) from e
        return bytes(response.content)

    @staticmethod
    def _wrap_exc(exc: BaseException) -> OpsError:
        """Translate upstream errors into our OpsError subclasses.

        ``python-epo-ops-client`` doesn't expose a typed exception
        hierarchy; it raises generic Exception with a string body
        and (sometimes) attaches the HTTP status. We sniff for
        common failure modes by string content + response code.
        """
        if isinstance(exc, sqlite3.Error):
            return OpsLocalStorageError(
                "local patent OPS throttle history is unavailable"
            )
        # The dogpile backend re-opens ``cache.dbm`` (and its lock
        # files) on every get/set, so a cache that loses access after
        # init raises OSError/dbm.error *inside* the OPS call — the
        # same read-only-local-file failure the constructor guards
        # against (gr814614). ``requests`` exceptions are OSError
        # subclasses too, but they're upstream failures and the HTTP
        # branches below own them.
        if isinstance(exc, dbm.error) and not isinstance(
            exc, requests.RequestException
        ):
            return OpsLocalStorageError("local patent OPS cache is unavailable")

        # ``requests.HTTPError`` carries the code on ``.response``,
        # not ``.status_code`` — without the fallback every real
        # upstream HTTP failure classified by body-text sniffing
        # alone (the "404 Client Error: Not Found …" message just
        # happens to contain "not found").
        status = (
            getattr(exc, "status_code", None)
            or getattr(exc, "code", None)
            or getattr(getattr(exc, "response", None), "status_code", None)
        )
        body = str(exc)
        low = body.lower()
        if status == 401 or "auth" in low:
            return OpsAuthError(f"OPS auth failed: {body[:200]}")
        if status == 403 and (
            "throttl" in low or "quota" in type(exc).__name__.lower()
        ):
            # Upstream raises ``IndividualQuotaPerHourExceeded`` /
            # ``RegisteredQuotaPerWeekExceeded`` — HTTPError
            # subclasses whose message carries no "throttl" marker,
            # so class-name sniffing is the reliable signal here.
            return OpsQuotaError(f"OPS quota exceeded: {body[:200]}")
        # ``"notfound"`` catches OPS's own error name (``OpsNotFound``,
        # one word) when a layer forwards the server-side message
        # rather than requests' "Not Found" phrasing.
        if status == 404 or "not found" in low or "notfound" in low:
            return OpsNotFound(f"OPS not found: {body[:200]}")
        if isinstance(status, int):
            return OpsHttpError(status, body)
        return OpsError(f"OPS error: {body[:200]}")


# ---------------------------------------------------------------------------
# Fake client — used by unit tests
# ---------------------------------------------------------------------------


class FakeOpsClient:
    """Pre-loaded responses keyed by ``(endpoint, docdb)`` / ``(search, cql)``.

    Tests construct one with a dict of canned bytes; calls miss the
    network entirely. Use ``raises`` to bind an exception to a key
    instead of bytes.
    """

    def __init__(
        self,
        *,
        biblio: dict[str, bytes] | None = None,
        description: dict[str, bytes] | None = None,
        claims: dict[str, bytes] | None = None,
        searches: dict[str, bytes] | None = None,
        raises: dict[tuple[str, str], OpsError] | None = None,
    ) -> None:
        self._biblio = dict(biblio or {})
        self._description = dict(description or {})
        self._claims = dict(claims or {})
        self._searches = dict(searches or {})
        self._raises = dict(raises or {})
        self.calls: list[tuple[str, str]] = []  # (endpoint, key) — for assertions

    def biblio(self, docdb: str) -> bytes:
        return self._lookup("biblio", docdb, self._biblio)

    def description(self, docdb: str) -> bytes:
        return self._lookup("description", docdb, self._description)

    def claims(self, docdb: str) -> bytes:
        return self._lookup("claims", docdb, self._claims)

    def search(
        self,
        cql: str,
        *,
        range_start: int = 1,
        range_end: int = 25,
    ) -> OpsSearchResponse:
        body = self._lookup("search", cql, self._searches)
        return OpsSearchResponse(xml=body, bytes_out=len(body))

    def _lookup(
        self,
        endpoint: str,
        key: str,
        bag: dict[str, bytes],
    ) -> bytes:
        self.calls.append((endpoint, key))
        if (endpoint, key) in self._raises:
            raise self._raises[(endpoint, key)]
        try:
            return bag[key]
        except KeyError as e:
            raise OpsNotFound(
                f"FakeOpsClient has no {endpoint!r} response for {key!r}"
            ) from e


__all__ = [
    "FakeOpsClient",
    "OpsAuthError",
    "OpsClient",
    "OpsClientMissing",
    "OpsClientProto",
    "OpsError",
    "OpsHttpError",
    "OpsLocalStorageError",
    "OpsNotFound",
    "OpsQuotaError",
    "OpsSearchResponse",
]
