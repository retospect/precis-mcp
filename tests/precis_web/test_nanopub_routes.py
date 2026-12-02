"""The /nanopub workbench + the merged claim page's review-and-sign
section: claim forest, interactive doors (approve/sign/signoff), and
exact-bytes TriG serving. ``/nanopub/fi<id>`` is the workbench DEEP LINK
(full workbench, review pane preloaded); the claim content itself lives
at ``/claim/fi<id>`` (nanopub-light-up merge), which content assertions
here hit directly. POST doors stay at ``/nanopub/fi<id>/...``.
Real DB-backed store (the routes run real SQL through the nanopub
mixin + overview/preflight modules)."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.nanopub.keys import generate_keypair
from precis_web.app import create_app
from precis_web.config import WebConfig
from tests.test_nanopub_gates_mint import _payload, _seed_hub, _seed_paper
from tests.workers._helpers import seed_ref


@pytest.fixture
def client(runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def _store(runtime: Any) -> Any:
    return runtime.store


def test_index_is_the_three_pane_tree(client: TestClient, runtime_with_store) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A queue-table claim.", paper, chunk)
    resp = client.get("/nanopub")
    assert resp.status_code == 200
    assert f"fi{hub}" in resp.text
    assert "unminted" in resp.text
    # Hub rows load the review pane. The panes are DIVS in this document,
    # not iframes: every mechanism a framed pane needed (named targets,
    # window.parent reach, ?embed=1 threading, Basic-auth replay into a
    # subframe) is one Safari drops or refuses, and each was a dead click.
    assert f'data-src="/claim/fi{hub}"' in resp.text
    assert 'id="np-review"' in resp.text
    assert 'id="np-paper"' in resp.text
    assert "<iframe" not in resp.text
    # No pane URL carries ?embed=1 any more — a pane asks for chrome-less
    # HTML with a header, so nothing has to be threaded through the URL.
    assert "embed=1" not in resp.text
    # Pane links are driven by the page's own loader. data-pane names the
    # destination; there is no target= to be dropped.
    assert "const loadPane" in resp.text
    assert 'data-pane="np-review"' in resp.text
    assert 'target="np-review"' not in resp.text
    # The anchor href is the workbench deep link (cmd-click keeps the nav
    # context); data-src is what a plain click swaps into the pane.
    assert f'data-pane="np-review" href="/nanopub/fi{hub}"' in resp.text
    assert "a.dataset.src" in resp.text
    # The browser URL follows the review pane, and back/forward work.
    assert "history.pushState" in resp.text
    assert 'window.addEventListener("popstate"' in resp.text
    assert resp.text.count("data-placeholder=") == 2
    # Claim titles wrap to a two-line clamp instead of a one-line truncate
    # (a 500px pane showed only the first few words of a claim sentence).
    assert 'class="np-title' in resp.text
    assert ".np-title" in resp.text
    # Forest rows carry no trusty/artifact-code preview crowding the title.
    assert "font-mono text-xs text-fg-faint shrink-0" not in resp.text
    # The old tree URL redirects home.
    tree = client.get("/nanopub/tree", follow_redirects=False)
    assert tree.status_code == 307 and tree.headers["location"] == "/nanopub"
    # /nanopub/fi<id> is the workbench DEEP LINK: the full workbench with
    # the review pane preloaded on that claim (nav + tree included).
    deep = client.get(f"/nanopub/fi{hub}", follow_redirects=False)
    assert deep.status_code == 200
    # The preload is an URL the shell swaps in on load, not an iframe src;
    # the bare index has none.
    assert f'data-preload="/claim/fi{hub}"' in deep.text
    assert "data-preload=" not in resp.text
    assert 'id="np-review"' in deep.text


@pytest.mark.parametrize("source_handle", [None, "fb²"])
def test_stored_conflict_visible_before_approval_without_blocking(
    client: TestClient,
    runtime_with_store,
    monkeypatch: pytest.MonkeyPatch,
    source_handle: str | None,
) -> None:
    """A worker-shaped opposing-claim edge is advice before freeze, not a veto."""
    import json

    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub
    from precis.utils.handle_registry import format_handle

    _stub_dedup_judge(monkeypatch)
    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    title = "DFT finds the anisotropy can reach a 400:1 ratio."
    hub = _seed_hub(store, title, paper, chunk)
    opposition = "DFT finds the anisotropy does not reach a 400:1 ratio."
    opponent = mint_hub(store, CanonicalClaim(sentence=opposition, scope={}))
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0",
            (opponent,),
        ).fetchone()
    assert row is not None
    store.add_link(
        src_ref_id=opponent,
        dst_ref_id=hub,
        relation="disputes",
        meta={
            "source_handle": source_handle
            or format_handle("finding", int(row[0]), chunk=True),
            "support": "no",
            "support_reason": "reports the opposite outcome <unreviewed>",
            "via": "conflict_search",
        },
    )

    response = client.get(f"/claim/fi{hub}")
    assert response.status_code == 200, response.text
    assert "Recorded support verdict: no (advisory)" in response.text
    assert "Reason: reports the opposite outcome &lt;unreviewed&gt;" in response.text
    if source_handle is None:
        assert f"“{opposition}”" in response.text
    else:
        assert "No passage pinned on the disputes edge." in response.text
        assert f"“{opposition}”" not in response.text
    assert response.text.index("Recorded support verdict") < response.text.index(
        f'action="/nanopub/fi{hub}/approve"'
    )
    assert store.nanopub_publish_row(hub) is None

    approved = client.post(
        f"/nanopub/fi{hub}/approve",
        data={"title": title, "payload": json.dumps(_payload(chunk, sha))},
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    assert store.nanopub_publish_row(hub).state == "reviewed"


def test_an_htmx_request_gets_the_chromeless_fragment(
    client: TestClient, runtime_with_store
) -> None:
    """A workbench pane asks for a claim with a header, not a URL flag.

    Branching on ``HX-Request`` rather than on ``?embed=1`` (or a distinct
    /fragment URL) is what keeps the permalink resolvers working: /c/<handle>
    and /r/paper/<id> 303 INTO the claim and paper routes, and the browser
    replays the header across a same-origin redirect where a query param
    would have to be threaded by hand through every hop.
    """
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "An embedded claim.", paper, chunk)
    full = client.get(f"/claim/fi{hub}")
    frag = client.get(f"/claim/fi{hub}", headers={"HX-Request": "true"})
    assert "<header" in full.text
    assert "<header" not in frag.text
    assert "<html" not in frag.text
    # Same content either way — the fragment IS the full page's body.
    assert "An embedded claim." in frag.text
    assert "An embedded claim." in full.text
    # The paper reader answers the same way, and drops its own <script src>
    # in pane mode (the shell loads paper-viewer.js once).
    paper_frag = client.get(f"/papers/{paper}", headers={"HX-Request": "true"})
    assert "<header" not in paper_frag.text
    assert "/static/paper-viewer.js" not in paper_frag.text
    assert "/static/paper-viewer.js" in client.get(f"/papers/{paper}").text
    # ?embed=1 is gone: it must not suppress the chrome any more. (Not an
    # exact-text compare — each render mints fresh popover ids.)
    assert "<header" in client.get(f"/claim/fi{hub}?embed=1").text
    # The named-window opener still rides EVERY page — it serves
    # target="precis-paper" links outside the workbench (the smartdraft
    # reader, a claim page in its own tab), where Safari silently drops an
    # <a target="name"> navigation to a window that doesn't exist yet.
    assert "window.open(a.href, t)" in full.text
    assert 'window.open(a.href, "_blank")' in full.text
    # …but it no longer knows anything about pane names.
    assert "np-review" not in full.text


def test_a_grounding_tables_math_reaches_the_client_and_gets_typeset(
    client: TestClient, runtime_with_store
) -> None:
    r"""A quoted paper table's inline math survives to the browser as raw
    TeX inside a ``.tex-scope``, and the workbench typesets it after a swap.

    Server-side rendering deliberately leaves ``$…$`` alone — KaTeX runs in
    the browser — so the only thing that can typeset a cell is
    base.html.j2's ``renderTexScopes``, which fires on DOMContentLoaded and
    on ``htmx:afterSwap``. A pane's plain ``innerHTML`` assignment triggers
    neither, which left a table of ``$Y_{\rm arm}$`` headers reading as
    literal TeX on the workbench deep link.
    """
    store = _store(runtime_with_store)
    table = (
        "| material | $Y_{\\rm arm}$ | $Y_{zig}$ |\n"
        "| --- | --- | --- |\n"
        "| graphene | 1.02 | 1.11 |\n"
    )
    paper, chunk, _sha = _seed_paper(store, chunk_text=table)
    hub = _seed_hub(store, "A claim grounded in a table.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    # The recovered table is a real <table>, and the header cell's formula
    # is passed through verbatim — no <sub>/<em> mangling of the TeX.
    assert "<table" in resp.text
    assert "$Y_{\\rm arm}$" in resp.text
    assert 'class="tex-scope' in resp.text
    # …and the workbench re-runs KaTeX over whatever it swapped into a pane.
    assert "window.renderTexScopes(node)" in client.get(f"/nanopub/fi{hub}").text


def test_a_swapped_fragments_own_scripts_still_run(
    client: TestClient, runtime_with_store
) -> None:
    """The claim fragment carries the script that wires its evidence DAG,
    and the workbench re-executes it after a swap.

    An inline ``<script>`` inserted via ``innerHTML`` is inert per the HTML
    spec. A framed pane was a real document whose scripts ran on load, so
    de-iframing left the DAG's boxes with no click handler — they opened
    nothing. The script is function-scoped for the same reason: re-running
    a top-level ``const NP_DETAIL`` on the next swap would throw.
    """
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A claim with a DAG.", paper, chunk)
    frag = client.get(f"/claim/fi{hub}", headers={"HX-Request": "true"})
    assert "<script" in frag.text
    assert "NP_DETAIL" in frag.text and "np-node" in frag.text
    # Function-scoped, so a second swap into the same pane redeclares nothing.
    assert "(function () {" in frag.text
    assert "})();" in frag.text
    shell = client.get("/nanopub")
    assert "const runScripts" in shell.text
    assert "runScripts(node)" in shell.text
    # gr266043: script[src] executes once per src workbench-wide — re-running
    # it every swap would re-fetch + re-register; skipping it outright would
    # silently never run a fresh fragment's script.
    assert "ranScriptSrcs" in shell.text


def test_pane_swap_initialises_alpine_exactly_once(client: TestClient) -> None:
    """gr345400: a bare ``innerHTML`` + ``initTree`` initialises every
    x-data component in the fragment twice (Alpine's own MutationObserver
    queues the same nodes). Every pane load goes through ``swapPane``,
    which pauses the observer around the replace (``mutateDom``) and runs
    the old tree's cleanups first (``destroyTree``) — smartdraft's fix for
    gr335590."""
    shell = client.get("/nanopub").text
    assert "const swapPane" in shell
    assert "window.Alpine.destroyTree(pane)" in shell
    assert "window.Alpine.mutateDom(() => { pane.innerHTML = html; })" in shell
    # No pane assigns innerHTML and then calls afterSwap by hand any more.
    assert "pane.innerHTML = html; afterSwap(pane)" not in shell
    assert shell.count("swapPane(pane, html)") == 2
    # The failure fallbacks go through the same door (reviewer finding on
    # gr345400: a failed reload leaked the previous pane's Alpine scope).
    assert shell.count('swapPane(pane, \'<p class="np-hint">') == 2
    assert "pane.innerHTML = '<p" not in shell


def test_hub_page_shows_state_and_action(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A reviewable claim.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "A reviewable claim." in resp.text
    assert "Approve" in resp.text  # unminted → approve action
    # Routing by DESTINATION now lives in the workbench itself, because the
    # panes are its own divs: paper-destined links (a precis-paper target,
    # /papers/, and the permalink resolvers /c/<handle> and /r/paper/<id>,
    # which 303 onto a document) swap the paper pane; claim links swap the
    # review pane. Nothing is emitted onto the claim page to make this work.
    workbench = client.get("/nanopub")
    assert 'u.pathname.startsWith("/papers/")' in workbench.text
    assert 'u.pathname.startsWith("/c/")' in workbench.text
    assert 'u.pathname.startsWith("/r/paper/")' in workbench.text
    assert 'u.pathname.startsWith("/claim/")' in workbench.text
    assert 'target === "precis-paper"' in workbench.text
    # The claim page carries no pane-routing script of its own — that
    # duplication (routing on claim pages only) is what left the paper
    # pane's own pa/pc links dead.
    assert "np-paper" not in resp.text
    # Non-hub → the claim page's own friendly "no claim hub" stub (200),
    # not a 404 — the merged page's degrade-gracefully policy, not an error.
    other = _seed_paper(store)[0]
    resp = client.get(f"/claim/fi{other}")
    assert resp.status_code == 200
    assert "No claim hub" in resp.text


def test_no_page_reaches_across_a_frame_boundary(
    client: TestClient, runtime_with_store
) -> None:
    """The whole class of cross-frame mechanism is gone, not just its bugs.

    Framed panes needed named-target navigation, ``window.parent`` reach,
    and a self-correcting placement pass to undo misroutes (gr264349 —
    a claim landing in the paper pane read as the review column
    duplicated). None of it survives a single-document workbench, and this
    pins that none of it comes back.
    """
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A misrouted claim.", paper, chunk)
    pages = [
        client.get("/nanopub"),
        client.get(f"/nanopub/fi{hub}"),
        client.get(f"/claim/fi{hub}"),
        client.get(f"/papers/{paper}"),
    ]
    for page in pages:
        assert "window.parent" not in page.text
        assert "window.name" not in page.text
        assert "about:blank" not in page.text
        assert "srcdoc" not in page.text
    # The workbench itself frames nothing at all now. (The one iframe that
    # legitimately remains is the vendored pdf.js viewer on the paper
    # reader, and only when a PDF is actually on disk — the seeded paper
    # here has none, so test_papers_nav.py pins that one.)
    assert "<iframe" not in client.get("/nanopub").text


def test_approve_prefill_suggests_quote_and_unique_snip(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A prefilled claim.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    # The candidate quote is the first citation-marker-free sentence of
    # the grounding chunk ("Tensorial analysis." is too short), and the
    # snip is a validated-unique token window — not empty placeholders.
    assert "This anisotropy can reach a 400:1 ratio" in resp.text
    assert "this anisotropy can reach a 400 1 ratio" in resp.text


def test_prefill_doi_comes_from_ref_identifiers(
    client: TestClient, runtime_with_store
) -> None:
    """DOIs live in ``ref_identifiers(id_kind='doi')`` — in prod,
    ``refs.meta['doi']`` is a legacy spot 3 of ~33k papers carry. The
    evidence bundle must read the identifiers table or every prefill
    passage ships ``"doi": ""`` and the mint gate (which refuses
    DOI-less passages) blocks publishing entirely."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store, doi="10.5555/regress.1")
    hub = _seed_hub(store, "A doi-carrying claim.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    # The approve prefill's passage carries the identifiers-table DOI…
    assert "10.5555/regress.1" in resp.text
    # …and so does the evidence DAG's source-node DOI link.
    assert "https://doi.org/10.5555/regress.1" in resp.text


def test_prefill_doi_falls_back_to_legacy_meta(
    client: TestClient, runtime_with_store
) -> None:
    """The 3-of-33k prod shape: no identifiers row, DOI parked on
    ``refs.meta['doi']``. The fallback must still surface it."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM ref_identifiers WHERE ref_id=%s AND id_kind='doi'",
            (paper,),
        )
        conn.execute(
            "UPDATE refs SET meta = coalesce(meta, '{}'::jsonb) || "
            "jsonb_build_object('doi', '10.9999/legacy.7') WHERE ref_id=%s",
            (paper,),
        )
    hub = _seed_hub(store, "A legacy-doi claim.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "10.9999/legacy.7" in resp.text


def test_prefill_carries_the_sec_anchor_for_an_edgar_source(
    client: TestClient, runtime_with_store
) -> None:
    """An edgar-grounded hub's approve prefill names the filing's archive
    URL + accession, so a hub approved through the form is anchored."""
    from tests.test_nanopub_non_paper_sources import _seed_non_paper_source

    store = _store(runtime_with_store)
    ref_id, chunk = _seed_non_paper_source(store, "edgar", slug="0000320193-23-000106")
    hub = _seed_hub(store, "A filing-grounded claim.", ref_id, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    payload_field = resp.text.split('<textarea name="payload"', 1)[1]
    payload_field = payload_field.split("</textarea>", 1)[0]
    assert (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/"
        in payload_field
    )
    assert "0000320193-23-000106" in payload_field


def test_prefill_covers_derived_from_lineage_anchor(
    client: TestClient, runtime_with_store
) -> None:
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    store = _store(runtime_with_store)
    paper, _chunk, _sha = _seed_paper(store)
    hub = mint_hub(
        store, CanonicalClaim(sentence="A lineage-grounded claim.", scope={})
    )
    # No inbound evidence edge — the ONLY grounding is the outbound
    # lineage pin (dst_pos resolves to the chunk), fi19981's shape.
    store.add_link(src_ref_id=hub, dst_ref_id=paper, relation="derived-from", dst_pos=0)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "This anisotropy can reach a 400:1 ratio" in resp.text


def test_prefill_skips_heading_residue_and_ranks_by_claim(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(
        store,
        chunk_text=(
            "**1. Introduction**\n\nThe debate over such matters remains deeply "
            "contentious among practitioners. The anisotropy ratio doubles "
            "roughly every two years in layered crystals."
        ),
    )
    hub = _seed_hub(store, "Anisotropy ratio doubles every two years.", paper, chunk)
    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    # The heading fragment is disqualified and the claim-relevant sentence
    # beats the earlier meta-discourse one — scoped to the approve
    # textarea's suggested payload (what this ranks/derives); the
    # withheld-edges panel elsewhere on the page shows the RAW grounding
    # passage verbatim by design (gr353764), heading residue and all, so
    # a whole-page assertion would false-fail on that unrelated feature.
    payload_field = resp.text.split('<textarea name="payload"', 1)[1]
    payload_field = payload_field.split("</textarea>", 1)[0]
    assert "The anisotropy ratio doubles roughly every two years" in payload_field
    assert "Introduction**" not in payload_field


def _seed_hypothesis(
    store: Any, sentence: str, motivator_ref: int, motivator_chunk: int
) -> tuple[int, int]:
    """A minted hypothesis hub (via the real ``put(hypothesis=True, …)``
    door), plus a second motivating paper. Returns ``(hub, other_paper)``.

    ``sentence`` must lint clean — the door runs `check_claim_sentence`
    before it writes anything, so it needs an evidence verb AND an
    epistemic-mode token or nothing is minted at all.
    """
    from precis.dispatch import Hub
    from precis.handlers.finding import FindingHandler

    other = seed_ref(store, title="A second motivating paper", kind="paper")
    resp = FindingHandler(hub=Hub(store=store)).put(
        title=sentence,
        hypothesis=True,
        motivation="Both sources attribute the effect to the same mechanism; "
        "the transfer here is untested.",
        testable_by="an experiment discriminating the two candidate mechanisms",
        motivated_by=[f"pc{motivator_chunk}", f"pa{other}"],
        llm_models=["test-model"],
    )
    hub = int(resp.body.split("fi", 1)[1].split()[0])
    return hub, other


def test_approve_prefill_uses_the_proposed_payload_for_a_hypothesis(
    client: TestClient, runtime_with_store
) -> None:
    """A human opening ``/claim/fi<id>`` for an agent-proposed hypothesis
    finds the approve textarea already filled in from
    ``refs.meta.proposed_payload`` — not the ordinary passage-candidate
    derivation (a hypothesis has no grounding chunks to derive from)."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub, _other = _seed_hypothesis(
        store, "DFT predicts a 12% modulus rise under uniaxial strain.", paper, chunk
    )

    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    # Quotes are autoescaped in the textarea (test_approve_gate_failure_is_a_400
    # precedent) — assert on quote-free content from the parked payload.
    assert "the transfer here is untested" in resp.text
    assert "an experiment discriminating the two candidate mechanisms" in resp.text


