"""Paper DOI lookup and explicit acquisition, through the worker dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp.server.fastmcp import FastMCP
from psycopg.types.json import Jsonb

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput, NotFound
from precis.handlers.paper import PaperHandler
from precis.mcpd.calls import parse as parse_call
from precis.mcpd.verbcall import render_verb
from precis.runtime import PrecisRuntime
from precis.store import ChunkInsert, Store
from precis.store.types import Tag
from precis.tools import core as tools_core
from precis.workers._mint import mint_background_job
from precis.workers.executors.job_inproc import run_job_inproc_pass
from precis.workers.job_types import get_job_type, paper_ingest
from tests.extract_helpers import fake_ctx

DOI = "10.1021/ja01019a011"
ARXIV_DOI = "10.48550/arXiv.1703.00593"


def _seed_paper(
    store: Store, *, slug: str = "held2020paper", doi: str = "10.1111/jnc.13915"
) -> int:
    e = MockEmbedder(dim=1024)
    ref = store.insert_ref(
        kind="paper",
        slug=slug,
        title="A held paper",
        provider="manual",
        authors=[{"name": "Held, P."}],
        year=2020,
        meta={"doi": doi, "journal": "JNC", "abstract": "An existing abstract."},
    )
    store.insert_ref_identifiers(ref.id, [("doi", doi, "manual")])
    store.chunks.insert_chunks(
        ref.id,
        [ChunkInsert(ord=0, text="Introduction.", embedding=e.embed_one("Intro."))],
    )
    return ref.id


@pytest.fixture
def handler(hub: Hub) -> PaperHandler:
    return PaperHandler(hub=hub)


def _jobs(store: Store) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, title, meta FROM refs WHERE kind = 'job' ORDER BY ref_id"
        ).fetchall()
    return [{"id": int(r[0]), "title": r[1], "meta": dict(r[2] or {})} for r in rows]


def _stub_for_doi(store: Store, doi: str) -> dict[str, Any] | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT r.ref_id, r.title, r.meta, r.prio FROM refs r "
            "JOIN ref_identifiers i ON i.ref_id = r.ref_id "
            "WHERE i.id_kind = 'doi' AND i.id_value = %s "
            "AND r.kind = 'paper' AND r.retired_at IS NULL",
            (doi,),
        ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row[0]),
        "title": row[1],
        "meta": dict(row[2] or {}),
        "prio": row[3],
    }


def _mint_terminal_job(
    store: Store,
    doi: str,
    *,
    status: str = "failed",
    finished: datetime | None = None,
    error: str | None = None,
) -> int:
    """A terminal ``paper_ingest`` job under the DOI idem key, as a real
    dispatch's end state leaves it (``add_tag`` stamps ``finished_at``;
    the test then rewinds/forwards the stamp to land the window case)."""
    with store.tx() as conn:
        ref = mint_background_job(
            store,
            conn=conn,
            job_type=paper_ingest.JOB_TYPE,
            executor="job_inproc",
            title=f"ingest DOI {doi}",
            params={"doi": doi},
            idem_key=paper_ingest.idem_key(doi),
            status="running",
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", status),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        patch: dict[str, Any] = {}
        if finished is not None:
            patch["finished_at"] = finished.isoformat()
        if error is not None:
            patch["error"] = error
        if patch:
            conn.execute(
                "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
                (Jsonb(patch), ref.id),
            )
        return int(ref.id)


@contextlib.contextmanager
def _capability_gate(scopes: tuple[str, ...]) -> Any:
    """Bind the ``_KIND_GATE`` a ``precis_cap_`` bearer with ``scopes``
    installs — the same stamp shape ``tools.core._dispatch_as_user``
    builds off the request's ASGI scope."""
    from precis.mcp_identity import SCOPE_CAPABILITY, CapabilityIdentity
    from precis.runtime.dispatch import _KIND_GATE
    from precis.tools.core import _capability_kind_gate

    cap = CapabilityIdentity(1, 1, "test", scopes)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            request=SimpleNamespace(scope={SCOPE_CAPABILITY: cap})
        )
    )
    token = _KIND_GATE.set(_capability_kind_gate(cast(Any, ctx)))
    try:
        yield
    finally:
        _KIND_GATE.reset(token)


# ---------------------------------------------------------------------------
# The get door
# ---------------------------------------------------------------------------


def test_doi_status_reports_availability_without_queuing(
    store: Store, handler: PaperHandler
) -> None:
    held_doi = "10.1111/jnc.13915"
    ref_id = _seed_paper(store, doi=held_doi)

    held = handler.get(id=f"https://doi.org/{held_doi}", view="status")
    missing = handler.get(id=DOI, view="status")

    assert f"https://doi.org/{held_doi} -> pa{ref_id}" in held.body
    assert "full-text" in held.body
    assert f"{DOI}  unresolved" in missing.body
    assert not _jobs(store)
    assert _stub_for_doi(store, DOI) is None


@pytest.mark.parametrize("q", [None, "band gap"])
def test_unheld_doi_get_queues_without_opt_in(
    store: Store, handler: PaperHandler, q: str | None
) -> None:
    """gr819220: the viewless DOI get queues the bounded ingest itself —
    the opt-in spelling the miss used to name was never followed."""
    resp = handler.get(id=DOI, q=q)
    (job,) = _jobs(store)
    assert "queued ingest job" in resp.body
    assert f"for {DOI}" in resp.body
    assert job["meta"]["params"] == {"doi": DOI}


@pytest.mark.parametrize("q", [None, "band gap"])
def test_unheld_doi_batch_get_queues_without_opt_in(
    store: Store, handler: PaperHandler, q: str | None
) -> None:
    ids: list[str | int] = [f"10.1234/missing-{i}" for i in range(7)]
    response = handler.get(id=ids, q=q, args={"confirm_bulk": True})
    if q is None:
        # The viewless batch honours confirm_bulk: all seven mint.
        assert response.body.count("queued ingest job") == len(ids)
        assert len(_jobs(store)) == len(ids)
    else:
        # The find-in-ref batch runs its own fixed per-call budget.
        assert response.body.count("queued ingest job") == 5
        assert response.body.count("cap reached") == 2
        assert len(_jobs(store)) == 5


def test_unheld_doi_hint_still_parses_for_apostrophe_suffix(
    store: Store, handler: PaperHandler
) -> None:
    """A DOI suffix can legally carry an apostrophe — the not-held doors
    and the resolver's mint offers interpolate with ``!r`` so every
    ``next:`` call still parses back into the resubmit."""
    doi = "10.1234/o'brien"
    resp = handler.get(id=doi, view="abstract")
    assert "not held" in resp.body
    get_offer = f'get {{"path": "paper/get", "id": {json.dumps(doi)}}}'
    put_offer = f'create {{"path": "paper/put", "doi": {json.dumps(doi)}}}'
    assert get_offer in resp.body
    assert put_offer in resp.body
    assert parse_call(get_offer) == ("get", "paper/get", {"id": doi})
    assert parse_call(put_offer) == ("create", "paper/put", {"doi": doi})


def test_scope_doi_miss_keeps_mint_led_hint(
    store: Store, handler: PaperHandler
) -> None:
    """``search(scope=<unheld DOI>)`` resolves through the same
    ``_maybe_resolve_doi``, but a scoped search is not the get a caller
    retries — the miss keeps the mint-led hint; the same-verb queue
    opt-in belongs to the get path alone (gr790191)."""
    with pytest.raises(NotFound, match="not ingested") as excinfo:
        handler.search(q="anything", scope=DOI)
    nxt = excinfo.value.next
    assert isinstance(nxt, list)
    assert nxt[0] == f"{render_verb('put', 'paper', doi=str(DOI))}"
    assert "queue" not in "\n".join(nxt)


