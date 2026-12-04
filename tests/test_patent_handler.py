"""Tests for ``PatentHandler`` — get, search, and the put rejection.

Uses ``FakeOpsClient`` so no network calls fly. The handler is
constructed directly here (registry-level env-gating tests live in
``test_patent_registry.py``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput, NotFound, Unsupported, Upstream
from precis.handlers.patent import PatentHandler
from precis.patent.ops import (
    FakeOpsClient,
    OpsAuthError,
    OpsClientMissing,
    OpsError,
    OpsHttpError,
    OpsLocalStorageError,
    OpsQuotaError,
)
from precis.store import Store, Tag
from precis.store.types import ChunkInsert
from tests.conftest import chunk_handle, record_handle

FIXTURES = Path(__file__).parent / "fixtures" / "patent"


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def biblio_xml() -> bytes:
    return (FIXTURES / "ep1234567b1_biblio.xml").read_bytes()


@pytest.fixture
def description_xml() -> bytes:
    return (FIXTURES / "ep1234567b1_description.xml").read_bytes()


@pytest.fixture
def claims_xml() -> bytes:
    return (FIXTURES / "ep1234567b1_claims.xml").read_bytes()


@pytest.fixture
def search_xml() -> bytes:
    return (FIXTURES / "search_cpc_b01j2724.xml").read_bytes()


@pytest.fixture
def fake_ops(
    biblio_xml: bytes,
    description_xml: bytes,
    claims_xml: bytes,
    search_xml: bytes,
) -> FakeOpsClient:
    return FakeOpsClient(
        biblio={"ep1234567b1": biblio_xml},
        description={"ep1234567b1": description_xml},
        claims={"ep1234567b1": claims_xml},
        # The CQL the handler builds for the smoke search will match
        # whatever the q= produces; tests below pre-compute that.
        # ``photocatalytic`` is the query used for the local-merge test
        # because it stems to the same English snowball stem as the
        # text the description fixture ingests (the verbatim word
        # ``photocatalytic`` appears in paragraphs 1, 2 and the abstract,
        # whereas ``photocatalysis`` stems to ``photocatalysi`` — a
        # distinct stem — so a lex query for the latter does not hit
        # the local blocks). Without this match the
        # ``test_search_with_local_marks_local`` case devolves to a
        # remote-only response that cannot exercise the [local] /
        # dedup logic the test pins.
        searches={
            '(ti="photocatalysis" OR ab="photocatalysis")': search_xml,
            '(ti="photocatalytic" OR ab="photocatalytic")': search_xml,
            'cpc="B01J27/24"': search_xml,
        },
    )


@pytest.fixture
def raw_root(tmp_path: Path) -> Path:
    p = tmp_path / "patents"
    p.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def handler(hub: Hub, fake_ops: FakeOpsClient, raw_root: Path) -> PatentHandler:
    return PatentHandler(hub=hub, ops=fake_ops, raw_root=raw_root)


# ---------------------------------------------------------------------------
# lazy credential resolution (gr343391) — construction never touches the
# secrets vault; a vault/DB hiccup degrades the first OPS-touching call.
# ---------------------------------------------------------------------------


class TestLazyCredentialResolution:
    def test_construct_makes_zero_secret_calls(
        self, hub: Hub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Constructing without explicit ``ops=``/``raw_root=`` must not
        touch ``precis.secrets.get_secret`` at all — resolution is
        deferred to first OPS-touching use."""
        import psycopg

        from precis import secrets as _secrets

        calls: list[str] = []

        def _raising(name: str, **kw: object) -> str | None:
            calls.append(name)
            raise psycopg.OperationalError("connection to server was lost")

        monkeypatch.setattr(_secrets, "get_secret", _raising)

        PatentHandler(hub=hub)  # must not raise, must not call get_secret
        assert calls == []

    def test_operational_error_degrades_first_use_to_upstream(
        self, hub: Hub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A vault/DB hiccup (``psycopg.OperationalError``) resolving
        credentials on first real use raises ``Upstream``, not the bare
        driver exception — and the outcome is cached (no re-probe on a
        second call)."""
        import psycopg

        from precis import secrets as _secrets

        calls: list[str] = []

        def _raising(name: str, **kw: object) -> str | None:
            calls.append(name)
            raise psycopg.OperationalError("connection to server was lost")

        monkeypatch.setattr(_secrets, "get_secret", _raising)

        handler = PatentHandler(hub=hub)
        with pytest.raises(Upstream):
            handler.get(id="ep1234567b1")
        assert calls  # the first credentialed use actually probed

        n_calls_after_first = len(calls)
        with pytest.raises(Upstream):
            handler.get(id="ep1234567b1")
        # Cached outcome — no second DB round trip.
        assert len(calls) == n_calls_after_first


# ---------------------------------------------------------------------------
# put — explicitly unsupported
# ---------------------------------------------------------------------------


class TestPutUnsupported:
    def test_put_raises_unsupported(self, handler: PatentHandler) -> None:
        with pytest.raises(Unsupported, match="read-only"):
            handler.put(id="ep1234567b1", text="some note")


# ---------------------------------------------------------------------------
# get — first call ingests, second call hits the local store
# ---------------------------------------------------------------------------


class TestGetIngestFlow:
    def test_get_first_call_ingests(
        self, handler: PatentHandler, fake_ops: FakeOpsClient
    ) -> None:
        response = handler.get(id="EP1234567B1")
        assert "Photocatalytic NOx" in response.body
        assert (
            record_handle(handler.store, "ep1234567b1", kind="patent") in response.body
        )
        # Three OPS endpoints called.
        endpoints = {c[0] for c in fake_ops.calls}
        assert endpoints == {"biblio", "description", "claims"}

    def test_get_second_call_no_ops(
        self, handler: PatentHandler, fake_ops: FakeOpsClient
    ) -> None:
        handler.get(id="EP1234567B1")
        n_after_first = len(fake_ops.calls)
        handler.get(id="ep1234567b1")
        # Cache hit — no new OPS calls.
        assert len(fake_ops.calls) == n_after_first

    def test_get_unknown_patent_raises_notfound(
        self, store: Store, raw_root: Path
    ) -> None:
        empty_ops = FakeOpsClient()
        h = PatentHandler(
            hub=Hub(store=store, embedder=MockEmbedder(dim=store.embedding_dim())),
            ops=empty_ops,
            raw_root=raw_root,
        )
        with pytest.raises(NotFound, match="not found at OPS"):
            h.get(id="ep9999999z9")

    @pytest.mark.parametrize(
        ("failure", "hint"),
        [
            (
                OpsLocalStorageError("local throttle history is unavailable"),
                "restore write access",
            ),
            (
                OpsHttpError(503, "opaque response"),
                'get {"path": "patent/get", "id": "us7480842b1"}',
            ),
        ],
    )
    def test_get_fetch_failure_is_upstream(
        self, store: Store, raw_root: Path, failure: OpsError, hint: str
    ) -> None:
        slug = "us7480842b1"
        handler = PatentHandler(
            hub=Hub(store=store, embedder=MockEmbedder(dim=store.embedding_dim())),
            ops=FakeOpsClient(raises={("biblio", slug): failure}),
            raw_root=raw_root,
        )
        with pytest.raises(Upstream) as exc:
            handler.get(id=slug)
        assert hint in str(exc.value.next)
        assert "credentials" not in str(exc.value.next)
        assert "opaque response" not in str(exc.value)
        assert store.get_ref(kind="patent", id=slug) is None


# ---------------------------------------------------------------------------
# get — chunk selectors
# ---------------------------------------------------------------------------


class TestGetChunks:
    def test_single_chunk(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")  # ingest
        r = handler.get(id="ep1234567b1~0")
        assert (
            chunk_handle(handler.store, "ep1234567b1", kind="patent", ord=0) in r.body
        )
        # First description paragraph mentions photocatalytic systems.
        assert "photocatalytic" in r.body.lower()

    def test_chunk_range(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="ep1234567b1~0..2")
        assert (
            chunk_handle(handler.store, "ep1234567b1", kind="patent", ord=0) in r.body
        )
        assert (
            chunk_handle(handler.store, "ep1234567b1", kind="patent", ord=2) in r.body
        )

    def test_chunk_out_of_range(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        with pytest.raises(NotFound, match="no blocks"):
            handler.get(id="ep1234567b1~100..200")

    def test_invalid_chunk_selector(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        with pytest.raises(BadInput, match="invalid chunk selector"):
            handler.get(id="ep1234567b1~abc")


# ---------------------------------------------------------------------------
# get — views
# ---------------------------------------------------------------------------


class TestGetViews:
    def test_view_abstract(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="ep1234567b1", view="abstract")
        assert "Z-scheme" in r.body

    def test_view_biblio(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="ep1234567b1", view="biblio")
        assert "Bibliographic data" in r.body
        assert "SIEMENS AG" in r.body
        assert "B01J27/24" in r.body

    def test_view_bibtex(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="ep1234567b1", view="bibtex")
        assert r.body.startswith("@misc{ep1234567b1,")
        assert "EP1234567B1" in r.body  # in the note line
        assert "espacenet" in r.body.lower()

    def test_toc_view_maps_blocks(self, handler: PatentHandler) -> None:
        """gr489412: view='toc' renders the structural map — description
        range plus one row per claim — so a caller picks a ~N..M range."""
        handler.get(id="ep1234567b1")
        r = handler.get(id="ep1234567b1", view="toc")
        assert "TOC" in r.body
        assert "description" in r.body
        assert "claim 1" in r.body
        assert "independent" in r.body or "depends on" in r.body
        assert "~" in r.body

    def test_unknown_view_rejected(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        with pytest.raises(Unsupported, match="unknown view"):
            handler.get(id="ep1234567b1", view="bogus")


# ---------------------------------------------------------------------------
# get — list views
# ---------------------------------------------------------------------------


class TestListViews:
    def test_empty_corpus_message(self, handler: PatentHandler) -> None:
        r = handler.get()
        assert "no patents" in r.body.lower()

    def test_recent_lists_ingested(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="/recent")
        assert "ep1234567b1" in r.body
        assert "most recently ingested" in r.body.lower()

    def test_published_view(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        r = handler.get(id="/published")
        assert "ep1234567b1" in r.body
        assert "publication date" in r.body.lower()


# ---------------------------------------------------------------------------
# Bad input on get
# ---------------------------------------------------------------------------


class TestGetBadInput:
    def test_non_string_id_rejected(self, handler: PatentHandler) -> None:
        with pytest.raises(BadInput, match="must be a string"):
            handler.get(id=12345)

    def test_bad_slug_rejected(self, handler: PatentHandler) -> None:
        with pytest.raises(BadInput):
            handler.get(id="not-a-patent-id")


# ---------------------------------------------------------------------------
# search — local + remote merging with [local] markers
# ---------------------------------------------------------------------------


class TestSearch:
    def test_search_no_local_only_remote(self, handler: PatentHandler) -> None:
        r = handler.search(q="photocatalysis", page_size=10)
        # Remote leg picked up two hits from the search fixture.
        assert "ep1234567b1" in r.body
        assert "wo2023123456a1" in r.body
        # No local patents → no [local] markers.
        assert "[local]" not in r.body
        # Espacenet attribution footer.
        assert "espacenet" in r.body.lower()

    def test_search_with_local_marks_local(self, handler: PatentHandler) -> None:
        # Ingest the patent so it's local.
        handler.get(id="EP1234567B1")
        # ``photocatalytic`` is the literal word in the description
        # fixture; ``photocatalysis`` (used in the no-local sibling
        # test) stems to a different English-snowball lexeme and
        # would not hit the local lex CTE. Either query reaches the
        # remote leg via the equivalent fake_ops mapping.
        r = handler.search(q="photocatalytic", page_size=10)
        # Local hits are block-level, so ep1234567b1 appears in many
        # ## headers — but every one is marked [local].
        assert "[local]" in r.body
        # The remote duplicate (search fixture's ep1234567b1) is
        # suppressed: every header for this slug carries the
        # ``[local]`` marker; none appears as a bare remote hit.
        for line in r.body.splitlines():
            if line.startswith("## ") and "ep1234567b1" in line:
                assert "[local]" in line
        # The other (remote-only) hit still shows up.
        assert "wo2023123456a1" in r.body

    def test_search_via_tag_no_q(self, handler: PatentHandler) -> None:
        # cpc tag lifts to CQL even without q=.
        r = handler.search(tags=["cpc:b01j27/24"], page_size=10)
        assert "ep1234567b1" in r.body or "wo2023123456a1" in r.body

    def test_search_no_hits(
        self, handler: PatentHandler, fake_ops: FakeOpsClient
    ) -> None:
        # An unknown CQL → fake raises OpsNotFound → handler treats
        # remote as empty. With no local hits either, the response
        # carries the no-match message.
        r = handler.search(q="completely-novel-topic-xyz", page_size=10)
        assert "no patents match" in r.body.lower()

    def test_search_ops_auth_error_stays_best_effort_but_logs(
        self,
        handler: PatentHandler,
        hub: Hub,
        raw_root: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Ingest the fixture patent so there's a local hit to fall back
        # to — the remote leg's failure must NOT swallow it.
        handler.get(id="EP1234567B1")

        # A fresh OPS client bound to the SAME CQL key as the shared
        # ``fake_ops`` fixture's ``photocatalytic`` mapping, but wired
        # to raise OpsAuthError instead of returning search XML —
        # simulates bad/expired EPO credentials.
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsAuthError("invalid client credentials")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)

        with caplog.at_level(logging.WARNING, logger="precis.handlers.patent"):
            r = bad_handler.search(q="photocatalytic", page_size=10)

        # Best-effort: search() does not raise, and the local hit
        # (ingested above) still renders.
        assert "[local]" in r.body

        # But the auth failure must NOT masquerade as "no patents
        # matched" — a breadcrumb is logged.
        warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
        assert any("OpsAuthError" in rec.getMessage() for rec in warnings), [
            rec.getMessage() for rec in warnings
        ]

    def test_search_axis_enforcement(self, handler: PatentHandler) -> None:
        # patent kind allows {SRC, CACHE} only — STATUS:open should fail.
        with pytest.raises(BadInput, match="not allowed on kind"):
            handler.search(q="solar", tags=["STATUS:open"])

    def test_search_scope_unknown_raises(self, handler: PatentHandler) -> None:
        with pytest.raises(NotFound, match="patent slug"):
            handler.search(q="solar", scope="ep0000000a1")


# ---------------------------------------------------------------------------
# reach='local' / 'remote' / 'both' — prior-art sweep affordance
# ---------------------------------------------------------------------------


class TestSearchReachKwarg:
    """``reach=`` picks which leg(s) run.  ``'remote'`` also dedupes
    OPS hits against the local store so the agent sees only patents
    it hasn't fetched yet — the natural prior-art sweep mode.
    See ``docs/backlog/search-future-filters.md`` §7.
    """

    def test_reach_invalid_raises(self, handler: PatentHandler) -> None:
        with pytest.raises(BadInput, match="invalid reach"):
            handler.search(q="photocatalytic", reach="nonsense")

    def test_reach_local_skips_ops_call(
        self, handler: PatentHandler, fake_ops: FakeOpsClient
    ) -> None:
        # No patents locally and reach='local' → no OPS call fires and
        # the envelope reports zero matches.
        before_searches = [c for c in fake_ops.calls if c[0] == "search"]
        r = handler.search(q="photocatalytic", reach="local")
        assert "no patent" in r.body.lower() or "no patents match" in r.body.lower()
        # The OPS client's search() was never called for this query.
        after_searches = [c for c in fake_ops.calls if c[0] == "search"]
        assert after_searches == before_searches

    def test_reach_remote_skips_local_leg(self, handler: PatentHandler) -> None:
        # Ingest the fixture patent so the local store is non-empty.
        handler.get(id="EP1234567B1")
        # reach='remote' should not render block-level local hits
        # (the [local] marker disappears when local leg is skipped).
        r = handler.search(q="photocatalytic", reach="remote")
        # ``wo2023123456a1`` is remote-only and NOT in the local store,
        # so it must surface.
        assert "wo2023123456a1" in r.body
        # ``ep1234567b1`` IS in the local store, so reach='remote'
        # dedupes it out — the agent only sees patents it hasn't
        # fetched yet.
        assert "ep1234567b1" not in r.body

    def test_reach_both_is_default(self, handler: PatentHandler) -> None:
        # reach defaults to 'both' — local AND remote hits render.
        handler.get(id="EP1234567B1")
        default = handler.search(q="photocatalytic", page_size=10)
        explicit = handler.search(q="photocatalytic", page_size=10, reach="both")
        assert default.body == explicit.body

    # -- gr340056: reach='remote' has no local leg to fall back on, so
    # an OPS failure IS the whole search — it must not render as an
    # ordinary "no patents match" (indistinguishable from a genuine
    # zero-result search). --------------------------------------------

    def test_reach_remote_ops_auth_error_raises(self, hub: Hub, raw_root: Path) -> None:
        # No local hits ingested — reach='remote' skips the local leg
        # entirely, so a bad-credentials OPS failure is total.
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsAuthError("invalid client credentials")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)

        with pytest.raises(Upstream, match="OpsAuthError"):
            bad_handler.search(q="photocatalytic", reach="remote")

    def test_reach_remote_ops_quota_error_raises(
        self, hub: Hub, raw_root: Path
    ) -> None:
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsQuotaError("quota exceeded")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)

        with pytest.raises(Upstream, match="OpsQuotaError"):
            bad_handler.search(q="photocatalytic", reach="remote")

    def test_reach_remote_network_error_raises(self, hub: Hub, raw_root: Path) -> None:
        # Generic OpsError (e.g. connection failure) — not a 400, not
        # auth/quota-typed, just network-flavored best-effort in
        # reach='both'. Under reach='remote' it must still surface.
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsError("connection reset by peer")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)

        with pytest.raises(Upstream, match="OpsError"):
            bad_handler.search(q="photocatalytic", reach="remote")

    def test_reach_both_ops_error_still_best_effort(
        self, hub: Hub, raw_root: Path
    ) -> None:
        # Unchanged behavior pin: reach='both' with no local hits and
        # a failing OPS leg still renders the plain no-match body
        # (best-effort — the failure is only a *partial* loss when a
        # local leg could in principle exist, per
        # test_search_ops_auth_error_stays_best_effort_but_logs above).
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsAuthError("invalid client credentials")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)

        r = bad_handler.search(q="photocatalytic", reach="both")
        assert "no patents match" in r.body.lower()

    # -- gr648500: a zero-hit remote search is a real answer (OPS
    # returns 404 for it — the shim maps that to an empty response),
    # while a genuinely-failed remote leg must be distinguishable
    # from a leg that ran and found nothing. ------------------------

    def test_reach_remote_zero_hits_renders_empty_not_upstream(
        self, hub: Hub, raw_root: Path
    ) -> None:
        # The OPS 404 → empty response mapping happens in
        # ``OpsClient.search`` (tests/test_patent_ops.py); this pins
        # the downstream contract: an empty remote page under
        # reach='remote' renders the normal no-match body.
        cql = '(ti="integral prong strain relief" OR ab="integral prong strain relief")'
        ops = FakeOpsClient(searches={cql: b""})
        h = PatentHandler(hub=hub, ops=ops, raw_root=raw_root)
        r = h.search(q="integral prong strain relief", reach="remote")
        assert "no patents match" in r.body.lower()

    def test_reach_both_remote_failure_marked_in_body(
        self, hub: Hub, raw_root: Path
    ) -> None:
        # A failed remote leg under reach='both' used to drop
        # silently — all-[local] output looked like a genuine
        # zero-remote-hit answer. The body now carries a marker.
        cql = '(ti="photocatalytic" OR ab="photocatalytic")'
        bad_ops = FakeOpsClient(
            raises={("search", cql): OpsError("connection reset by peer")}
        )
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)
        r = bad_handler.search(q="photocatalytic", reach="both")
        assert "remote OPS leg failed" in r.body
        assert "OpsError" in r.body

    # -- gr746659: the marker named only the class, so a missing
    # client, an auth failure and an upstream outage all read as a
    # bare "(OpsError)". The footer adds a fixed cause phrase picked
    # from the exception type — never the message, which quotes the
    # upstream body (host, query string). ----------------------------

    @staticmethod
    def _failed_leg_footer(
        hub: Hub, raw_root: Path, exc: OpsError, *, q: str = "photocatalytic"
    ) -> str:
        cql = f'(ti="{q}" OR ab="{q}")'
        bad_ops = FakeOpsClient(raises={("search", cql): exc})
        bad_handler = PatentHandler(hub=hub, ops=bad_ops, raw_root=raw_root)
        body = bad_handler.search(q=q, reach="both").body
        footers = [
            ln for ln in body.splitlines() if ln.startswith("_remote OPS leg failed")
        ]
        assert len(footers) == 1, body
        return footers[0]

    @pytest.mark.parametrize(
        ("exc", "label"),
        [
            (
                OpsError("OPS error: upstream returned an unparseable body"),
                "OpsError: upstream error",
            ),
            (
                OpsClientMissing("python-epo-ops-client is not installed"),
                "OpsClientMissing: client not installed",
            ),
            (
                OpsAuthError("OPS auth failed: 401 Client Error: Unauthorized"),
                "OpsAuthError: auth",
            ),
            (
                OpsQuotaError("OPS quota exceeded: 403 Client Error: Forbidden"),
                "OpsQuotaError: rate limit/quota",
            ),
            (
                OpsHttpError(503, "Service Unavailable: backend down"),
                "OpsHttpError: upstream 5xx",
            ),
            (
                OpsHttpError(403, "Forbidden: developer inactive"),
                "OpsHttpError: upstream HTTP 403",
            ),
        ],
        ids=["unclassified", "missing-client", "auth", "quota", "http-503", "http-403"],
    )
    def test_reach_both_remote_failure_footer_carries_cause(
        self,
        hub: Hub,
        raw_root: Path,
        exc: OpsError,
        label: str,
    ) -> None:
        footer = self._failed_leg_footer(hub, raw_root, exc)
        assert footer == (
            f"_remote OPS leg failed ({label}) - "
            "local hits only; retry shortly or check EPO OPS status_"
        )

    @pytest.mark.parametrize(
        "make",
        [
            OpsError,
            OpsClientMissing,
            OpsAuthError,
            OpsQuotaError,
            lambda body: OpsHttpError(503, body),
            lambda body: OpsHttpError(403, body),
        ],
        ids=["unclassified", "missing-client", "auth", "quota", "http-503", "http-403"],
    )
    def test_reach_both_remote_failure_footer_never_quotes_message(
        self,
        hub: Hub,
        raw_root: Path,
        make: Callable[[str], OpsError],
    ) -> None:
        # A ``requests`` error names the upstream URL; the shim's
        # messages carry it on. None of it may reach the footer.
        exc = make(
            "503 Server Error: Service Unavailable "
            "for url: https://example.invalid/x?q=secret"
        )
        footer = self._failed_leg_footer(hub, raw_root, exc)
        assert "example.invalid" not in footer
        assert "q=" not in footer
        assert "secret" not in footer
        assert "for url" not in footer

    def test_reach_both_remote_failure_footer_without_message(
        self, hub: Hub, raw_root: Path
    ) -> None:
        footer = self._failed_leg_footer(hub, raw_root, OpsError())
        assert "(OpsError: upstream error)" in footer


# ---------------------------------------------------------------------------
# Overview affordance: missing full text is explained via a single
# agent-facing trailer ("queued for auto-retry") and the precis-
# internal "N blocks" jargon is suppressed entirely.
# ---------------------------------------------------------------------------


class TestOverviewFullTextStatus:
    def test_awaiting_fulltext_trailer_with_retry_date(
        self,
        hub: Hub,
        biblio_xml: bytes,
        raw_root: Path,
    ) -> None:
        # Biblio-only OPS (no description, no claims) — typical for a
        # fresh US application that hasn't been fully indexed yet. The
        # overview must render a single "queued for auto-retry on <date>"
        # sentence and MUST NOT leak the internal "N blocks" vocabulary.
        ops = FakeOpsClient(biblio={"ep1234567b1": biblio_xml})
        h = PatentHandler(hub=hub, ops=ops, raw_root=raw_root)
        r = h.get(id="EP1234567B1")
        assert "full text not yet indexed by OPS" in r.body
        assert "queued for auto-retry on" in r.body
        # The old "N blocks" / "OPS did not serve" lines are gone.
        assert "0 blocks" not in r.body
        assert "OPS did not serve" not in r.body

    def test_no_trailer_on_full_patent(self, handler: PatentHandler) -> None:
        # A patent with full text ingests cleanly and the overview
        # says nothing about blocks, retries, or availability.
        r = handler.get(id="EP1234567B1")
        assert "full text not yet indexed" not in r.body
        assert "full text unavailable" not in r.body
        assert "0 blocks" not in r.body

    def test_fulltext_unavailable_trailer(
        self,
        hub: Hub,
        biblio_xml: bytes,
        raw_root: Path,
        store: Store,
    ) -> None:
        # Simulate the sweep-job-has-given-up state: biblio-only ingest
        # plus a manual tag swap. The overview switches to the terminal
        # "unavailable" sentence.
        ops = FakeOpsClient(biblio={"ep1234567b1": biblio_xml})
        h = PatentHandler(hub=hub, ops=ops, raw_root=raw_root)
        h.get(id="EP1234567B1")  # ingest — adds awaiting-fulltext
        ref = store.get_ref(kind="patent", id="ep1234567b1")
        assert ref is not None
        store.remove_tag(ref.id, Tag.open("awaiting-fulltext"))
        store.add_tag(ref.id, Tag.open("fulltext-unavailable"), set_by="system")
        r = h.get(id="EP1234567B1")
        assert "full text unavailable from OPS" in r.body
        assert "searchable by abstract + biblio only" in r.body
        assert "queued for auto-retry" not in r.body


# ---------------------------------------------------------------------------
# Spec sanity
# ---------------------------------------------------------------------------


class TestSpec:
    def test_spec_declares_kind(self) -> None:
        assert PatentHandler.spec.kind == "patent"
        assert PatentHandler.spec.supports_get is True
        assert PatentHandler.spec.supports_search is True
        assert PatentHandler.spec.supports_put is False

    def test_spec_gates_on_epo_creds_only(self) -> None:
        # EPO credentials resolve through the secrets vault — the
        # one real gate. The raw-root is an incidental cache dir that defaults
        # (factory-console slice 5), so it is no longer in requires_env.
        assert set(PatentHandler.spec.requires_secret) == {
            "EPO_OPS_CLIENT_KEY",
            "EPO_OPS_CLIENT_SECRET",
        }
        assert PatentHandler.spec.requires_env == ()


class TestClaimsView:
    """Slice 1: view='claims' filters to claim blocks and prefixes each
    with its independent/dependent structure; view='description' excludes
    claims (docs/backlog/patent-authoring-loop.md)."""

    def test_claims_view_filters_and_labels(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")  # ingest
        body = handler.get(id="ep1234567b1", view="claims").body
        assert "**Claim 1** (independent):" in body
        assert "**Claim 2** (depends on claim 1):" in body
        assert "**Claim 3** (depends on claim 1):" in body
        assert "photocatalytic system" in body.lower()  # claim 1 recited

    def test_claim_views_correct_stale_dependencies(
        self, handler: PatentHandler, store: Store
    ) -> None:
        ref = store.insert_ref(
            kind="patent", slug="wo2026009145a1", title="Example patent"
        )
        claim_texts = (
            "1. A device comprising a housing.",
            "2. The device according to claim 1.",
            "3. The device according to any of the previous claims.",
            "4. The device according to the previous claim.",
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=number - 1,
                    text=claim,
                    meta={
                        "patent_block": "claim",
                        "claim_number": number,
                        "claim_independent": number != 2,
                        "depends_on": [1] if number == 2 else [],
                    },
                )
                for number, claim in enumerate(claim_texts, start=1)
            ],
        )

        claims = handler.get(id="wo2026009145a1", view="claims").body
        toc = handler.get(id="wo2026009145a1", view="toc").body
        shapes = (
            "independent",
            "depends on claim 1",
            "depends on claim 1, 2",
            "depends on claim 3",
        )
        for number, shape in enumerate(shapes, start=1):
            assert f"**Claim {number}** ({shape}):" in claims
            assert f"claim {number} ({shape})" in toc

    def test_description_view_excludes_claims(self, handler: PatentHandler) -> None:
        handler.get(id="EP1234567B1")
        body = handler.get(id="ep1234567b1", view="description").body
        assert "**Claim" not in body


def test_ingested_but_ref_missing_names_a_gripe(
    handler: PatentHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3 burn-down (gr494831): the ingest-ack/ref mismatch carries next=."""
    import types

    import precis.handlers.patent as patent_mod

    monkeypatch.setattr(
        patent_mod,
        "ingest_patent",
        lambda *a, **k: types.SimpleNamespace(slug="ep0000000b1"),
    )
    from precis.errors import NotFound

    with pytest.raises(NotFound, match="ingest succeeded") as exc:
        handler.get(id="ep0000000b1")
    assert exc.value.next is not None
    assert "file a gripe" in str(exc.value.next)