def test_approve_prefill_frozen_payload_wins_over_proposed(
    client: TestClient, runtime_with_store
) -> None:
    """Once a publish row carries a frozen ``grounding`` payload, it still
    wins over the parked proposal — the proposal is a starting point, not a
    ledger. The approve-form textarea only renders while the row is still
    ``candidate`` (state 'reviewed'+ swaps the whole action panel to Sign),
    so this writes ``grounding`` directly rather than going through
    ``nanopub_approve`` (which also flips the state)."""
    from psycopg.types.json import Jsonb

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub, _other = _seed_hypothesis(
        store, "Raman shows a G-band shift in the annealed films.", paper, chunk
    )
    row = store.nanopub_create_publish_row(hub, artifact_type="hypothesis")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE nanopub_publish SET grounding = %s WHERE id = %s",
            (Jsonb({"passages": [], "fields": {}, "frozen-marker": True}), row.id),
        )

    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "frozen-marker" in resp.text
    # The proposed payload's motivation prose is gone — the frozen payload
    # fully replaced it in the textarea.
    assert "the transfer here is untested" not in resp.text


def test_claim_page_labels_a_proposed_hub_hypothesis(
    client: TestClient, runtime_with_store
) -> None:
    """`bundle.artifact_type` can only ever be ``claim``/``composite``
    (:func:`precis.nanopub.evidence.load_bundle`) — the DAG's hub-node
    label reads the durable meta marker instead, so a proposed hypothesis
    with no publish row yet still shows up as one."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub, _other = _seed_hypothesis(
        store, "TEM observes lattice fringes at the junction interface.", paper, chunk
    )

    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "hypothesis · unminted" in resp.text


def test_approve_sign_and_serve_trig(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    import json

    store = _store(runtime_with_store)
    priv, _pub = generate_keypair(2048)
    monkeypatch.setenv("NANOPUB_BOT_PRIVATE_KEY", priv)
    paper, chunk, sha = _seed_paper(store)
    hub = _seed_hub(store, "DFT finds the web-signed claim holds.", paper, chunk)

    resp = client.post(
        f"/nanopub/fi{hub}/approve",
        data={
            "title": "DFT finds the web-signed claim holds.",
            "payload": json.dumps(_payload(chunk, sha)),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert store.nanopub_publish_row(hub).state == "reviewed"

    resp = client.post(f"/nanopub/fi{hub}/sign", follow_redirects=False)
    assert resp.status_code == 303
    row = store.nanopub_publish_row(hub)
    assert row.state == "signed" and row.trusty_uri

    code = row.trusty_uri.rsplit("/", 1)[-1]
    trig = client.get(f"/np/{code}")
    assert trig.status_code == 200
    assert trig.headers["content-type"].startswith("application/trig")
    artifact = store.nanopub_artifact(row.artifact_id)
    assert trig.content == artifact.trig_bytes  # the exact frozen bytes
    assert client.get("/np/RAnope").status_code == 404
    # LIKE-wildcard probe: a bare '%' must 404, never match "any artifact".
    assert client.get("/np/%25").status_code == 404


def test_attesting_sign_refuses_without_an_account_orcid(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    """``attest=1`` with nobody signed in is a stop, not a bot signature.

    An attestation names a person. This app runs with the gate off, so
    there is no account and therefore no iD to attribute the claim to —
    the same refusal a signed-in user with an empty ``/account`` ORCID
    field gets.
    """
    import json

    store = _store(runtime_with_store)
    priv, _pub = generate_keypair(2048)
    monkeypatch.setenv("NANOPUB_ATTESTING_PRIVATE_KEY", priv)
    monkeypatch.setenv(
        "NANOPUB_ATTESTING_ORCID", "https://orcid.org/0000-0002-1825-0097"
    )
    paper, chunk, sha = _seed_paper(store)
    title = "DFT finds the unattributed claim holds."
    hub = _seed_hub(store, title, paper, chunk)
    approved = client.post(
        f"/nanopub/fi{hub}/approve",
        data={"title": title, "payload": json.dumps(_payload(chunk, sha))},
        follow_redirects=False,
    )
    assert approved.status_code == 303

    resp = client.post(f"/nanopub/fi{hub}/sign", data={"attest": "1"})
    assert resp.status_code == 400
    assert "ORCID" in resp.text
    # Refused before the key was opened: the row is untouched, so the
    # claim can still be signed once an identity exists.
    assert store.nanopub_publish_row(hub).state == "reviewed"


def test_claim_page_shows_review_section_with_publish_row(
    client: TestClient, runtime_with_store
) -> None:
    """The merged ``/claim/fi<id>`` page (not ``/nanopub/fi<id>``) carries
    the review-and-sign section: state header, frozen ladder, DAG, and the
    publish-row panel — for a hub that already has a publish row, not just
    a fresh unminted one."""
    import json

    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    hub = _seed_hub(
        store, "DFT finds the claim-page-reviewed claim holds.", paper, chunk
    )

    resp = client.post(
        f"/nanopub/fi{hub}/approve",
        data={
            "title": "DFT finds the claim-page-reviewed claim holds.",
            "payload": json.dumps(_payload(chunk, sha)),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/claim/fi{hub}"

    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert 'id="review"' in resp.text
    assert "Review &amp; sign" in resp.text
    assert "reviewed" in resp.text
    assert "frozen: string" in resp.text
    assert (
        "DFT finds the claim-page-reviewed claim holds." in resp.text
    )  # approved title
    assert 'name="attest"' in resp.text  # the Sign action's form


def test_claim_page_shows_maturity_ladder_and_full_gate_list(
    client: TestClient, runtime_with_store
) -> None:
    """The flow graph (candidate → … → published, left to right, hover
    tips) tops the claim page, and the Gates panel lists EVERY gate with
    a status — not just failures: mint gates read passed the moment the
    state left candidate (approve refuses on any violation), preflight
    checks read the live issue list."""
    import json

    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    hub = _seed_hub(store, "DFT finds the ladder claim holds.", paper, chunk)

    resp = client.get(f"/claim/fi{hub}")
    assert 'aria-label="claim maturity"' in resp.text
    for step in ("candidate", "reviewed", "signed", "anchored", "published"):
        assert step in resp.text
    # Hovering the reviewed rung explains what approve checked.
    assert "EVERY Layer-A mint gate ran and passed" in resp.text
    # The gates panel names both groups and the individual gates…
    assert "Publish preflight (live)" in resp.text
    assert "[primary-source]" in resp.text
    assert "[quote-verbatim]" in resp.text
    assert "[withheld-edge]" in resp.text
    # …and pre-approve the mint gates are a live DRY-RUN against the
    # current sentence + prefilled grounding — real per-gate standing
    # ("how does this candidate stack up?"), not a wall of pending; only
    # the publish-preflight rows stay pending (○) until a row exists.
    assert "Mint gates — live dry-run" in resp.text
    assert "passing (dry-run)" in resp.text
    assert "✓" in resp.text
    assert "○" in resp.text
    # The dry-run ran against the REAL prefilled grounding (quote + snip
    # derived from the seeded chunk), so this well-grounded hub shows no
    # failing gate at all — an empty/wrong payload would red grounding
    # and schema-lint here.
    assert "✖" not in resp.text

    approved = client.post(
        f"/nanopub/fi{hub}/approve",
        data={
            "title": "DFT finds the ladder claim holds.",
            "payload": json.dumps(_payload(chunk, sha)),
        },
        follow_redirects=False,
    )
    assert approved.status_code == 303
    resp = client.get(f"/claim/fi{hub}")
    # Reviewed: the dry-run framing is gone — every mint gate reads
    # passed for real (✓, "run at approve") and the live preflight still
    # blocks on state (not anchored yet) — the summary says so.
    assert "Mint gates (run at approve)" in resp.text
    assert "Mint gates — live dry-run" not in resp.text
    assert "passing (dry-run)" not in resp.text
    assert "✓" in resp.text
    assert "blocking" in resp.text


def test_approve_gate_failure_is_a_400_not_a_500(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A gate-failing claim.", paper, chunk)
    resp = client.post(
        f"/nanopub/fi{hub}/approve",
        data={"title": "", "payload": '{"passages": [], "hand-trimmed-marker": 1}'},
        follow_redirects=False,
    )
    assert resp.status_code == 400  # no-source-no-atom gate fires
    # The refusal re-renders the form with the reviewer's edits intact —
    # a gate failure must not eat a hand-trimmed payload. (Quotes are
    # autoescaped in the textarea, so assert on a quote-free marker.)
    assert "hand-trimmed-marker" in resp.text
    assert "✖" in resp.text  # the violation banner
    assert f"/nanopub/fi{hub}/approve" in resp.text  # the form is back


def test_signoff_door_from_the_web(client: TestClient, runtime_with_store) -> None:
    from precis.nanopub.preflight import withheld_edges

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A signoff claim.", paper, chunk)
    edges = withheld_edges(store, hub)
    assert len(edges) == 1
    # Note required — refused loudly.
    resp = client.post(
        f"/nanopub/fi{hub}/signoff/{edges[0].link_id}",
        data={"note": " "},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/nanopub/fi{hub}/signoff/{edges[0].link_id}",
        data={"note": "read it, checks out"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert withheld_edges(store, hub) == []


def test_withheld_row_carries_its_passage_and_wraps_full_width(
    client: TestClient, runtime_with_store
) -> None:
    """gr353764: a withheld-edge row must show the pinned chunk handle and
    a quoted excerpt of its grounding passage (the same one the evidence
    view renders), not just relation+paper — and the panel must sit at
    full content width, not squeezed into the DAG/side-panel grid's
    lg:col-span-2 slice. gr264778: the row's own note/sign-off/remove
    controls must wrap (flex-wrap), like the sibling 'Add evidence edge'
    form already does, instead of overflowing a narrow pane."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A withheld-passage claim.", paper, chunk)

    resp = client.get(f"/claim/fi{hub}")
    assert resp.status_code == 200
    assert "Withheld evidence edges (1)" in resp.text
    # the pinned chunk handle (real pc<chunk_id>, not the paper's ref id)…
    assert f"pc{chunk}" in resp.text
    # …and its verbatim grounding passage, quoted.
    assert "Tensorial analysis." in resp.text
    # the control row wraps at narrow widths.
    assert "flex flex-wrap items-center gap-2" in resp.text
    # the panel is a sibling of the DAG/side-panel grid, not nested in
    # its lg:col-span-2 slice: "Add evidence edge" (still inside that
    # slice) now closes BEFORE "Withheld evidence edges" opens, whereas
    # pre-fix the withheld panel sat inside the slice ahead of it.
    assert resp.text.index("Add evidence edge") < resp.text.index(
        "Withheld evidence edges"
    )