def test_inherited_kind_doi_miss_keeps_mint_led_hint(store: Store) -> None:
    """``cfp``/``datasheet`` inherit the paper get path, but the opt-in
    mints a ``paper_ingest`` job that can never satisfy their read —
    their DOI miss keeps the mint-led hint; the same-verb queue get is
    a paper-only offer (gr790191 review)."""
    from precis.handlers.cfp import CfpHandler
    from precis.handlers.datasheet import DatasheetHandler

    for cls in (CfpHandler, DatasheetHandler):
        h = cls(hub=Hub(store=store))
        variants: list[dict[str, Any]] = [{}, {"q": "term"}, {"view": "abstract"}]
        for kwargs in variants:
            with pytest.raises(NotFound, match="not ingested") as miss:
                h.get(id=DOI, **kwargs)
            nxt = miss.value.next
            assert isinstance(nxt, list), (cls.__name__, kwargs)
            assert nxt[0] == f"{render_verb('put', 'paper', doi=str(DOI))}"
            assert "queue" not in "\n".join(nxt)
            # The read-side fallback searches the requested corpus, not
            # paper — the caller asked for this kind (gr790191 review).
            assert nxt[-1] == f"{render_verb('search', cls.spec.kind, q='<title>')}"
        # The shared resolver's ``scope=`` door searches the requested
        # kind too.
        with pytest.raises(NotFound, match="not ingested") as miss:
            h.search(q="term", scope=DOI)
        nxt = miss.value.next
        assert isinstance(nxt, list), cls.__name__
        assert nxt[-1] == f"{render_verb('search', cls.spec.kind, q='<title>')}"
        assert _jobs(store) == []


def test_inherited_kind_read_capability_single_miss_owns_its_fallback(
    store: Store,
) -> None:
    """gr790191 review: a ``read:cfp`` / ``read:datasheet`` capability
    token cannot run ``search(kind='paper')`` — it is scoped out of that
    corpus — so the single-get DOI miss's read-side fallback must name
    the requested kind; the write offers the token cannot execute stay
    gated out on the same ``_KIND_GATE`` probe."""
    from precis.handlers.cfp import CfpHandler
    from precis.handlers.datasheet import DatasheetHandler

    for cls, scope in (
        (CfpHandler, "read:cfp"),
        (DatasheetHandler, "read:datasheet"),
    ):
        h = cls(hub=Hub(store=store))
        with _capability_gate((scope,)):
            with pytest.raises(NotFound, match="not ingested") as miss:
                h.get(id=DOI)
        nxt = miss.value.next
        assert isinstance(nxt, list), cls.__name__
        joined = "\n".join(nxt)
        assert "put(" not in joined
        assert "queue" not in joined
        assert 'search {"t": "paper"' not in joined
        assert f"{render_verb('search', cls.spec.kind, q='<title>')}" in nxt
        assert _jobs(store) == []


def test_inherited_kind_read_capability_batch_miss_owns_its_fallback(
    store: Store,
) -> None:
    """gr790191 review: the batch miss line is body text, outside
    ``render_error``'s scope filter — under a kind-scoped read token
    each unheld DOI must render the corpus the caller asked for, not a
    paper search the token cannot run."""
    from precis.handlers.cfp import CfpHandler
    from precis.handlers.datasheet import DatasheetHandler

    for cls, scope in (
        (CfpHandler, "read:cfp"),
        (DatasheetHandler, "read:datasheet"),
    ):
        h = cls(hub=Hub(store=store))
        kind = cls.spec.kind
        dois: list[str | int] = ["10.1021/kinda", "10.1021/kindb"]
        with _capability_gate((scope,)):
            resp = h.get(id=dois)
        assert resp.body.count("not ingested") == len(dois), cls.__name__
        assert resp.body.count(f"{render_verb('search', kind, q='<title>')}") == len(
            dois
        )
        assert 'search {"t": "paper"' not in resp.body
        assert "put(" not in resp.body
        assert _jobs(store) == []