def test_evidence_add_and_remove_doors(client: TestClient, runtime_with_store) -> None:
    from precis.nanopub.preflight import withheld_edges

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A curated claim.", paper, chunk)
    paper2, chunk2, _sha2 = _seed_paper(store)

    resp = client.post(
        f"/nanopub/fi{hub}/evidence/add",
        data={
            "source": f"pa{paper2}",
            "chunk": f"pc{chunk2}",
            "relation": "corroborates",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    edges = withheld_edges(store, hub)
    assert len(edges) == 2  # seeded edge + the new one, both un-vouched
    new = next(e for e in edges if e.paper_ref_id == paper2)

    resp = client.post(
        f"/nanopub/fi{hub}/evidence/{new.link_id}/remove", follow_redirects=False
    )
    assert resp.status_code == 303
    assert [e.paper_ref_id for e in withheld_edges(store, hub)] == [paper]
    # Gone means gone — a second remove is a 400, not a silent 303.
    resp = client.post(
        f"/nanopub/fi{hub}/evidence/{new.link_id}/remove", follow_redirects=False
    )
    assert resp.status_code == 400

    # Junk source and a chunk from the wrong paper refuse with 400.
    for data in (
        {"source": "nope", "relation": "corroborates"},
        {"source": f"pa{paper2}", "chunk": f"pc{chunk}", "relation": "corroborates"},
    ):
        resp = client.post(
            f"/nanopub/fi{hub}/evidence/add", data=data, follow_redirects=False
        )
        assert resp.status_code == 400


def test_evidence_add_accepts_a_pw_pathway_source(
    client: TestClient, runtime_with_store
) -> None:
    """``pw<id>`` parses beside pa/pt and routes to the same
    attach_evidence door — the edge lands, and a refusal (e.g. a pathway
    whose trust summary reports no available barrier) surfaces its text
    on the page rather than a bare 400."""
    from tests.test_taproot_hub import _seed_pathway

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A compute-backed claim.", paper, chunk)
    pathway = _seed_pathway(store, slug="web-rx-aaa111", content_key="sha-aaa111")

    resp = client.post(
        f"/nanopub/fi{hub}/evidence/add",
        data={"source": f"pw{pathway}", "relation": "corroborates"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT relation, meta->>'tier' FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s",
            (pathway, hub),
        ).fetchone()
    assert row == ("corroborates", "computed")

    # Refusals carry the door's own text — here the trust-summary guard.
    untrusted = _seed_pathway(
        store,
        slug="web-rx-bbb222",
        content_key="sha-bbb222",
        barrier_available=False,
    )
    resp = client.post(
        f"/nanopub/fi{hub}/evidence/add",
        data={"source": f"pw{untrusted}", "relation": "corroborates"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "barrier.available" in resp.text


def test_tree_nests_conjunct_atom_under_composite(
    client: TestClient, runtime_with_store
) -> None:
    from precis.nanopub.overview import hub_tree
    from precis.taproot.hub import link_claims

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    composite = _seed_hub(store, "A composite tree claim.", paper, chunk)
    paper2, chunk2, _sha2 = _seed_paper(store)
    atom = _seed_hub(store, "An atomic tree claim.", paper2, chunk2)
    assert link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )

    roots = hub_tree(store)
    root_ids = {n.row.ref_id for n in roots}
    assert composite in root_ids and atom not in root_ids  # atom is nested
    node = next(n for n in roots if n.row.ref_id == composite)
    assert [c.row.ref_id for c in node.children] == [atom]
    assert node.children[0].relation == "conjunct-of"
    # Evidence papers hang as leaves on both nodes.
    assert {e.relation for e in node.evidence} == {"corroborates"}
    assert node.children[0].evidence

    resp = client.get("/nanopub")
    assert resp.status_code == 200
    assert f"fi{composite}" in resp.text and f"fi{atom}" in resp.text
    assert "A composite tree claim." in resp.text
    # Evidence leaves target the paper pane via the paper reader, not the
    # kindless /refs/<id> shape (which 400s).
    assert f'data-src="/papers/{paper}"' in resp.text
    assert f"/refs/{paper}" not in resp.text
    # Both hubs load the review pane.
    assert f'data-src="/claim/fi{composite}"' in resp.text
    assert f'data-src="/claim/fi{atom}"' in resp.text


def test_tree_cycle_is_cut_not_recursed(client: TestClient, runtime_with_store) -> None:
    from precis.taproot.hub import link_claims

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    a = _seed_hub(store, "Cycle claim A.", paper, chunk)
    paper2, chunk2, _sha2 = _seed_paper(store)
    b = _seed_hub(store, "Cycle claim B.", paper2, chunk2)
    assert link_claims(store, from_hub_ref_id=a, to_hub_ref_id=b, relation="refines")
    assert link_claims(store, from_hub_ref_id=b, to_hub_ref_id=a, relation="refines")

    resp = client.get("/nanopub")  # must terminate, not recurse forever
    assert resp.status_code == 200
    assert f"fi{a}" in resp.text and f"fi{b}" in resp.text


def _seed_draft(store: Any, title: str = "A citing draft") -> int:
    return seed_ref(store, title=title, kind="draft")


def test_draft_filter_scopes_forest_and_tally(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    cited = _seed_hub(store, "A cited-by-draft claim.", paper, chunk)
    paper2, chunk2, _sha2 = _seed_paper(store)
    uncited = _seed_hub(store, "An uncited claim.", paper2, chunk2)
    draft = _seed_draft(store)
    # sync_draft_links' own shape: a chunk-grounded outbound cites edge,
    # draft --cites--> hub.
    store.add_link(src_ref_id=draft, dst_ref_id=cited, relation="cites")

    unfiltered = client.get("/nanopub")
    assert f"fi{cited}" in unfiltered.text and f"fi{uncited}" in unfiltered.text

    resp = client.get(f"/nanopub?draft=dr{draft}")
    assert resp.status_code == 200
    assert f"fi{cited}" in resp.text
    assert f"fi{uncited}" not in resp.text
    assert f"draft dr{draft}" in resp.text and "1 claim" in resp.text
    assert "2 hub" not in resp.text  # tally scoped, not the global count

    # Bare numeric (no 'dr' prefix) parses the same way.
    bare = client.get(f"/nanopub?draft={draft}")
    assert f"fi{cited}" in bare.text and f"fi{uncited}" not in bare.text


def test_draft_filter_keeps_full_subtree_of_a_cited_composite(
    client: TestClient, runtime_with_store
) -> None:
    from precis.taproot.hub import link_claims

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    composite = _seed_hub(store, "A cited composite claim.", paper, chunk)
    paper2, chunk2, _sha2 = _seed_paper(store)
    atom = _seed_hub(store, "Its uncited-directly atom.", paper2, chunk2)
    assert link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )
    draft = _seed_draft(store)
    # The draft cites only the composite — never the atom directly.
    store.add_link(src_ref_id=draft, dst_ref_id=composite, relation="cites")

    resp = client.get(f"/nanopub?draft=dr{draft}")
    assert resp.status_code == 200
    # The composite's full subtree stays visible — reviewing everything
    # under what the draft invokes, not just the literal cite target.
    assert f"fi{composite}" in resp.text and f"fi{atom}" in resp.text
    # And the tally counts the DISPLAYED set: the retained atom is real
    # sign work (atoms publish before their composite), so the chip says
    # 2 claims, not 1.
    assert "— 2 claims" in resp.text


def test_resolvers_thread_nothing_and_answer_htmx_with_a_fragment(
    client: TestClient, runtime_with_store
) -> None:
    """The paper pane routes evidence clicks through /r and /c, and those
    resolvers now carry NOTHING on their 303s.

    The pane bit rides the request instead: an ``HX-Request`` header is
    replayed by the browser across a same-origin redirect, so following the
    chain end-to-end lands on the chrome-less reader. That is what makes it
    safe to delete the query-param threading these two routes used to do by
    hand at every hop.
    """
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hx = {"HX-Request": "true"}

    resp = client.get(f"/r/paper/{paper}", follow_redirects=False)
    assert resp.status_code == 303
    assert "embed" not in resp.headers["location"]

    resp = client.get(f"/c/pc{chunk}", follow_redirects=False)
    assert resp.status_code == 303
    assert "embed" not in resp.headers["location"]

    # End-to-end through the redirect chain: chrome-less either way in.
    for url in (f"/r/paper/{paper}", f"/c/pc{chunk}"):
        followed = client.get(url, headers=hx)
        assert followed.status_code == 200
        assert "<header" not in followed.text
    # …and full pages without the header.
    assert "<header" in client.get(f"/r/paper/{paper}").text


def test_stale_candidate_renders_demoted_badge_and_is_counted(
    client: TestClient, runtime_with_store
) -> None:
    """gr279770 "queue filter now": a staged ``candidate`` row that trips a
    blocking lint code (``precis.nanopub.stale``, the exact predicate
    ``health_digest``'s liveness digest uses) must not sit in the queue
    looking like live work — it renders demoted + badged with the reason,
    and the header strip's "N stale" chip counts it. Not hidden: a rot-
    invisibly failure mode is exactly what this queue must not repeat."""
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    # No terminal period — trips lint_claim_sentence's `no-terminal-period`,
    # a blocking code (health_digest's own fixture sentence for this).
    hub = _seed_hub(
        store, "Graphene is the strongest material ever measured", paper, chunk
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")

    resp = client.get("/nanopub")
    assert resp.status_code == 200
    assert "1 stale" in resp.text
    assert "stale: " in resp.text
    assert "no-terminal-period" in resp.text
    assert "opacity-60" in resp.text


def test_clean_candidate_has_no_stale_badge(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(
        store, "DFT calculations show that graphene is stiff.", paper, chunk
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")

    resp = client.get("/nanopub")
    assert resp.status_code == 200
    assert f"fi{hub}" in resp.text
    # Not a bare `"stale" not in resp.text`: the page legitimately contains
    # the word in unrelated code comments. Check the two render forms — the
    # row badge ("stale: <label>") and the header tally ("N stale</span>").
    assert "stale:" not in resp.text
    assert "stale</span>" not in resp.text


def test_draft_filter_unknown_id_is_a_friendly_notice_not_a_500(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "An unfiltered claim.", paper, chunk)

    resp = client.get("/nanopub?draft=dr999999999")
    assert resp.status_code == 200
    assert "showing all claims" in resp.text  # notice text, apostrophe HTML-escaped
    assert f"fi{hub}" in resp.text  # degrades to the unfiltered view

    junk = client.get("/nanopub?draft=not-an-id")
    assert junk.status_code == 200
    assert "showing all claims" in junk.text


# ── Nearest claims + guarded merge (the read-for-question loop slice 3) ──


def _embed_hub_body(store: Any, embedder: Any, hub_id: int, sentence: str) -> None:
    """Insert the ``bge-m3`` embedding row :func:`~precis.taproot.canon.block`
    ANN-retrieves over — mirrors ``tests/test_finding_hub_mint.py``'s
    ``_mint_and_embed`` closure. Real hubs mint with no embedding (a
    worker fills it later); tests that exercise the ANN path fill it by
    hand."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body'",
            (hub_id,),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status) "
            "VALUES (%s, 'bge-m3', %s, 'ok')",
            (row[0], embedder.embed_one(sentence)),
        )
        conn.commit()


def _is_retired(store: Any, ref_id: int) -> bool:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return row is not None and row[0] is not None


def _stub_dedup_judge(monkeypatch: Any, verdict: str = "different") -> None:
    """No live model: :func:`~precis.taproot.canon.dedup_judge` dispatches
    through ``canon.route`` (module-global lookup at call time), so
    patching THAT — not ``dedup_judge`` itself, already bound as
    ``hub_context``'s default ``judge_fn`` — is what actually reaches the
    web route's call path."""
    from types import SimpleNamespace

    from precis.taproot import canon

    monkeypatch.setattr(
        canon,
        "route",
        lambda req: SimpleNamespace(
            text="",
            data={"verdict": verdict, "confidence": 0.4, "rationale": "stub"},
            error=None,
        ),
    )


def test_claim_page_shows_nearest_claims_and_merge_form(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    store = _store(runtime_with_store)
    embedder = runtime_with_store.hub.embedder
    _stub_dedup_judge(monkeypatch)

    winner = mint_hub(
        store,
        CanonicalClaim(sentence="Pd/C catalyzes Suzuki coupling at RT.", scope={}),
    )
    neighbour = mint_hub(
        store,
        CanonicalClaim(
            sentence="Pd/C catalyzes Suzuki coupling at room temperature.", scope={}
        ),
    )
    _embed_hub_body(store, embedder, winner, "Pd/C catalyzes Suzuki coupling at RT.")
    _embed_hub_body(
        store,
        embedder,
        neighbour,
        "Pd/C catalyzes Suzuki coupling at room temperature.",
    )

    page = client.get(f"/claim/fi{winner}")
    assert page.status_code == 200
    assert "Nearest claims" in page.text
    assert f'hx-get="/claim/fi{winner}/nearest"' in page.text  # lazy placeholder

    resp = client.get(f"/claim/fi{winner}/nearest")

    assert resp.status_code == 200
    assert f"fi{neighbour}" in resp.text
    assert f'action="/nanopub/fi{winner}/merge"' in resp.text
    assert f'value="{neighbour}"' in resp.text  # the loser= hidden field


def test_claim_page_makes_no_judge_calls_fragment_does(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    """gr473425: /claim/<id> must return without the slow LLM judge; only
    the lazy /nearest fragment pays for it."""
    from types import SimpleNamespace

    from precis.taproot import canon
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    store = _store(runtime_with_store)
    embedder = runtime_with_store.hub.embedder
    calls: list[Any] = []

    def _route(req: Any) -> Any:
        calls.append(req)
        return SimpleNamespace(
            text="",
            data={"verdict": "different", "confidence": 0.4, "rationale": "s"},
            error=None,
        )

    monkeypatch.setattr(canon, "route", _route)
    a = mint_hub(store, CanonicalClaim(sentence="Lazy panel claim alpha.", scope={}))
    b = mint_hub(
        store, CanonicalClaim(sentence="Lazy panel claim alpha two.", scope={})
    )
    _embed_hub_body(store, embedder, a, "Lazy panel claim alpha.")
    # Give the neighbour the query vector so it reaches the LLM in embedding mode.
    _embed_hub_body(store, embedder, b, "Lazy panel claim alpha.")

    page = client.get(f"/claim/fi{a}", headers={"HX-Request": "true"})
    assert page.status_code == 200
    assert "checking near-duplicates" in page.text
    assert "near-duplicate check unavailable" in page.text  # failure fallback
    assert calls == []

    frag = client.get(f"/claim/fi{a}/nearest")
    assert frag.status_code == 200
    assert f"fi{b}" in frag.text
    assert len(calls) >= 1

    # A non-hub id degrades to an empty list, never a 500.
    assert client.get("/claim/fi99999999/nearest").status_code == 200


def test_merge_without_confirm_renders_plan_and_writes_nothing(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    store = _store(runtime_with_store)
    _stub_dedup_judge(monkeypatch)
    winner = mint_hub(store, CanonicalClaim(sentence="A merge-plan winner.", scope={}))
    loser = mint_hub(store, CanonicalClaim(sentence="A merge-plan loser.", scope={}))

    resp = client.post(f"/nanopub/fi{winner}/merge", data={"loser": str(loser)})

    assert resp.status_code == 200
    assert "Merge plan" in resp.text
    assert f"fi{loser}" in resp.text
    assert 'name="confirm"' in resp.text
    assert not _is_retired(store, loser)  # dry run — nothing written


def test_merge_with_confirm_applies_and_repoints_evidence(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import attach_evidence, mint_hub

    store = _store(runtime_with_store)
    _stub_dedup_judge(monkeypatch)
    winner = mint_hub(
        store, CanonicalClaim(sentence="A confirmed-merge winner.", scope={})
    )
    loser = mint_hub(
        store, CanonicalClaim(sentence="A confirmed-merge loser.", scope={})
    )
    paper, _chunk, _sha = _seed_paper(store)
    attach_evidence(
        store,
        hub_ref_id=loser,
        paper_ref_id=paper,
        role="corroborates",
        check_retraction=False,
    )

    resp = client.post(
        f"/nanopub/fi{winner}/merge",
        data={"loser": str(loser), "confirm": "1"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/claim/fi{winner}"
    assert _is_retired(store, loser)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT dst_ref_id FROM links WHERE src_ref_id = %s AND relation = 'corroborates'",
            (paper,),
        ).fetchone()
    assert row is not None
    assert row[0] == winner  # the loser's evidence edge repointed onto the winner


def test_merge_refuses_past_candidate_winner_writes_nothing(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    import json

    store = _store(runtime_with_store)
    _stub_dedup_judge(monkeypatch)
    paper, chunk, sha = _seed_paper(store)
    title = "DFT finds the past-candidate merge winner holds."
    winner = _seed_hub(store, title, paper, chunk)
    approved = client.post(
        f"/nanopub/fi{winner}/approve",
        data={"title": title, "payload": json.dumps(_payload(chunk, sha))},
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    assert store.nanopub_publish_row(winner).state == "reviewed"

    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    loser = mint_hub(store, CanonicalClaim(sentence="A would-be loser.", scope={}))

    resp = client.post(f"/nanopub/fi{winner}/merge", data={"loser": str(loser)})

    assert resp.status_code == 400
    assert "candidate" in resp.text
    assert not _is_retired(store, loser)


@pytest.mark.parametrize("confirm", ["", "1"])
def test_merge_refuses_a_hypothesis_loser_with_a_message(
    client: TestClient, runtime_with_store, monkeypatch: Any, confirm: str
) -> None:
    """gr684893: ``merge_hubs`` refuses a hypothesis on either side; the
    claim page must show that refusal (400), not a 500."""
    from precis.handlers._finding_hypothesis import (
        ARTIFACT_HYPOTHESIS,
        META_ARTIFACT_TYPE,
    )
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    store = _store(runtime_with_store)
    _stub_dedup_judge(monkeypatch)
    winner = mint_hub(store, CanonicalClaim(sentence="A plain winner.", scope={}))
    loser = mint_hub(
        store,
        CanonicalClaim(sentence="A conjectured loser.", scope={}),
        extra_meta={META_ARTIFACT_TYPE: ARTIFACT_HYPOTHESIS},
    )

    resp = client.post(
        f"/nanopub/fi{winner}/merge",
        data={"loser": str(loser), "confirm": confirm},
        follow_redirects=False,
    )

    assert resp.status_code == 400
    assert "hypothesis hub" in resp.text
    assert not _is_retired(store, loser)


def _approve_via_web(client: TestClient, hub: int, title: str, chunk: int, sha: str):
    import json

    resp = client.post(
        f"/nanopub/fi{hub}/approve",
        data={"title": title, "payload": json.dumps(_payload(chunk, sha))},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _attach_later_evidence(store: Any, hub: int) -> tuple[int, int]:
    """A second paper's passage linked as ``establishes`` AFTER approve."""
    from precis.taproot.hub import attach_evidence

    paper2, chunk2, _sha = _seed_paper(store, title="The later TEM paper")
    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=paper2,
        role="establishes",
        meta={"source_handle": f"pc{chunk2}"},
        check_retraction=False,
    )
    return paper2, chunk2


def test_sign_refuses_over_newer_evidence_until_confirmed(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    store = _store(runtime_with_store)
    priv, _pub = generate_keypair(2048)
    monkeypatch.setenv("NANOPUB_BOT_PRIVATE_KEY", priv)
    paper, chunk, sha = _seed_paper(store)
    title = "DFT finds the stale-grounding claim holds."
    hub = _seed_hub(store, title, paper, chunk)
    _approve_via_web(client, hub, title, chunk, sha)

    # Nothing newer yet: no warning, no checkbox on the page.
    page = client.get(f"/claim/fi{hub}")
    assert 'id="np-newer-evidence"' not in page.text
    assert "Sign anyway" not in page.text

    _paper2, chunk2 = _attach_later_evidence(store, hub)

    # The page lists the edge above the sign button, with the checkbox and
    # the re-review (reopen) door.
    page = client.get(f"/claim/fi{hub}")
    assert page.status_code == 200
    assert 'id="np-newer-evidence"' in page.text
    assert f"pc{chunk2}" in page.text
    assert 'name="accept_newer"' in page.text
    assert "Sign anyway" in page.text
    assert "Re-review grounding" in page.text
    assert f"/nanopub/fi{hub}/reopen" in page.text

    # Sign without the checkbox is refused, naming the gate.
    resp = client.post(f"/nanopub/fi{hub}/sign", follow_redirects=False)
    assert resp.status_code == 400
    assert "grounding-stale" in resp.text
    assert store.nanopub_publish_row(hub).state == "reviewed"

    # With the checkbox the same POST signs.
    resp = client.post(
        f"/nanopub/fi{hub}/sign", data={"accept_newer": "1"}, follow_redirects=False
    )
    assert resp.status_code == 303, resp.text
    assert store.nanopub_publish_row(hub).state == "signed"


def test_re_review_door_reopens_a_reviewed_row(
    client: TestClient, runtime_with_store
) -> None:
    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    title = "DFT finds the re-reviewed claim holds."
    hub = _seed_hub(store, title, paper, chunk)
    _approve_via_web(client, hub, title, chunk, sha)
    _attach_later_evidence(store, hub)

    resp = client.post(f"/nanopub/fi{hub}/reopen", follow_redirects=False)
    assert resp.status_code == 303
    assert store.nanopub_publish_row(hub).state == "candidate"


def test_coverage_panel_states_the_ledger_and_requests_a_resweep(
    client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conflict-search coverage panel: a never-swept candidate says so
    and (service lit) queues one refresh sweep; a fresh ledger reads as a
    "no known conflict as of" statement with its covered passages; neither
    ever withholds the approve form."""
    import json
    from datetime import UTC, datetime, timedelta

    from precis.workers.conflict_search import (
        CONFLICT_SEARCH_VERSION,
        CONFLICT_SWEEP_JOB_TYPE,
        pending_sweep_job_id,
    )
    from precis.workers.service_config import ALL_HOSTS, set_service_prio

    _stub_dedup_judge(monkeypatch)
    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    title = "Raman spectroscopy shows the D/G ratio rises above 1.2 after annealing at 600 C."
    hub = _seed_hub(store, title, paper, chunk)

    def _jobs() -> list[dict[str, Any]]:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT meta FROM refs WHERE kind = 'job' AND retired_at IS NULL "
                "AND meta->>'job_type' = %s "
                "AND (meta->'params'->>'hub_id')::int = %s",
                (CONFLICT_SWEEP_JOB_TYPE, hub),
            ).fetchall()
        return [dict(r[0]) for r in rows]

    # Dark service: the panel says "not yet swept", nothing is queued.
    page = client.get(f"/claim/fi{hub}")
    assert page.status_code == 200, page.text
    assert 'data-conflict-coverage="missing"' in page.text
    assert "Not yet swept for opposition" in page.text
    assert "No re-sweep queued" in page.text
    assert f'action="/nanopub/fi{hub}/approve"' in page.text
    assert _jobs() == []

    # Lit service: the same render requests exactly one refresh sweep.
    set_service_prio(store, ALL_HOSTS, "conflict_search", 5)
    page = client.get(f"/claim/fi{hub}")
    assert "Re-sweep requested (" in page.text
    job_id = pending_sweep_job_id(store, hub)
    assert job_id is not None
    assert f'href="/refs/job/{job_id}"' in page.text
    client.get(f"/claim/fi{hub}")
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0]["params"] == {"hub_id": hub, "refresh": True}
    assert jobs[0]["idem_key"].startswith(
        f"{CONFLICT_SWEEP_JOB_TYPE}:{hub}:v{CONFLICT_SEARCH_VERSION}:refresh:"
    )

    # A fresh ledger renders as the checkable statement + covered list.
    other = store.insert_ref(
        kind="paper", slug="covered-src", title="Covered source", meta={}
    )
    store.update_ref(
        hub,
        meta_patch={
            "conflict_search": {
                "version": CONFLICT_SEARCH_VERSION,
                "at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
                "candidates_checked": 1,
                "disputes_filed": 0,
                "covered": [
                    {
                        "ref_id": other.id,
                        "kind": "paper",
                        "chunk_id": 999999,
                        "handle": "pc999999",
                        "verdict": "no-conflict",
                    }
                ],
            }
        },
    )
    page = client.get(f"/claim/fi{hub}")
    assert 'data-conflict-coverage="fresh"' in page.text
    assert "No known conflict beyond the open questions above" in page.text
    assert "1 candidate passage verified" in page.text
    assert "Passages covered (1)" in page.text
    assert "Covered source" in page.text
    assert "no-conflict" in page.text
    assert len(_jobs()) == 1  # fresh: no further request

    # Approve is never withheld by coverage, in any state.
    approved = client.post(
        f"/nanopub/fi{hub}/approve",
        data={"title": title, "payload": json.dumps(_payload(chunk, sha))},
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    assert store.nanopub_publish_row(hub).state == "reviewed"


def test_withheld_panel_leads_with_the_gate_and_states_each_reason(
    client: TestClient, runtime_with_store
) -> None:
    """gr479949: the panel explains what an evidence edge is, the two
    release doors and the publish consequence, and each row says why it
    is withheld (never verified vs stale after a claim edit, with date)."""
    from psycopg.types.json import Jsonb

    from precis.nanopub.preflight import withheld_edges

    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A reason-bearing claim.", paper, chunk)

    text = client.get(f"/claim/fi{hub}").text
    assert "cannot be published" in text
    assert "precis taproot verify-edges" in text
    assert "never verified" in text
    assert "stale: claim edited" not in text

    link_id = withheld_edges(store, hub)[0].link_id
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE links SET meta = meta || %s WHERE link_id = %s",
            (
                Jsonb(
                    {
                        "support": "support",
                        "verified_claim_sha": "0" * 64,
                        "verified_at": "2026-09-01T10:00:00+00:00",
                    }
                ),
                link_id,
            ),
        )
    edge = withheld_edges(store, hub)[0]
    assert edge.stale and edge.verified_at == "2026-09-01T10:00:00+00:00"
    text = client.get(f"/claim/fi{hub}").text
    assert "stale: claim edited after verification" in text
    assert "verified 2026-09-01" in text
    assert "never verified" not in text


def test_counter_claim_door_mints_links_and_reports_the_outcome(
    client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review-sitting door (claim-conflict-search item 1): a
    ``disputes``-verdict covered row offers the counter-claim form; the
    POST mints through the directed-mint path, links the pair with a
    non-blocking disputes edge, stamps the covered row, and a second
    POST mints nothing twice."""
    from types import SimpleNamespace

    from precis.taproot import directed
    from precis.workers.conflict_search import CONFLICT_SEARCH_VERSION
    from tests.workers._helpers import seed_chunk

    _stub_dedup_judge(monkeypatch)
    store = _store(runtime_with_store)
    paper, _chunk, _sha = _seed_paper(store)
    hub = _seed_hub(
        store, "Raman shows the D/G ratio rises after annealing.", paper, _chunk
    )

    passage = (
        "Control experiments find the D/G ratio does NOT rise after "
        "annealing at 600 C: every replicate stayed below 1.2."
    )
    opp_chunk = seed_chunk(store, ref_id=paper, text=passage, ord=1)
    store.update_ref(
        hub,
        meta_patch={
            "conflict_search": {
                "version": CONFLICT_SEARCH_VERSION,
                "at": "2026-10-10T00:00:00+00:00",
                "candidates_checked": 1,
                "disputes_filed": 1,
                "covered": [
                    {
                        "ref_id": paper,
                        "kind": "paper",
                        "chunk_id": opp_chunk,
                        "handle": f"pc{opp_chunk}",
                        "verdict": "disputes",
                        "opposing": ["the D/G ratio does not rise after annealing"],
                    }
                ],
            }
        },
    )

    # The qualify LLM is stubbed (no live model); its quote must be a
    # verbatim span of the seeded passage.
    monkeypatch.setattr(
        directed,
        "route",
        lambda req: SimpleNamespace(
            text="",
            data={
                "supported": True,
                "claim": "The D/G ratio does not rise after annealing at 600 C.",
                "quote": "every replicate stayed below 1.2",
                "reason": "qualified",
            },
            error=None,
        ),
    )

    page = client.get(f"/claim/fi{hub}")
    assert f'action="/nanopub/fi{hub}/counter-claim"' in page.text
    assert 'value="the D/G ratio does not rise after annealing"' in page.text

    resp = client.post(
        f"/nanopub/fi{hub}/counter-claim",
        data={"chunk": f"pc{opp_chunk}", "proposed": "the D/G ratio does not rise"},
    )
    assert resp.status_code == 200, resp.text
    assert "Counter-claim landed on" in resp.text

    with store.pool.connection() as conn:
        counter = conn.execute(
            "SELECT dst_ref_id FROM links WHERE relation = 'corroborates' "
            "AND src_ref_id = %s AND dst_ref_id != %s",
            (paper, hub),
        ).fetchone()
        assert counter is not None
        counter = int(counter[0])
        pair = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'disputes' AND "
            "((src_ref_id = %s AND dst_ref_id = %s) OR (src_ref_id = %s AND dst_ref_id = %s))",
            (counter, hub, hub, counter),
        ).fetchone()
        stamped = conn.execute(
            "SELECT meta->'conflict_search'->'covered'->0->>'counter_hub_ref_id' "
            "FROM refs WHERE ref_id = %s",
            (hub,),
        ).fetchone()
    assert pair is not None and int(pair[0]) == 1
    assert stamped is not None and int(stamped[0]) == counter

    # A second sitting mints nothing twice.
    resp2 = client.post(
        f"/nanopub/fi{hub}/counter-claim",
        data={"chunk": f"pc{opp_chunk}", "proposed": "anything"},
    )
    assert resp2.status_code == 200
    assert "already has a counter-hub" in resp2.text


def test_counter_claim_door_refuses_an_unconfirmed_chunk(
    client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope/caveat mismatch is a wording fix on the claim, not a
    counter-hub: without a disputes-verdict covered row the door
    refuses, and the form is not offered."""
    from precis.workers.conflict_search import CONFLICT_SEARCH_VERSION

    _stub_dedup_judge(monkeypatch)
    store = _store(runtime_with_store)
    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, "A no-conflict claim.", paper, chunk)
    store.update_ref(
        hub,
        meta_patch={
            "conflict_search": {
                "version": CONFLICT_SEARCH_VERSION,
                "at": "2026-10-10T00:00:00+00:00",
                "candidates_checked": 1,
                "disputes_filed": 0,
                "covered": [
                    {
                        "ref_id": paper,
                        "kind": "paper",
                        "chunk_id": chunk,
                        "handle": f"pc{chunk}",
                        "verdict": "no-conflict",
                    }
                ],
            }
        },
    )

    page = client.get(f"/claim/fi{hub}")
    assert f'action="/nanopub/fi{hub}/counter-claim"' not in page.text

    resp = client.post(
        f"/nanopub/fi{hub}/counter-claim",
        data={"chunk": f"pc{chunk}", "proposed": "anything"},
    )
    assert resp.status_code == 400
    assert "not a confirmed conflicting passage" in resp.text


def test_index_counts_report_and_definition_approvals_per_week(
    client: TestClient, runtime_with_store
) -> None:
    """The escape-hatch gauge sits in the header strip, beside the "N stale"
    chip: nothing while no report/definition was approved, then the week's
    count by type."""
    from precis.nanopub import mint
    from tests.test_nanopub_report_definition import _REPORT, _typed

    store = _store(runtime_with_store)
    assert "non-empirical approvals per week" not in client.get("/nanopub").text

    paper, chunk, _sha = _seed_paper(store)
    hub = _seed_hub(store, _REPORT, paper, chunk)
    mint.approve(store, hub, payload=_typed(chunk, "report"), interactive=True)

    text = client.get("/nanopub").text
    assert "non-empirical approvals per week" in text
    assert "1 report, 0 definitions" in text


def test_claim_page_flags_a_web_source_that_changed_since_approval(
    client: TestClient, runtime_with_store
) -> None:
    """Web anchor drift: the approved passage froze the page's sha; a later
    fetch that stores a different one shows "source changed since approval"
    on the claim page — and nothing else about the page changes state."""
    from precis.nanopub import mint
    from tests.test_nanopub_non_paper_sources import _anchorless_payload
    from tests.test_nanopub_web_anchor import _set_sha, _web_hub

    store = _store(runtime_with_store)
    hub, web_ref, chunk = _web_hub(store)
    mint.approve(store, hub, payload=_anchorless_payload(chunk), interactive=True)

    before = client.get(f"/claim/fi{hub}")
    assert before.status_code == 200
    assert "Source changed since approval" not in before.text

    _set_sha(store, web_ref, "cd" * 32)
    after = client.get(f"/claim/fi{hub}")
    assert after.status_code == 200
    assert "Source changed since approval" in after.text
    assert store.nanopub_publish_row(hub).state == "reviewed"


def test_claim_page_shows_the_drift_notice_after_sign_survives_a_changed_page(
    client: TestClient, runtime_with_store, monkeypatch: Any
) -> None:
    """End to end: approve a web passage, refresh the page with changed
    bytes (its chunks are replaced), sign anyway, and the claim page says
    the source changed."""
    from precis.nanopub import mint
    from tests.test_nanopub_non_paper_sources import _anchorless_payload
    from tests.test_nanopub_web_anchor import _SHA_2, _refresh, _web_hub

    store = _store(runtime_with_store)
    priv, _pub = generate_keypair(2048)
    monkeypatch.setenv("NANOPUB_BOT_PRIVATE_KEY", priv)
    hub, web_ref, chunk = _web_hub(store)
    mint.approve(store, hub, payload=_anchorless_payload(chunk), interactive=True)
    _refresh(store, web_ref, sha=_SHA_2, text="Entirely rewritten page.")

    resp = client.post(f"/nanopub/fi{hub}/sign", follow_redirects=False)
    assert resp.status_code == 303
    assert store.nanopub_publish_row(hub).state == "signed"
    page = client.get(f"/claim/fi{hub}")
    assert "Source changed since approval" in page.text


def test_coverage_panel_links_the_resweep_job_and_offers_a_sweep_button(
    client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr521535 + gr521545: the non-fresh coverage panel shows a "Sweep for
    opposition" button posting to the sweep door, and names the queued
    sweep job as a link to its job page — also on a past-review claim,
    where the auto-resweep request no longer runs."""
    from precis.workers.conflict_search import (
        CONFLICT_SWEEP_JOB_TYPE,
        pending_sweep_job_id,
    )
    from precis.workers.service_config import ALL_HOSTS, set_service_prio

    _stub_dedup_judge(monkeypatch)
    store = _store(runtime_with_store)
    paper, chunk, sha = _seed_paper(store)
    title = "Pores sized for one co-substrate gate membrane transport."
    hub = _seed_hub(store, title, paper, chunk)

    # Dark service: the button is offered, no job is named, POST is a no-op.
    page = client.get(f"/claim/fi{hub}")
    assert f'action="/nanopub/fi{hub}/sweep"' in page.text
    assert "Sweep for opposition" in page.text
    resp = client.post(f"/nanopub/fi{hub}/sweep", follow_redirects=False)
    assert resp.status_code == 303
    assert pending_sweep_job_id(store, hub) is None

    # Lit service: the click mints exactly one conflict_sweep job, and the
    # re-rendered panel links it to its /refs/job/<id> page.
    set_service_prio(store, ALL_HOSTS, "conflict_search", 5)
    resp = client.post(f"/nanopub/fi{hub}/sweep", follow_redirects=False)
    assert resp.status_code == 303
    job_id = pending_sweep_job_id(store, hub)
    assert job_id is not None
    page = client.get(f"/claim/fi{hub}")
    assert f'href="/refs/job/{job_id}"' in page.text
    assert f"job {job_id}" in page.text

    # A second click coalesces on the day's refresh idem key — still one job.
    client.post(f"/nanopub/fi{hub}/sweep", follow_redirects=False)
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND retired_at IS NULL "
            "AND meta->>'job_type' = %s",
            (CONFLICT_SWEEP_JOB_TYPE,),
        ).fetchone()
    assert int(n[0]) == 1

    # The door validates the claim hub: arbitrary ids are refused and mint
    # nothing (follow-up — only TAPROOT:claim findings sweep).
    resp = client.post(f"/nanopub/fi{paper}/sweep", follow_redirects=False)
    assert resp.status_code == 404
    assert "not a claim hub" in resp.text
    resp = client.post("/nanopub/fi99999999/sweep", follow_redirects=False)
    assert resp.status_code == 404
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND retired_at IS NULL "
            "AND meta->>'job_type' = %s",
            (CONFLICT_SWEEP_JOB_TYPE,),
        ).fetchone()
    assert int(n[0]) == 1  # still just the hub's job — refusals mint nothing