def test_doi_miss_renders_no_unfollowable_skill_link(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr790191 review: dispatch appends its per-kind skill breadcrumb
    on top of the handler's miss — a ``get(kind='skill', …)`` call a
    kind-scoped read token cannot run. Through the full render the
    error must keep only the fallback the token can execute."""
    for kind in ("cfp", "datasheet", "paper"):
        with _capability_gate((f"read:{kind}",)):
            out = runtime_with_store.dispatch("get", {"kind": kind, "id": DOI})
        assert f"[error:NotFound] paper with DOI '{DOI}' not ingested" in out, kind
        assert f"{render_verb('search', kind, q='<title>')}" in out, kind
        assert 'get {"path": "skill/get"' not in out, kind
        assert "put(" not in out
        assert "queue" not in out


@pytest.mark.parametrize(
    ("kind", "scopes", "linked"),
    [
        ("cfp", ("read:cfp", "read:skill"), "precis-get-help"),
        ("datasheet", ("read:datasheet", "read:skill"), "precis-datasheet-help"),
    ],
)
def test_doi_miss_skill_link_survives_when_followable(
    runtime_with_store: PrecisRuntime,
    kind: str,
    scopes: tuple[str, ...],
    linked: str,
) -> None:
    """The breadcrumb is dropped only for a caller that cannot run it:
    a token holding ``read:skill`` still gets the actual skill link
    dispatch resolved for its kind (``cfp`` has no kind skill, so the
    verb help is the link). ``paper`` sits out of this table: a
    ``write:paper`` caller's DOI miss queues instead of erroring
    (gr819220)."""
    with _capability_gate(scopes):
        out = runtime_with_store.dispatch("get", {"kind": kind, "id": DOI})
    assert f"{render_verb('get', 'skill', id=str(linked))}" in out


def test_doi_miss_on_paper_queues_for_a_write_token(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr819220: a ``write:paper`` capability token's plain DOI get
    mints the job — the read is the request, so no NotFound renders."""
    with _capability_gate(("write:paper",)):
        out = runtime_with_store.dispatch("get", {"kind": "paper", "id": DOI})
    assert "[error" not in out
    assert "queued ingest job" in out


class TestUnheldDoiGetQueues:
    @pytest.mark.parametrize("batch", [False, True])
    def test_arxiv_doi_queues_and_reuses_job(
        self, store: Store, handler: PaperHandler, batch: bool
    ) -> None:
        paper_id: str | list[str | int] = [DOI, ARXIV_DOI] if batch else ARXIV_DOI
        resp = handler.get(id=paper_id, args={"queue": "bounded"})
        doi = ARXIV_DOI.lower()
        assert "queued ingest job" in resp.body
        assert f"for {doi}" in resp.body
        retry = handler.get(id=f"doi:{doi}", args={"queue": "bounded"})
        jobs = [job for job in _jobs(store) if job["meta"]["params"] == {"doi": doi}]
        assert len(jobs) == 1
        assert f"jo{jobs[0]['id']}" in retry.body

    def test_arxiv_doi_reads_paper_with_only_doi_alias(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, doi=ARXIV_DOI)
        assert "A held paper" in handler.get(id=ARXIV_DOI).body
        assert _jobs(store) == []

    def test_held_abstract_still_reads(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, doi=DOI)
        assert "An existing abstract." in handler.get(id=DOI, view="abstract").body
        assert _jobs(store) == []

    def test_abstract_miss_does_not_queue(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr717456: inspecting an abstract must not launch acquisition —
        gr819220 keeps the read door shut and answers not held."""
        resp = handler.get(id=DOI, view="abstract")
        assert "not held" in resp.body
        assert _jobs(store) == []
        assert _stub_for_doi(store, DOI) is None

    @pytest.mark.parametrize("confirm_bulk", [False, True])
    def test_batch_abstract_misses_do_not_queue(
        self, store: Store, handler: PaperHandler, confirm_bulk: bool
    ) -> None:
        ids: list[str | int] = [f"10.1234/abstract-miss-{i}" for i in range(7)]
        resp = handler.get(id=ids, view="abstract", args={"confirm_bulk": confirm_bulk})
        assert resp.body.count("not ingested") == len(ids)
        assert "confirm_bulk" not in resp.body
        assert _jobs(store) == []

    def test_queues_job_and_names_it(self, store: Store, handler: PaperHandler) -> None:
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        jobs = _jobs(store)
        assert len(jobs) == 1
        meta = jobs[0]["meta"]
        assert meta["job_type"] == "paper_ingest"
        assert meta["executor"] == "job_inproc"
        assert meta["params"] == {"doi": DOI}
        assert meta["idem_key"] == paper_ingest.idem_key(DOI)
        assert meta["origin"] == "background"
        assert f"not ingested yet; queued ingest job jo{jobs[0]['id']}" in resp.body
        assert f"for {DOI}" in resp.body
        assert "retry get in a few minutes" in resp.body
        assert f"{render_verb('get', 'job', id=jobs[0]['id'])}" in resp.body

    def test_repeat_get_reuses_the_job(
        self, store: Store, handler: PaperHandler
    ) -> None:
        first = handler.get(id=DOI, args={"queue": "bounded"})
        second = handler.get(id=DOI, args={"queue": "bounded"})
        jobs = _jobs(store)
        assert len(jobs) == 1
        assert "already queued/running" in second.body
        assert f"jo{jobs[0]['id']}" in second.body

    def test_doi_spellings_dedupe_to_one_job(
        self, store: Store, handler: PaperHandler
    ) -> None:
        for raw in (
            DOI,
            f"doi:{DOI}",
            f"DOI:{DOI.upper()}",
            f"https://doi.org/{DOI}",
            f"doi.org/{DOI.upper()}",
        ):
            resp = handler.get(id=raw, args={"queue": "bounded"})
            assert "queued ingest job" in resp.body or "already queued" in resp.body
        assert len(_jobs(store)) == 1

    def test_find_in_ref_on_unheld_doi_queues(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.get(id=DOI, q="band gap", args={"queue": "bounded"})
        assert len(_jobs(store)) == 1
        assert "queued ingest job" in resp.body

    def test_batch_element_queues(self, store: Store, handler: PaperHandler) -> None:
        resp = handler.get(id=[DOI, "no-such-slug"], args={"queue": "bounded"})
        assert len(_jobs(store)) == 1
        assert "queued ingest job" in resp.body
        assert "no-such-slug  not found" in resp.body

    def test_get_does_no_network(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The DOI resolvers are the job dispatch's affair — the get path
        must never call them inline (the ack only mints the row)."""
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: pytest.fail("get ran the S2 resolver inline"),
        )
        monkeypatch.setattr(
            paper_ingest,
            "_registry_lookup",
            lambda doi: pytest.fail("get ran the DOI registries inline"),
        )
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert "queued ingest job" in resp.body


class TestUnheldDoiGate:
    def test_recently_failed_job_blocks_requeue(
        self, store: Store, handler: PaperHandler
    ) -> None:
        job_id = _mint_terminal_job(
            store,
            DOI,
            finished=datetime.now(UTC) - timedelta(hours=1),
            error="did not resolve via Semantic Scholar or the DOI registries",
        )
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert len(_jobs(store)) == 1
        assert f"jo{job_id}" in resp.body
        assert "not requeueing" in resp.body
        assert "did not resolve" in resp.body
        assert f"{render_verb('get', 'job', id=job_id)}" in resp.body

    def test_stale_failure_requeues(self, store: Store, handler: PaperHandler) -> None:
        _mint_terminal_job(
            store,
            DOI,
            finished=datetime.now(UTC)
            - timedelta(hours=paper_ingest.REQUEUE_WINDOW_HOURS + 1),
        )
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        jobs = _jobs(store)
        assert len(jobs) == 2
        assert "queued ingest job" in resp.body
        assert "retry get in a few minutes" in resp.body

    def test_cancelled_job_inside_window_blocks(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _mint_terminal_job(store, DOI, status="cancelled", finished=datetime.now(UTC))
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert len(_jobs(store)) == 1
        assert "STATUS:cancelled" in resp.body
        assert "not requeueing" in resp.body


class TestViewGetDoesNotQueue:
    """gr715493/gr819220: a get that names a view is a read of stored
    data — for an unheld DOI the read answer is "not held" rendered as
    data (not a NotFound), naming the acquisition doors, and no job row
    lands. The queue door opens only for a view-less get."""

    def test_bibtex_view_miss_answers_not_held(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.get(id=DOI, view="bibtex")
        assert resp.result_count == 0
        assert "not held" in resp.body
        assert f"{render_verb('get', 'paper', id=str(DOI))}" in resp.body
        assert f"{render_verb('put', 'paper', doi=str(DOI))}" in resp.body
        assert _jobs(store) == []

    def test_view_path_alias_does_not_queue(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.get(id=DOI, view="cite/bib")
        assert "not held" in resp.body
        assert _jobs(store) == []

    @pytest.mark.parametrize("view", ["meta", "text", "body", "full"])
    def test_default_renderer_alias_does_not_queue(
        self, store: Store, handler: PaperHandler, view: str
    ) -> None:
        resp = handler.get(id=DOI, view=view)
        assert "not held" in resp.body
        assert f"{render_verb('get', 'paper', id=str(DOI))}" in resp.body
        assert f"{render_verb('put', 'paper', doi=str(DOI))}" in resp.body
        assert _jobs(store) == []

    def test_find_in_ref_with_view_does_not_queue(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``q=`` plus a view is refused by the find-in-ref preflight
        before any DOI resolution, so no job can be minted."""
        with pytest.raises(BadInput, match="doesn't combine with view"):
            handler.get(id=DOI, view="bibtex", q="x")
        assert _jobs(store) == []

    def test_view_get_on_retired_doi_shows_tombstone(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The tombstone answer is a read too — a view get on a retired
        DOI still gets it, without queueing anything."""
        ref_id = _seed_paper(store, doi=DOI)
        store.retire_ref(ref_id)
        resp = handler.get(id=DOI, view="bibtex")
        assert "deleted paper" in resp.body
        assert f"pa{ref_id}" in resp.body
        assert _jobs(store) == []

    @pytest.mark.parametrize("view", ["bibtex", "meta", "text", "body", "full"])
    @pytest.mark.parametrize("queue", [None, "bounded", "explicit"])
    def test_batch_with_view_does_not_queue_or_ask_confirm(
        self, store: Store, handler: PaperHandler, view: str, queue: str | None
    ) -> None:
        """A view batch is a read: no confirm_bulk pre-scan demand and
        no per-element mints — every unheld DOI reads its not-held line
        naming the queueing door."""
        dois: list[str | int] = [f"10.1021/viewcap{i}" for i in range(7)]
        resp = handler.get(id=dois, view=view, args={"queue": queue})
        assert "confirm_bulk" not in resp.body
        assert resp.body.count("not ingested") == 7
        for doi in dois:
            assert (
                f"{doi}  not ingested — request with a viewless "
                f"{render_verb('get', 'paper', id=doi)}" in resp.body
            )
        assert f"{render_verb('get', 'paper', id=dois[0], view='full')}" in resp.body
        assert _jobs(store) == []

    def test_batch_opt_in_without_view_queues(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.get(id=[DOI], args={"queue": "bounded"})
        assert "queued ingest job" in resp.body
        assert len(_jobs(store)) == 1


class TestUnaffectedGetPaths:
    def test_held_doi_renders_unchanged(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store)
        resp = handler.get(id="10.1111/jnc.13915")
        assert "A held paper" in resp.body
        assert _jobs(store) == []

    def test_malformed_doi_still_errors(
        self, store: Store, handler: PaperHandler
    ) -> None:
        for bad in ("doi:not-a-doi", "10.1/", "DOI:"):
            with pytest.raises((NotFound, BadInput)):
                handler.get(id=bad)
        assert _jobs(store) == []

    def test_unheld_arxiv_still_errors(
        self, store: Store, handler: PaperHandler
    ) -> None:
        with pytest.raises(NotFound):
            handler.get(id="2401.99999")
        assert _jobs(store) == []

    def test_plain_slug_miss_still_errors(
        self, store: Store, handler: PaperHandler
    ) -> None:
        with pytest.raises(NotFound):
            handler.get(id="no-such-paper-slug")
        assert _jobs(store) == []


# ---------------------------------------------------------------------------
# The job itself
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_registry_resolves_spec(self) -> None:
        spec = get_job_type("paper_ingest")
        assert spec is paper_ingest.SPEC
        assert spec.dispatch is paper_ingest._dispatch
        assert spec.compatible_executors == frozenset({"job_inproc"})

    def test_validate_rejects_a_non_doi(self, store: Store) -> None:
        with pytest.raises(BadInput):
            paper_ingest.validate(store, {"doi": "not-a-doi"})
        paper_ingest.validate(store, {"doi": DOI})


def _dispatch(ctx: Any) -> Any:
    dispatch = paper_ingest.SPEC.dispatch
    assert dispatch is not None
    return dispatch(ctx, paper_ingest.SPEC)


class TestDispatch:
    def test_doi_retired_after_queueing_fails_with_restore_hint(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handler.put(doi=[DOI])
        (job,) = _jobs(store)
        ref_id, _ = store.upsert_stub_paper(
            identifiers=[("doi", DOI)], title="The Requested Paper"
        )
        store.retire_ref(ref_id)
        monkeypatch.setattr(
            paper_ingest, "_s2_lookup", lambda doi: {"title": "The Requested Paper"}
        )
        out: list[tuple[str, dict[str, Any]]] = []
        _dispatch(fake_ctx(store, job["meta"], out))

        [(event, failure)] = out
        assert event == "fail"
        assert failure["failure_class"] == "input"
        assert f"held by retired paper pa{ref_id}" in failure["reason"]
        assert (
            f"{render_verb('edit', 'paper', id=f'pa{ref_id}').removesuffix('}')}"
            in failure["reason"]
        )

    def test_s2_hit_mints_pinned_stub(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: {
                "title": "The Requested Paper",
                "year": 2014,
                "doi": DOI,
                "authors": [{"name": "Author, A."}],
                "s2_id": "abc123",
            },
        )
        out: list = []
        ctx = fake_ctx(store, {"job_type": "paper_ingest", "params": {"doi": DOI}}, out)
        _dispatch(ctx)

        stub = _stub_for_doi(store, DOI)
        assert stub is not None
        assert stub["title"] == "The Requested Paper"
        assert stub["prio"] == 1
        assert stub["meta"].get("prio_by") == "acquire"
        assert stub["meta"].get("oa_requeued")
        assert any(
            ev[0] == "meta" and ev[1].get("paper_ref_id") == stub["id"] for ev in out
        )
        assert not any(ev[0] == "fail" for ev in out)

    def test_registry_fallback_verifies(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paper_ingest, "_s2_lookup", lambda doi: None)
        monkeypatch.setattr(
            paper_ingest,
            "_registry_lookup",
            lambda doi: {
                "title": "Crossref-Verified Paper",
                "year": 2019,
                "doi": DOI,
                "source": "crossref",
                "journal": "JACS",
                "authors": [{"family": "Reg", "given": "I."}],
            },
        )
        out: list = []
        ctx = fake_ctx(store, {"job_type": "paper_ingest", "params": {"doi": DOI}}, out)
        _dispatch(ctx)

        stub = _stub_for_doi(store, DOI)
        assert stub is not None
        assert stub["title"] == "Crossref-Verified Paper"
        assert stub["meta"].get("acquire_registry") == "crossref"
        assert stub["meta"].get("journal") == "JACS"
        assert stub["prio"] == 1
        assert not any(ev[0] == "fail" for ev in out)

    def test_genuine_miss_fails_the_job(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A DOI that resolves nowhere fails the job — the terminal
        record is what the get-side gate reports; no stub litters the
        backlog."""
        monkeypatch.setattr(paper_ingest, "_s2_lookup", lambda doi: None)
        monkeypatch.setattr(paper_ingest, "_registry_lookup", lambda doi: None)
        out: list = []
        ctx = fake_ctx(store, {"job_type": "paper_ingest", "params": {"doi": DOI}}, out)
        _dispatch(ctx)

        assert _stub_for_doi(store, DOI) is None
        fails = [ev for ev in out if ev[0] == "fail"]
        assert fails and "did not resolve" in fails[0][1]["reason"]

    def test_resolver_fault_mints_unverified(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resolver outage is not evidence the DOI is wrong — mint the
        stub marked unverified (mirrors acquire's gr483930 rule)."""
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: (_ for _ in ()).throw(RuntimeError("s2 down")),
        )
        monkeypatch.setattr(
            paper_ingest,
            "_registry_lookup",
            lambda doi: (_ for _ in ()).throw(RuntimeError("crossref down")),
        )
        out: list = []
        ctx = fake_ctx(store, {"job_type": "paper_ingest", "params": {"doi": DOI}}, out)
        _dispatch(ctx)

        stub = _stub_for_doi(store, DOI)
        assert stub is not None
        assert stub["meta"].get("acquire_unverified") is True
        assert stub["prio"] == 1
        assert not any(ev[0] == "fail" for ev in out)

    def test_s2_echo_of_poisoned_cluster_uses_registry_record(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr710828, mirrored from acquire: S2 echoes the DOI back onto a
        mis-merged cluster — the stub must not adopt the cluster's arXiv /
        S2 aliases, and the registry record that established the mismatch
        is reused (the registries are asked exactly once, so a second-ask
        miss cannot fail a job the first ask confirmed)."""
        foreign = "10.9728/dcs.2024.25.7.1847"
        calls: list[str] = []
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: {
                "title": "A Unified Approach to Interpreting Model Predictions",
                "year": 2017,
                "doi": doi,
                "arxiv_id": "1705.07874",
                "s2_id": "442e10a3c6640ded9408622005e3c2a8906ce4c2",
                "authors": [{"name": "Scott M. Lundberg"}],
            },
        )

        def _registry(doi: str) -> dict[str, Any]:
            calls.append(doi)
            return {
                "title": "Exploration of Digital Divide Factors Affecting "
                "Life Satisfaction in Older People: Using Tree-Based "
                "Ensemble Machine Learning and SHAP",
                "authors": [{"given": "Jeong-Seon", "family": "Lee"}],
                "year": 2024,
                "source": "crossref",
            }

        monkeypatch.setattr(paper_ingest, "_registry_lookup", _registry)
        out: list = []
        ctx = fake_ctx(
            store, {"job_type": "paper_ingest", "params": {"doi": foreign}}, out
        )
        _dispatch(ctx)

        stub = _stub_for_doi(store, foreign)
        assert stub is not None
        assert stub["meta"].get("acquire_registry") == "crossref"
        assert stub["title"] == (
            "Exploration of Digital Divide Factors Affecting Life "
            "Satisfaction in Older People: Using Tree-Based Ensemble "
            "Machine Learning and SHAP"
        )
        assert calls == [foreign]
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id_kind FROM ref_identifiers WHERE ref_id = %s",
                (stub["id"],),
            ).fetchall()
        kinds = [r[0] for r in rows]
        assert "doi" in kinds
        assert not any(k in ("arxiv", "s2") for k in kinds)
        assert not any(ev[0] == "fail" for ev in out)

    def test_empty_doi_fails(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out: list = []
        ctx = fake_ctx(
            store, {"job_type": "paper_ingest", "params": {"doi": "  "}}, out
        )
        _dispatch(ctx)
        assert any(ev[0] == "fail" for ev in out)


class TestEndToEnd:
    def test_stub_in_place_means_next_get_resolves(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The loop the gripe wanted: get → queue → (dispatch ran) → get
        finds the held paper through ``ref_identifiers``."""
        handler.get(id=DOI, args={"queue": "bounded"})
        ref_id = _seed_paper(store, slug="ingested2026", doi=DOI)
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert f"pa{ref_id}" in resp.body
        assert "queued ingest job" not in resp.body


# ---------------------------------------------------------------------------
# The bounds on the mint (gr551840 review)
# ---------------------------------------------------------------------------


class TestGetQueueBounds:
    """The review's spend/refusal bounds: the idem key only dedupes ONE
    DOI's retries, so distinct-DOI mints needed a fleet daily cap and a
    per-batch cap; the read-only and retired doors refuse before the
    mint; and the requeue window reads the stamp a REAL dispatch leaves
    (``meta.finished_at``, falling back to the row's own timestamps)."""

    def test_daily_cap_blocks_past_limit(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``PRECIS_GET_DOI_QUEUE_DAILY`` gates get-minted jobs (the
        ``discovered_via='get'`` marker) — past it the get answers the
        plain not-ingested text with the explicit-put hint, and no
        fourth job row exists."""
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "3")
        dois = [f"10.1021/capbound{i}" for i in range(4)]
        for doi in dois[:3]:
            assert (
                "queued ingest job"
                in handler.get(id=doi, args={"queue": "bounded"}).body
            )
        resp = handler.get(id=dois[3], args={"queue": "bounded"})
        assert "daily get-queue cap reached" in resp.body
        assert f"{render_verb('put', 'paper', doi=str(dois[3]))}" in resp.body
        jobs = _jobs(store)
        assert len(jobs) == 3
        assert all(j["meta"].get("discovered_via") == "get" for j in jobs)

    def test_capped_answer_names_the_explicit_resubmit(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr740575: the capped ack must leave a working queue path —
        ``put`` by DOI was itself broken in prod (gr740076), so the
        answer names the same-call resubmit too."""
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        handler.get(id="10.1021/capmsg0", args={"queue": "bounded"})
        resp = handler.get(id="10.1021/capmsg1", args={"queue": "bounded"})
        assert "daily get-queue cap reached" in resp.body
        assert '"queue": "explicit"' in resp.body
        assert 'create {"path": "paper/put", "doi": "10.1021/capmsg1"}' in resp.body

    def test_explicit_resubmit_queues_past_the_daily_cap(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr740575: ``args={'queue': 'explicit'}`` is the deliberate
        lane the review left unbounded — it mints past the spent cap,
        stamped ``discovered_via='get-explicit'`` so it never counts
        toward the implicit lane's bound."""
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "4")
        dois = [f"10.1021/expcap{i}" for i in range(5)]
        for doi in dois[:3]:
            assert (
                "queued ingest job"
                in handler.get(id=doi, args={"queue": "bounded"}).body
            )
        resp = handler.get(id=dois[3], args={"queue": "explicit"})
        assert "queued ingest job" in resp.body
        jobs = _jobs(store)
        assert len(jobs) == 4
        assert jobs[-1]["meta"].get("discovered_via") == "get-explicit"
        # The explicit mint did not count toward the 'get' cap — the
        # fourth implicit mint still fits under cap=4 (only then does
        # the fifth read as capped).
        assert (
            "queued ingest job"
            in handler.get(id=dois[4], args={"queue": "bounded"}).body
        )
        resp = handler.get(id="10.1021/expcap5", args={"queue": "bounded"})
        assert "daily get-queue cap reached" in resp.body

    def test_explicit_batch_resubmit_queues_past_daily_cap(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        handler.get(id="10.1021/expbatch0", args={"queue": "bounded"})
        dois: list[str | int] = [f"10.1021/expbatch{i}" for i in range(1, 3)]
        resp = handler.get(id=dois, args={"queue": "explicit"})
        assert resp.body.count("queued ingest job") == 2
        assert len(_jobs(store)) == 3

    def test_explicit_resubmit_via_find_in_ref(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        handler.get(id="10.1021/expfind0", args={"queue": "bounded"})
        resp = handler.get(id=DOI, q="band gap", args={"queue": "explicit"})
        assert "queued ingest job" in resp.body
        assert len(_jobs(store)) == 2

    def test_explicit_does_not_override_a_recent_failure(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Explicit lifts the spend bound only — a DOI whose last
        attempt failed inside the window still reports that attempt."""
        _mint_terminal_job(store, DOI, finished=datetime.now(UTC))
        resp = handler.get(id=DOI, args={"queue": "explicit"})
        assert len(_jobs(store)) == 1
        assert "not requeueing" in resp.body

    def test_explicit_is_not_a_read_door(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A view get stays a read even with the flag — ``queue`` names
        intent, it does not turn a read into a write; the miss answers
        not held (gr819220)."""
        resp = handler.get(id=DOI, view="bibtex", args={"queue": "explicit"})
        assert "not held" in resp.body
        assert _jobs(store) == []

    def test_batch_over_cap_asks_for_confirmation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr575784/gr575843: a batch of unheld DOIs over
        ``_BATCH_DOI_QUEUE_CAP`` (5) asks for ``confirm_bulk`` up front
        instead of silently minting a partial batch and capping the
        rest one "cap reached" message at a time — nothing queues yet."""
        dois: list[str | int] = [f"10.1021/batchcap{i}" for i in range(7)]
        resp = handler.get(id=dois, args={"queue": "bounded"})
        assert "7 of 7 ids are unheld DOIs" in resp.body
        assert "'confirm_bulk': True" in resp.body
        assert _jobs(store) == []

    def test_batch_over_cap_confirm_bulk_queues_all(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Resubmitting with ``confirm_bulk`` queues every element in
        the one call, past the per-call cap."""
        dois: list[str | int] = [f"10.1021/batchcap{i}" for i in range(7)]
        resp = handler.get(id=dois, args={"queue": "bounded", "confirm_bulk": True})
        assert resp.body.count("queued ingest job") == 7
        assert "cap reached" not in resp.body
        assert len(_jobs(store)) == 7

    @pytest.mark.parametrize("queue", ["explicit", True])
    def test_bulk_confirmation_retains_daily_cap_bypass(
        self,
        store: Store,
        handler: PaperHandler,
        monkeypatch: pytest.MonkeyPatch,
        queue: str | bool,
    ) -> None:
        from ast import literal_eval

        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        dois: list[str | int] = [f"10.1021/explicitbulk{i}" for i in range(7)]
        hint = handler.get(id=dois, args={"queue": queue}).body
        assert _jobs(store) == []
        resubmit = literal_eval(hint.split("with args=", 1)[1].split(" to queue", 1)[0])
        assert resubmit == {"confirm_bulk": True, "queue": "explicit"}
        resp = handler.get(id=dois, args=resubmit)
        assert resp.body.count("queued ingest job") == 7
        assert len(_jobs(store)) == 7

    def test_batch_at_cap_queues_without_confirmation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """At or under the cap, the batch still queues in one call —
        no confirmation needed."""
        dois: list[str | int] = [f"10.1021/batchcap{i}" for i in range(5)]
        resp = handler.get(id=dois, args={"queue": "bounded"})
        assert resp.body.count("queued ingest job") == 5
        assert len(_jobs(store)) == 5

    @pytest.mark.parametrize("confirm_bulk", [False, True])
    def test_read_capability_batch_never_asks_confirm_bulk(
        self, store: Store, handler: PaperHandler, confirm_bulk: bool
    ) -> None:
        """gr790191 review: the over-cap batch pre-scan must not offer
        ``confirm_bulk`` to a read-capability token — the resubmit it
        names reaches ``_queue_doi_ingest``, which refuses every mint
        on the same ``_KIND_GATE`` probe, so the advertised call loops
        a dead resubmit. The batch renders each unheld DOI's plain
        miss, with or without the flag."""
        dois: list[str | int] = [f"10.1021/capbatch{i}" for i in range(7)]
        args: dict[str, Any] = {"queue": "bounded"}
        if confirm_bulk:
            args["confirm_bulk"] = True
        with _capability_gate(("read",)):
            resp = handler.get(id=dois, args=args)
        assert "confirm_bulk" not in resp.body
        assert "queued ingest job" not in resp.body
        assert resp.body.count("not ingested") == 7
        assert _jobs(store) == []

    def test_read_only_scope_gives_old_notfound_no_insert(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``get`` sits in ``READ_ONLY_VERBS`` — under a read scope
        (read-only serve / read-only DB role) the unheld-DOI door
        must not mint: the call keeps the pre-queue NotFound, and no
        job row lands. Every acquire call the miss could name is a
        write the scope refuses, so the hints are gated at build
        (gr790191 review) and the search fallback is the offer."""
        monkeypatch.setattr("precis.runtime.scope.current_scope", lambda: "read")
        with pytest.raises(NotFound, match="not ingested") as excinfo:
            handler.get(id=DOI, args={"queue": "bounded"})
        nxt = excinfo.value.next
        assert isinstance(nxt, list)
        joined = "\n".join(nxt)
        assert "put(" not in joined
        assert "queue" not in joined
        assert 'search {"t": "paper"' in joined
        assert _jobs(store) == []

    def test_denied_opt_in_miss_does_not_repeat_queue_get(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An already-opted-in get whose queue mint the DB refuses (a
        read-only role raises inside ``ensure_queued``) must not echo the
        identical ``args={'queue': 'bounded'}`` call in ``next`` —
        following it loops the same error; the ``put`` mint stays the
        usable door."""

        def _denied(*_a: Any, **_kw: Any) -> None:
            raise psycopg.errors.ReadOnlySqlTransaction("no writes")

        monkeypatch.setattr(paper_ingest, "ensure_queued", _denied)
        with pytest.raises(NotFound, match="not ingested") as excinfo:
            handler.get(id=DOI, args={"queue": "bounded"})
        nxt = excinfo.value.next
        assert isinstance(nxt, list)
        assert nxt[0] == f"{render_verb('put', 'paper', doi=str(DOI))}"
        assert "queue" not in "\n".join(nxt)
        assert _jobs(store) == []

    @pytest.mark.parametrize("scopes", [("read",), ("read:paper",)])
    def test_read_capability_token_neither_hints_nor_mints(
        self, store: Store, handler: PaperHandler, scopes: tuple[str, ...]
    ) -> None:
        """gr790191 review: a read-scoped capability token reaches the
        paper get on a writable serve — the call passes the allow-list
        because ``get`` is a read verb — so the miss must not advertise
        the queue resubmit or either ``put`` mint (all writes the token
        is refused inside), and the opted-in call must not mint the
        ``paper_ingest`` job ``write:paper`` never granted. The search
        fallback stays."""
        with _capability_gate(scopes):
            with pytest.raises(NotFound, match="not ingested") as excinfo:
                handler.get(id=DOI)
            nxt = excinfo.value.next
            assert isinstance(nxt, list)
            joined = "\n".join(nxt)
            assert "put(" not in joined
            assert "queue" not in joined
            assert 'search {"t": "paper"' in joined
            with pytest.raises(NotFound, match="not ingested"):
                handler.get(id=DOI, args={"queue": "bounded"})
        assert _jobs(store) == []

    @pytest.mark.parametrize("view", [None, "abstract"])
    def test_read_capability_miss_offers_only_the_search_fallback(
        self, store: Store, handler: PaperHandler, view: str | None
    ) -> None:
        """gr790191 review round 6 / gr819220: single and
        ``view='abstract'`` misses under a read-capability token name no
        write call — no queueing door and no ``put`` mint — and keep the
        ``search(kind='paper')`` fallback (the viewed miss answers not
        held; the viewless one keeps its NotFound)."""
        with _capability_gate(("read",)):
            if view is None:
                with pytest.raises(NotFound, match="not ingested") as excinfo:
                    handler.get(id=DOI)
                nxt = excinfo.value.next
                assert isinstance(nxt, list)
                joined = "\n".join(nxt)
                assert "put(" not in joined
                assert "queue" not in joined
                assert 'search {"t": "paper"' in joined
            else:
                resp = handler.get(id=DOI, view=view)
                assert "not held" in resp.body
                assert "put(" not in resp.body
                assert "queue" not in resp.body
                assert 'search {"t": "paper"' in resp.body
        assert _jobs(store) == []

    @pytest.mark.parametrize(
        ("scopes", "offers_help"),
        [
            (("read",), False),
            (("write:paper",), False),
            (("write:paper", "read:skill"), True),
        ],
    )
    def test_miss_to_help_link_requires_paper_write_and_skill_read(
        self, scopes: tuple[str, ...], offers_help: bool
    ) -> None:
        """The breadcrumb requires access to both the skill and the write
        the recipe performs (gr819220: a ``write:paper`` caller's own
        miss queues instead of erroring, so the live path never reaches
        this — exercise the hint logic on a raised miss)."""
        from precis.runtime.hints import HintsMixin

        stub = cast(
            Any, SimpleNamespace(hub=SimpleNamespace(kinds={"paper": object()}))
        )
        err = NotFound(f"paper with DOI '{DOI}' not ingested")
        with _capability_gate(scopes):
            HintsMixin._maybe_add_skill_hint(stub, err, "get", {"kind": "paper"})
        joined = (
            "\n".join(err.next) if isinstance(err.next, list) else str(err.next or "")
        )
        assert ("precis-paper-help" in joined) is offers_help

    @pytest.mark.parametrize("size", [5, 7])
    def test_read_capability_batch_miss_offers_only_search(
        self, store: Store, handler: PaperHandler, size: int
    ) -> None:
        """gr790191 review round 6: a batch miss under a read-capability
        token renders each unheld DOI's plain miss with the search
        fallback — no ``put`` request, and at sizes over the cap no
        ``confirm_bulk`` resubmit the token could never satisfy."""
        dois: list[str | int] = [f"10.1021/robatch{i}" for i in range(size)]
        with _capability_gate(("read",)):
            resp = handler.get(id=dois)
        assert resp.body.count("not ingested") == size
        assert "put(" not in resp.body
        assert "queue" not in resp.body
        assert "confirm_bulk" not in resp.body
        assert resp.body.count('search {"t": "paper", "q": "<title>"}') == size
        assert _jobs(store) == []

    def test_write_paper_capability_token_still_queues(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``write:paper`` implies read on the kind, so the bearer's
        plain DOI get mints the job — the ``_KIND_GATE`` probe answers
        inside the allow-list (gr819220: no opt-in needed)."""
        with _capability_gate(("write:paper",)):
            resp = handler.get(id=DOI)
            assert "queued ingest job" in resp.body
        assert len(_jobs(store)) == 1

    def test_write_paper_capability_token_queue_omits_job_link(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr790191 review: ``write:paper`` queues the mint its scope
        covers but grants no ``get(kind='job')`` — the ack keeps the
        ``jo<id>`` receipt and the retry-get guidance and omits the
        job-status link a follow would loop."""
        with _capability_gate(("write:paper",)):
            resp = handler.get(id=DOI, args={"queue": "bounded"})
        job_id = _jobs(store)[0]["id"]
        assert f"queued ingest job jo{job_id}" in resp.body
        assert "retry get in a few minutes" in resp.body
        assert 'get {"path": "job/get"' not in resp.body

    def test_write_paper_capability_token_reuse_omits_job_link(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The reused-job ack gates its link on the same probe."""
        with _capability_gate(("write:paper",)):
            handler.get(id=DOI, args={"queue": "bounded"})
            resp = handler.get(id=DOI, args={"queue": "bounded"})
        job_id = _jobs(store)[0]["id"]
        assert "already queued/running" in resp.body
        assert f"jo{job_id}" in resp.body
        assert 'get {"path": "job/get"' not in resp.body

    def test_write_paper_capability_token_blocked_omits_job_link(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The blocked-job ack keeps the failure receipt inline and
        drops the link the token cannot follow."""
        job_id = _mint_terminal_job(
            store,
            DOI,
            finished=datetime.now(UTC) - timedelta(hours=1),
            error="did not resolve via Semantic Scholar or the DOI registries",
        )
        with _capability_gate(("write:paper",)):
            resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert f"jo{job_id}" in resp.body
        assert "not requeueing" in resp.body
        assert "did not resolve" in resp.body
        assert "retry get later" in resp.body
        assert 'get {"path": "job/get"' not in resp.body

    def test_job_read_capability_token_keeps_job_link(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A token that also holds ``read:job`` gets the status link —
        the gate renders it whenever the follow is allowed."""
        with _capability_gate(("write:paper", "read:job")):
            resp = handler.get(id=DOI, args={"queue": "bounded"})
        job_id = _jobs(store)[0]["id"]
        assert "queued ingest job" in resp.body
        assert f"{render_verb('get', 'job', id=job_id)}" in resp.body

    def test_retired_doi_does_not_queue(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A DOI whose only carrier is a soft-deleted paper answers the
        tombstone ack — ``retire_ref`` leaves the ``ref_identifiers``
        row, the live-only resolve misses, and re-ingesting a deleted
        paper is not the get's call."""
        ref_id = _seed_paper(store, doi=DOI)
        store.retire_ref(ref_id)
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert "deleted paper" in resp.body
        assert "not queueing" in resp.body
        assert f"pa{ref_id}" in resp.body
        assert _jobs(store) == []

    def test_real_dispatch_failure_stamps_finished_at_blocks_requeue(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A genuine miss everywhere fails the real job run —
        ``record_failure`` stamps ``meta.finished_at``/``error`` via the
        STATUS write — and a get inside the window reports that attempt
        instead of minting a second job."""
        monkeypatch.setattr(paper_ingest, "_s2_lookup", lambda doi: None)
        monkeypatch.setattr(paper_ingest, "_registry_lookup", lambda doi: None)
        handler.get(id=DOI, args={"queue": "bounded"})
        assert run_job_inproc_pass(store, limit=1)["claimed"] == 1
        jobs = _jobs(store)
        assert len(jobs) == 1
        meta = jobs[0]["meta"]
        assert meta.get("finished_at")
        assert "did not resolve" in (meta.get("error") or "")
        resp = handler.get(id=DOI, args={"queue": "bounded"})
        assert len(_jobs(store)) == 1
        assert "STATUS:failed" in resp.body
        assert "not requeueing" in resp.body
        assert f"jo{jobs[0]['id']}" in resp.body


class TestExplicitResubmitThroughDispatch:
    """gr740575: the capped ack's advertised resubmit must survive the
    dispatch layer too — the direct-handler tests above bypass both
    gates the flag had to pass: the ``get`` ``ARGS_KEYS`` extras gate
    (``queue`` was undeclared) and the find-in-ref route's own extras
    whitelist (``context`` only)."""

    def test_plain_get_dispatch_accepts_queue_explicit(
        self,
        runtime_with_store: PrecisRuntime,
        store: Store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        runtime_with_store.dispatch(
            "get",
            {
                "kind": "paper",
                "id": "10.1021/disp0",
                "__extras__": {"queue": "bounded"},
            },
        )
        out = runtime_with_store.dispatch(
            "get",
            {
                "kind": "paper",
                "id": "10.1021/disp1",
                "__extras__": {"queue": "explicit"},
            },
        )
        assert "[error" not in out, out
        assert "queued ingest job" in out, out
        jobs = _jobs(store)
        assert len(jobs) == 2
        assert jobs[-1]["meta"].get("discovered_via") == "get-explicit"

    def test_find_in_ref_dispatch_accepts_queue_explicit(
        self,
        runtime_with_store: PrecisRuntime,
        store: Store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``get(kind='paper', id=<doi>, q=…, args={'queue': …})`` is
        routed to ``find_in_ref`` before ``get`` runs — its extras
        whitelist must let the flag through to the one kind whose
        find declares it."""
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        runtime_with_store.dispatch(
            "get",
            {
                "kind": "paper",
                "id": "10.1021/dfind0",
                "__extras__": {"queue": "bounded"},
            },
        )
        out = runtime_with_store.dispatch(
            "get",
            {
                "kind": "paper",
                "id": "10.1021/dfind1",
                "q": "band gap",
                "__extras__": {"queue": "explicit"},
            },
        )
        assert "[error" not in out, out
        assert "queued ingest job" in out, out
        assert len(_jobs(store)) == 2

    def test_find_in_ref_batch_cap_guides_retry(
        self,
        runtime_with_store: PrecisRuntime,
        store: Store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        dois = [f"10.1021/dfindbatch{i}" for i in range(7)]
        request = {
            "kind": "paper",
            "id": dois,
            "q": "band gap",
            "__extras__": {"queue": "explicit"},
        }
        out = runtime_with_store.dispatch("get", request)
        assert out.count("queued ingest job") == 5
        assert out.count("retry capped IDs in batches of at most 5") == 2
        assert 'create {"path": "paper/put"' not in out
        assert len(_jobs(store)) == 5

        out = runtime_with_store.dispatch("get", {**request, "id": dois[5:]})
        assert out.count("queued ingest job") == 2
        assert len(_jobs(store)) == 7

    def test_find_in_ref_queue_refused_on_a_kind_without_the_door(
        self, runtime_with_store: PrecisRuntime
    ) -> None:
        """The extras key is per-kind: a ``find_in_ref`` that never
        declared ``queue`` refuses it instead of silently dropping it."""
        out = runtime_with_store.dispatch(
            "get",
            {
                "kind": "skill",
                "id": "precis-paper-help",
                "q": "ingest",
                "__extras__": {"queue": "explicit"},
            },
        )
        assert "[error:BadInput]" in out, out
        assert "not accepted by skill find-in-ref" in out, out


class TestPutDoiBatch:
    """``put(kind='paper', doi=[...])`` — the bulk-request door (gr772778).

    One ``paper_ingest`` job per DOI, minted with no resolver call on
    the request path, riding the unbounded ``discovered_via='put'``
    lane — the mechanical fix so agents hand the whole DOI list over
    at once instead of pacing single puts themselves."""

    def test_full_schema_mcp_put_accepts_doi_array(
        self,
        store: Store,
        runtime_with_store: PrecisRuntime,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(tools_core, "_runtime", runtime_with_store)
        mcp = FastMCP()
        mcp.add_tool(tools_core.put, structured_output=False)

        result = asyncio.run(mcp.call_tool("put", {"kind": "paper", "doi": [DOI]}))

        assert isinstance(result, list)
        assert any(
            "1 DOI(s): 1 queued" in getattr(block, "text", "") for block in result
        )
        assert [job["meta"]["params"]["doi"] for job in _jobs(store)] == [DOI]

    @pytest.mark.parametrize("can_read_jobs", [False, True])
    def test_queues_one_job_per_doi(
        self, store: Store, handler: PaperHandler, can_read_jobs: bool
    ) -> None:
        dois = ["10.1021/batchput0", "10.1021/batchput1"]
        scopes = ("write:paper", "read:job") if can_read_jobs else ("write:paper",)
        with _capability_gate(scopes):
            resp = handler.put(doi=dois)
            reused = handler.put(doi=dois)
        jobs = _jobs(store)
        assert len(jobs) == 2
        assert {j["meta"]["params"]["doi"] for j in jobs} == set(dois)
        assert all(j["meta"].get("discovered_via") == "put" for j in jobs)
        assert all(j["meta"]["job_type"] == "paper_ingest" for j in jobs)
        assert "2 DOI(s): 2 queued" in resp.body
        for j in jobs:
            assert f"jo{j['id']}" in resp.body
        assert "2 already queued" in reused.body
        for body in (resp.body, reused.body):
            if can_read_jobs:
                assert (
                    f"{render_verb('get', 'job', id=[j['id'] for j in jobs])}" in body
                )
            else:
                assert 'get {"path": "job/get"' not in body
                assert "Retry the paper read in a few minutes." in body

    def test_args_doi_list_is_the_same_door(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.put(args={"doi": ["10.1021/argsbatch0"]})
        assert len(_jobs(store)) == 1
        assert "1 DOI(s): 1 queued" in resp.body

    def test_spellings_dedupe_to_one_job(
        self, store: Store, handler: PaperHandler
    ) -> None:
        resp = handler.put(
            doi=[DOI, f"doi:{DOI}", f"https://doi.org/{DOI}", DOI.upper()]
        )
        assert len(_jobs(store)) == 1
        assert "1 DOI(s): 1 queued" in resp.body

    def test_held_doi_reports_without_minting(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, doi=DOI)
        resp = handler.put(doi=[DOI, "10.1021/batchheld0"])
        jobs = _jobs(store)
        assert len(jobs) == 1
        assert jobs[0]["meta"]["params"]["doi"] == "10.1021/batchheld0"
        assert f"{DOI}  already held — pa{ref_id}" in resp.body
        assert "1 already held" in resp.body

    def test_repeat_call_reuses_the_job(
        self, store: Store, handler: PaperHandler
    ) -> None:
        handler.put(doi=[DOI])
        resp = handler.put(doi=[DOI])
        jobs = _jobs(store)
        assert len(jobs) == 1
        assert "already queued/running" in resp.body
        assert f"jo{jobs[0]['id']}" in resp.body

    def test_held_arxiv_doi_with_only_doi_alias(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, doi=ARXIV_DOI)
        resp = handler.put(doi=[ARXIV_DOI])

        assert f"{ARXIV_DOI.lower()}  already held — pa{ref_id}" in resp.body
        assert _jobs(store) == []

    def test_recent_failure_reports_inline(
        self, store: Store, handler: PaperHandler
    ) -> None:
        job_id = _mint_terminal_job(
            store,
            DOI,
            finished=datetime.now(UTC) - timedelta(hours=1),
            error="did not resolve via Semantic Scholar or the DOI registries",
        )
        resp = handler.put(doi=[DOI])
        assert len(_jobs(store)) == 1
        assert "not requeueing" in resp.body
        assert f"jo{job_id}" in resp.body
        assert "did not resolve" in resp.body

    def test_bad_element_refuses_before_any_mint(
        self, store: Store, handler: PaperHandler
    ) -> None:
        with pytest.raises(BadInput, match="element 1 is not a DOI"):
            handler.put(doi=[DOI, "not-a-doi"])
        assert _jobs(store) == []

    def test_empty_list_refuses(self, store: Store, handler: PaperHandler) -> None:
        with pytest.raises(BadInput, match=r"doi=\[\] is empty"):
            handler.put(doi=[])
        assert _jobs(store) == []

    def test_over_cap_refuses(self, store: Store, handler: PaperHandler) -> None:
        with pytest.raises(BadInput, match="at most 50 DOIs"):
            handler.put(doi=[f"10.1021/overcap{i}" for i in range(51)])
        assert _jobs(store) == []

    @pytest.mark.parametrize(
        "kw",
        [
            {"tags": ["reading-list"]},
            {"title": "Some Title"},
            {"arxiv": "2401.00001"},
            {"identifier": "s2:abc"},
            {"mode": "fetch-si"},
            {"args": {"verify": False}},
            {"args": {"tags": ["reading-list"]}},
        ],
    )
    def test_refuses_other_fields(
        self, store: Store, handler: PaperHandler, kw: dict[str, Any]
    ) -> None:
        """The batch door takes ``doi=[...]`` alone — a combined call
        would silently drop the other field's intent."""
        with pytest.raises(BadInput, match="does not combine"):
            handler.put(doi=[DOI], **kw)
        assert _jobs(store) == []

    def test_does_no_network(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The resolvers are the job dispatch's affair — the put path
        must never call them inline (the ack only mints the rows)."""
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: pytest.fail("put ran the S2 resolver inline"),
        )
        monkeypatch.setattr(
            paper_ingest,
            "_registry_lookup",
            lambda doi: pytest.fail("put ran the DOI registries inline"),
        )
        resp = handler.put(doi=[DOI])
        assert "1 queued" in resp.body

    def test_put_lane_ignores_the_get_daily_cap(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A put batch is the deliberate lane — it mints past a spent
        ``discovered_via='get'`` cap and never counts toward it."""
        monkeypatch.setenv(paper_ingest.GET_DOI_QUEUE_DAILY_ENV, "1")
        handler.get(id="10.1021/putcap0", args={"queue": "bounded"})
        resp = handler.put(doi=[DOI, "10.1021/putcap1"])
        assert "2 DOI(s): 2 queued" in resp.body
        jobs = _jobs(store)
        assert len(jobs) == 3
        assert sum(j["meta"].get("discovered_via") == "get" for j in jobs) == 1

    def test_put_origin_dispatch_tags_stub_put(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stub a put-batch job mints stamps ``discovered-via:put``
        — the tag names the lane the request arrived on."""
        monkeypatch.setattr(
            paper_ingest,
            "_s2_lookup",
            lambda doi: {"title": "T", "year": 2020, "doi": DOI},
        )
        out: list = []
        ctx = fake_ctx(
            store,
            {
                "job_type": "paper_ingest",
                "params": {"doi": DOI},
                "discovered_via": "put",
            },
            out,
        )
        _dispatch(ctx)
        stub = _stub_for_doi(store, DOI)
        assert stub is not None
        with store.pool.connection() as conn:
            tags = conn.execute(
                "SELECT t.value FROM ref_tags rt JOIN tags t "
                "ON t.tag_id = rt.tag_id WHERE rt.ref_id = %s",
                (stub["id"],),
            ).fetchall()
        assert "discovered-via:put" in {t[0] for t in tags}
