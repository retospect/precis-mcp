"""Tests for `WebHandler` — page-fetch caching kind.

httpx is mocked at the call-site (we replace the `httpx.Client` factory
with a stub) so tests stay offline. Trafilatura's extraction is real
— extraction is pure-CPU and self-contained.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, Unsupported, Upstream
from precis.handlers.web import WebHandler, _extract_title

# ── stub httpx.Client ────────────────────────────────────────────────


class _StubResp:
    def __init__(
        self,
        *,
        text: str = "",
        content: bytes | None = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.text = text
        # Raw response bytes — what the fetcher hashes for content_sha256.
        # ``content`` overrides so PDF tests can hand in real binary
        # (``text`` stays the meaningless decode a binary body yields).
        self.content = content if content is not None else text.encode("utf-8")
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/html"}

    def json(self) -> Any:
        # Forge-API calls (repo snapshot mode): one payload serves both
        # the project-info lookup and the commit lookup.
        return {"default_branch": "main", "sha": "0" * 40}

    def iter_bytes(self, chunk_size: int = 65536) -> Any:
        # The archive download in repo snapshot mode.
        yield _repo_tarball()

    def close(self) -> None:
        pass


_REPO_TARBALL: bytes | None = None


def _repo_tarball() -> bytes:
    """A minimal valid .tar.gz, built once — the repo-mode archive."""
    global _REPO_TARBALL
    if _REPO_TARBALL is None:
        import io
        import tarfile

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            data = b"MIT License\n"
            info = tarfile.TarInfo(name="repo-0000000/LICENSE")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        _REPO_TARBALL = buf.getvalue()
    return _REPO_TARBALL


class _StubClient:
    """Drop-in for `httpx.Client(...)` context manager.

    `safe_get` drives the client via `build_request` + `send` (so pinning
    happens at the connection layer); we mirror that surface. `build_request`
    returns a real `httpx.Request`, and we expose a real pinning backend on
    `_transport._pool._network_backend` so `safe_get`'s guarded-client
    assertion passes — the stubbed `send` short-circuits the actual GET, so
    the backend never dials.
    """

    last_url: str | None = None
    response: _StubResp | None = None
    raise_on_get: Exception | None = None

    def __init__(self, **_kw: Any) -> None:
        from types import SimpleNamespace

        from precis.utils import safe_fetch as sf

        backend = sf._pinning_backend_class()()
        self._transport = SimpleNamespace(
            _pool=SimpleNamespace(_network_backend=backend)
        )

    def __enter__(self) -> _StubClient:
        return self

    def __exit__(self, *_e: Any) -> None:
        pass

    def build_request(self, method: str, url: str, **kw: Any) -> Any:
        import httpx

        return httpx.Request(method, url, **kw)

    def send(self, request: Any, **_kw: Any) -> _StubResp:
        type(self).last_url = str(request.url)
        if type(self).raise_on_get is not None:
            raise type(self).raise_on_get  # type: ignore[misc]
        resp = type(self).response
        assert resp is not None
        return resp


@pytest.fixture(autouse=True)
def _patch_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch httpx.Client to the stub for every web test."""
    import httpx

    _StubClient.last_url = None
    _StubClient.response = _StubResp(text=_SAMPLE_HTML)
    _StubClient.raise_on_get = None

    monkeypatch.setattr(httpx, "Client", _StubClient)
    # Backoff retries must not sleep for real, nor leak a breaker across tests.
    from precis.utils.http import reset_circuit

    reset_circuit()
    monkeypatch.setattr("precis.utils.http._default_sleep", lambda _s: None)


@pytest.fixture
def handler(hub: Hub) -> WebHandler:
    return WebHandler(hub=hub)


_SAMPLE_HTML = """
<html>
<head><title>Sample article — Example Site</title></head>
<body>
<header><nav>top nav stuff</nav></header>
<article>
<h1>The main headline</h1>
<p>The first real paragraph of the article. It is informative and substantive.</p>
<p>A second paragraph with more content so trafilatura considers this an article.</p>
<p>Yet another paragraph. The body should be extracted and the chrome (nav, footer) stripped.</p>
</article>
<footer>copyright 2026</footer>
</body>
</html>
""".strip()


# ── basic flow ────────────────────────────────────────────────────────


def test_first_fetch_extracts_and_caches(handler: WebHandler) -> None:
    resp = handler.get(id="https://example.com/article")
    # Trafilatura should pull out the article body.
    assert "first real paragraph" in resp.body
    # And drop the chrome.
    assert "top nav stuff" not in resp.body
    assert "copyright 2026" not in resp.body
    # Title from <title> tag.
    assert "Sample article" in resp.body
    # Attribution + source URL line.
    assert "Source: web page" in resp.body
    assert "Source: https://example.com/article" in resp.body
    # Free, fresh fetch.
    assert resp.cost == "[cost: free]"


def test_second_call_hits_cache(handler: WebHandler) -> None:
    handler.get(id="https://example.com/article")
    handler.get(id="https://example.com/article")
    # `_StubClient.last_url` is overwritten on each get; we know the
    # second call is a cache hit because the body didn't change. The
    # cleanest signal: the cache_state row only has one fetched_at.
    # Easier: hit the upstream once, then change the response — if we
    # cached, the second call still returns the original body.
    _StubClient.response = _StubResp(text="<html><body>different</body></html>")
    resp2 = handler.get(id="https://example.com/article")
    assert "first real paragraph" in resp2.body  # still cached
    assert "different" not in resp2.body


def test_get_by_slug_round_trips(handler: WebHandler) -> None:
    """The slug printed in ``/recent`` (and accepted by ``tag`` /
    ``link``) must round-trip through ``get(id=<slug>)``. Without
    this, the listing trailer's ``Next: get(kind='web', id='<slug>')
    to read one`` instruction ran straight into the URL canonicaliser
    and rejected the slug as ``not a valid URL``. (MCP critic
    MAJOR-C 2026-05-02.)
    """
    # Populate the cache so ``example-com-article`` becomes a known
    # slug.
    handler.get(id="https://example.com/article")

    # Slug-form get: must return the cached body without raising.
    resp = handler.get(id="example-com-article")
    assert "first real paragraph" in resp.body
    # Slug round-trip retains the same body the URL fetch produced.
    url_resp = handler.get(id="https://example.com/article")
    assert resp.body == url_resp.body


def test_get_by_unknown_slug_still_raises_url_error(handler: WebHandler) -> None:
    """Slug fallback only fires when ``_canonical_key`` raises AND
    a stored slug matches. A bare non-URL non-slug input still
    surfaces the original ``not a valid URL`` BadInput so 7B
    callers see the diagnostic and recover with a real URL.
    """
    # No fetch — ``unknown-slug`` is neither URL nor cached slug.
    with pytest.raises(BadInput, match="not a valid URL"):
        handler.get(id="unknown-slug")


def test_canonicalization_collapses_variants(handler: WebHandler) -> None:
    handler.get(id="https://Example.COM/article")
    handler.get(id="https://example.com/article?utm_source=newsletter")
    handler.get(id="https://example.com/article#anchor")
    # All three should canonicalise to the same key → one upstream call.
    # We can't easily count without monkey-patching the store; rely on
    # the body not having the second/third stub responses (which we
    # don't change here — cache hit means the same body is returned).
    # Safer check: the cache slug is the same for all three.
    canonical_url_str = "https://example.com/article"
    expected_slug = "example-com-article"
    cached = handler.store.get_cache_entry(
        provider="web",
        request_hash=handler._hash(canonical_url_str),
    )
    assert cached is not None
    ref, _ = cached
    assert ref.slug == expected_slug


# ── query-string slugs (gr663681) ────────────────────────────────────
#
# ``slug_from_url`` keys on host+path only, so two URLs differing only
# in their query used to mint the same slug — and the second fetch was
# refused by ``_guard_slug_collision`` ("Refusing to overwrite"), which
# permanently blocked every query-parameter API (NCBI idconv, Crossref,
# OpenAlex) after its first call. Any canonical URL carrying a query
# now mints a ``-q-<sha256(query)[:8]>`` tail, so each distinct query
# keeps its own cache row.


def test_query_urls_mint_distinct_slugs(handler: WebHandler) -> None:
    """The gr663681 case: ``?ids=A`` and ``?ids=B`` are different
    documents and must each be fetchable."""
    handler.get(id="https://example.com/api/convert?ids=111&format=json")
    handler.get(id="https://example.com/api/convert?ids=222&format=json")
    ref_a, _ = _cache_row(
        handler, "https://example.com/api/convert?ids=111&format=json"
    )
    ref_b, _ = _cache_row(
        handler, "https://example.com/api/convert?ids=222&format=json"
    )
    assert ref_a.id != ref_b.id
    assert ref_a.slug.startswith("example-com-api-convert-q-")
    assert ref_b.slug.startswith("example-com-api-convert-q-")
    assert ref_a.slug != ref_b.slug


def test_query_slug_tail_is_a_query_hash(handler: WebHandler) -> None:
    """The tail is ``-q-<sha256(query)[:8]>`` — deterministic, so the
    same URL always mints the same slug."""
    import hashlib

    url = "https://example.com/api/convert?ids=111&format=json"
    handler.get(id=url)
    ref, _ = _cache_row(handler, url)
    digest = hashlib.sha256(b"ids=111&format=json").hexdigest()[:8]
    assert ref.slug == f"example-com-api-convert-q-{digest}"


def test_query_slug_round_trips_through_get(handler: WebHandler) -> None:
    """A ``-q-`` slug round-trips through ``get(id=<slug>)`` like any
    other web slug — the printed listing trailer stays honest."""
    handler.get(id="https://example.com/api/convert?ids=111&format=json")
    ref, _ = _cache_row(handler, "https://example.com/api/convert?ids=111&format=json")
    resp = handler.get(id=ref.slug)
    assert "first real paragraph" in resp.body


def test_tracking_only_query_keeps_plain_slug(handler: WebHandler) -> None:
    """``utm_*`` params strip at canonicalisation, so a tracking-only
    query still mints the clean path slug — no ``-q-`` tail."""
    handler.get(id="https://example.com/article?utm_source=newsletter")
    ref, _ = _cache_row(handler, "https://example.com/article")
    assert ref.slug == "example-com-article"


# ── content_sha256 (web anchor, migration 0202) ──────────────────────


def _cache_row(handler: WebHandler, url: str) -> Any:
    cached = handler.store.get_cache_entry(
        provider="web", request_hash=handler._hash(url)
    )
    assert cached is not None
    return cached


def test_fetch_stores_the_sha256_of_the_raw_response_bytes(
    handler: WebHandler,
) -> None:
    import hashlib

    url = "https://example.com/article"
    handler.get(id=url)
    ref, cache = _cache_row(handler, url)
    expected = hashlib.sha256(_SAMPLE_HTML.encode("utf-8")).hexdigest()
    assert cache.content_sha256 == expected
    # The raw bytes, not the request hash (the sha of the URL string) and
    # not the extracted markdown.
    assert cache.content_sha256 != cache.request_hash
    assert cache.meta["url"] == url


def test_refresh_preserves_the_old_content_sha256(handler: WebHandler) -> None:
    import hashlib

    url = "https://example.com/article"
    handler.get(id=url)
    ref, first = _cache_row(handler, url)

    changed = _SAMPLE_HTML.replace("first real paragraph", "REVISED paragraph")
    _StubClient.response = _StubResp(text=changed)
    handler.get(id=url, mode="refresh")

    ref2, second = _cache_row(handler, url)
    assert ref2.id != ref.id
    assert "first real paragraph" in handler.get(id=ref.id).body
    assert "REVISED paragraph" in handler.get(id=url).body
    assert second.content_sha256 == hashlib.sha256(changed.encode("utf-8")).hexdigest()
    assert second.content_sha256 != first.content_sha256


# ── input validation ─────────────────────────────────────────────────


def test_non_url_raises(handler: WebHandler) -> None:
    with pytest.raises(BadInput, match="not a valid URL"):
        handler.get(id="not a url")


def test_ftp_url_rejected(handler: WebHandler) -> None:
    with pytest.raises(BadInput, match="http"):
        handler.get(id="ftp://example.com/file.txt")


# ── upstream errors ──────────────────────────────────────────────────


def test_4xx_status_raises_upstream(handler: WebHandler) -> None:
    _StubClient.response = _StubResp(text="not found", status_code=404)
    with pytest.raises(Upstream, match="HTTP 404"):
        handler.get(id="https://example.com/missing")


def test_5xx_status_raises_upstream(handler: WebHandler) -> None:
    _StubClient.response = _StubResp(text="server error", status_code=500)
    with pytest.raises(Upstream, match="HTTP 500"):
        handler.get(id="https://example.com/down")


def test_network_error_raises_upstream(handler: WebHandler) -> None:
    import httpx

    # ``https://example.com`` passes safe_get's DNS-free shape gate; the
    # ``_StubClient.raise_on_get`` then short-circuits the actual GET
    # with the ConnectError we want to drive into the handler.
    _StubClient.raise_on_get = httpx.ConnectError("DNS fail")
    with pytest.raises(Upstream, match="fetch failed"):
        handler.get(id="https://example.com/network-error-probe")


def test_missing_trafilatura_is_actionable_and_not_upstream(
    handler: WebHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ``trafilatura`` extra must surface an ACTIONABLE,
    correctly-typed error — not the opaque ``[error:Upstream]
    trafilatura not installed`` the gripe reported (#39241).

    Simulate the import failing (deterministic even on hosts where
    trafilatura *is* installed) and assert the raised error:
      * is ``Unsupported`` — a "feature unavailable on this
        deployment" condition, NOT a downstream/network ``Upstream``;
      * carries the install command in its ``next`` breaking hint.
    """
    import importlib as _il

    real_import = _il.import_module

    def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "trafilatura" or name.startswith("trafilatura."):
            raise ImportError("simulated: trafilatura not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(
        "precis.utils.optional_deps.importlib.import_module", _fake_import
    )

    with pytest.raises(Unsupported) as exc_info:
        handler.get(id="https://example.com/needs-trafilatura")

    err = exc_info.value
    # Missing local optional dep is NOT an upstream/network failure.
    assert not isinstance(err, Upstream)
    assert "trafilatura" in err.cause
    assert err.next == "pip install --force-reinstall 'precis-mcp'"


# ── extraction edge cases ────────────────────────────────────────────


def test_low_text_page_falls_back_to_stub(handler: WebHandler) -> None:
    """Login wall / JS shell — trafilatura returns nothing; we cache a stub."""
    _StubClient.response = _StubResp(
        text="<html><body><div id='app'></div></body></html>"
    )
    # ``example.com`` so the SSRF pre-flight resolves; the stub
    # client returns the empty-shell HTML below regardless of host.
    resp = handler.get(id="https://example.com/js-shell-probe")
    assert "no readable content extracted" in resp.body


def test_extracts_title_from_html() -> None:
    assert _extract_title("<html><head><title>Hi</title></head></html>") == "Hi"
    assert (
        _extract_title("<html><head><title>  Hello\n  World  </title></head>")
        == "Hello World"
    )


def test_no_title_returns_none() -> None:
    assert _extract_title("<html><body>no title</body></html>") is None


# ── PDF branch (gr510701) ────────────────────────────────────────────
#
# A PDF URL used to cache the "no readable content" stub — trafilatura
# has no PDF path. The handler now detects ``application/pdf`` / ``%PDF``
# magic and extracts with the same fitz path the ingest fallback uses.


def _make_pdf(pages: list[str], *, title: str | None = None) -> bytes:
    """A real text PDF, one string per page (fitz reads it back)."""
    fitz = pytest.importorskip("fitz")  # paper extra — absent on a slim venv

    doc = fitz.open()
    for text in pages:
        doc.new_page().insert_text((72, 72), text)
    if title:
        doc.set_metadata({"title": title})
    data = bytes(doc.tobytes())
    doc.close()
    return data


def _scanned_pdf() -> bytes:
    """A valid PDF whose pages carry no text layer (image-only shape)."""
    fitz = pytest.importorskip("fitz")

    doc = fitz.open()
    doc.new_page()
    data = bytes(doc.tobytes())
    doc.close()
    return data


def test_pdf_url_extracts_text(handler: WebHandler) -> None:
    pdf = _make_pdf(
        [
            "Insured losses reached EUR 11.4 bn in 2025.",
            "Second page of the catastrophe report.",
        ],
        title="Natural Catastrophe Report 2025",
    )
    _StubClient.response = _StubResp(
        content=pdf, headers={"content-type": "application/pdf"}
    )
    resp = handler.get(id="https://example.com/natcat-2025.pdf")
    assert "Insured losses reached EUR 11.4 bn" in resp.body
    assert "no readable content" not in resp.body
    # Title comes from the PDF's own metadata.
    assert "Natural Catastrophe Report 2025" in resp.body

    _ref, cache = _cache_row(handler, "https://example.com/natcat-2025.pdf")
    assert cache.meta["extractor"] == "pymupdf"
    # The sha pin is still over the raw bytes served.
    import hashlib

    assert cache.content_sha256 == hashlib.sha256(pdf).hexdigest()
    # Text lands as embedded blocks, so search(kind='web') can hit it.
    blocks = handler.store.chunks.list_chunks_for_ref(_ref.id)
    assert any("11.4 bn" in b.text for b in blocks)


def test_pdf_detected_by_magic_when_content_type_lies(
    handler: WebHandler,
) -> None:
    """Servers answering ``application/octet-stream`` (or a wrong text/*)
    for a PDF still get the fitz path via the ``%PDF`` magic check."""
    pdf = _make_pdf(["Magic-detected report body."])
    _StubClient.response = _StubResp(
        content=pdf, headers={"content-type": "application/octet-stream"}
    )
    resp = handler.get(id="https://example.com/download?id=42")
    assert "Magic-detected report body" in resp.body


def test_scanned_pdf_caches_annotated_stub(handler: WebHandler) -> None:
    """A PDF with no text layer can't yield text (the fitz path doesn't
    OCR). We cache a stub naming the OCR-capable paper-ingest door so a
    repeat get inside the TTL doesn't re-download the same bytes."""
    _StubClient.response = _StubResp(
        content=_scanned_pdf(), headers={"content-type": "application/pdf"}
    )
    resp = handler.get(id="https://example.com/scanned.pdf")
    assert "no extractable text" in resp.body
    assert 'create {"path": "paper/put"' in resp.body


def test_corrupt_pdf_raises_upstream(handler: WebHandler) -> None:
    """``%PDF`` magic over unparseable bytes: refuse with the ingest-door
    hint rather than caching a stub for a file that may be truncated."""
    _StubClient.response = _StubResp(
        content=b"%PDF-1.4 not a real pdf at all",
        headers={"content-type": "application/pdf"},
    )
    with pytest.raises(Upstream, match="could not extract text") as exc:
        handler.get(id="https://example.com/broken.pdf")
    assert 'create {"path": "paper/put"' in (exc.value.next or "")


def test_missing_fitz_is_unsupported(
    handler: WebHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pymupdf is a ``paper`` extra; missing → Unsupported with the
    ``pip install 'precis-mcp[paper]'`` hint, like the trafilatura gate."""
    import importlib as _il

    # Build the PDF first: the patch below replaces importlib.import_module
    # module-wide, so pytest.importorskip("fitz") inside _make_pdf would hit it.
    pdf = _make_pdf(["some text"])
    real_import = _il.import_module

    def _fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "fitz" or name.startswith("fitz."):
            raise ImportError("simulated: fitz not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(
        "precis.utils.optional_deps.importlib.import_module", _fake_import
    )
    _StubClient.response = _StubResp(
        content=pdf, headers={"content-type": "application/pdf"}
    )
    with pytest.raises(Unsupported) as exc_info:
        handler.get(id="https://example.com/needs-fitz.pdf")
    assert exc_info.value.next == "pip install 'precis-mcp[paper]'"


# ── cache key sanity ─────────────────────────────────────────────────


def test_slug_uses_human_readable_form(handler: WebHandler) -> None:
    handler.get(id="https://github.com/modelcontextprotocol/servers")
    cached = handler.store.get_cache_entry(
        provider="web",
        request_hash=handler._hash("https://github.com/modelcontextprotocol/servers"),
    )
    assert cached is not None
    ref, _ = cached
    assert ref.slug is not None
    assert "github" in ref.slug
    assert "modelcontextprotocol" in ref.slug
    assert "servers" in ref.slug


# ── block-parsing + search ──────────────────────────────────────────
#
# Since the web-bookmark patch, ``_fetch`` routes the extracted
# markdown through ``_blocks_from_report`` so each paragraph /
# heading / list becomes one embedded block. That turns every
# fetched page into a searchable corpus member — both lexical
# (full-text index) and semantic (vector). These tests cover the
# new plumbing end-to-end.


def test_fetch_produces_multiple_blocks(handler: WebHandler) -> None:
    """A real article body must land as many blocks, not one
    monolithic row — that's what makes paragraph-level search
    useful."""
    handler.get(id="https://example.com/article")
    cached = handler.store.get_cache_entry(
        provider="web",
        request_hash=handler._hash("https://example.com/article"),
    )
    assert cached is not None
    ref, _ = cached
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id)
    # The sample HTML has a heading + three paragraphs → at least
    # three text blocks (trafilatura may fold tighter, but not
    # into one).
    assert len(blocks) >= 2, f"only {len(blocks)} block(s); expected paragraph split"


def test_fetched_blocks_are_embedded(handler: WebHandler) -> None:
    """Each extracted block must carry an embedding so semantic
    search lands hits and random() can pick from web pages."""
    handler.get(id="https://example.com/article")
    cached = handler.store.get_cache_entry(
        provider="web",
        request_hash=handler._hash("https://example.com/article"),
    )
    assert cached is not None
    ref, _ = cached
    blocks = handler.store.chunks.list_chunks_for_ref(ref.id, with_embedding=True)
    # At least one block must carry a vector — the fallback
    # "couldn't parse" branch stores un-embedded blocks, so we
    # don't require every block to be embedded (parser may drop a
    # stub line), only that the typical path produces vectors.
    assert any(b.embedding is not None for b in blocks), (
        "no block carries an embedding; _blocks_from_report isn't wired"
    )


def test_search_finds_content_inside_fetched_page(
    handler: WebHandler,
) -> None:
    """``search(kind='web', q=...)`` lands a hit on body text of a
    previously-fetched page. This is the core capability the
    bookmark patch unlocks."""
    handler.get(id="https://example.com/article")
    resp = handler.search(q="first real paragraph")
    # The search header mentions the hit count and query echo.
    assert "first real paragraph" in resp.body or "first-real" in resp.body
    # Slug of the cached ref appears as a numbered hit.
    assert "example-com-article" in resp.body


def test_search_empty_query_raises(handler: WebHandler) -> None:
    with pytest.raises(BadInput, match="search requires q="):
        handler.search(q="")


def test_search_no_hits_returns_recovery_hint(handler: WebHandler) -> None:
    """Empty result set must include an actionable next-step so
    the caller knows whether to widen the query or fetch first."""
    resp = handler.search(q="nothing-will-match-this-xyzzy")
    assert "no web blocks match" in resp.body
    # Hint points at the example URL so agents know the cache
    # needs populating first.
    assert "https://example.com/article" in resp.body


# ── tag (bookmark) ──────────────────────────────────────────────────
#
# Tag usage on cache-backed kinds is identical to ref-backed
# kinds: closed prefixes are gated by the ``kinds.tags_allowed``
# axis, open tags pass through. For web we care most about the
# open-tag path (``add=['bookmark']``) and the ``CACHE:pinned``
# closed tag (prevent expiry).


def test_tag_bookmark_open_tag(handler: WebHandler) -> None:
    """Adding an open tag like ``bookmark`` should succeed and the
    ack should echo the count."""
    handler.get(id="https://example.com/article")
    resp = handler.tag(id="example-com-article", add=["bookmark"])
    assert "+1 tag" in resp.body
    # The tag must actually land on the ref.
    ref = handler.store.get_ref(kind="web", id="example-com-article")
    assert ref is not None
    tags = handler.store.tags_for(ref.id)
    assert any(t.value == "bookmark" for t in tags)


def test_tag_cache_pinned_closed_tag(handler: WebHandler) -> None:
    """``CACHE:pinned`` is a closed-axis tag allowed on every
    cache-backed kind."""
    handler.get(id="https://example.com/article")
    resp = handler.tag(id="example-com-article", add=["CACHE:pinned"])
    assert "+1 tag" in resp.body


def test_tag_before_fetch_raises_notfound(handler: WebHandler) -> None:
    """You can't tag a slug that isn't in the cache — NotFound
    with a "fetch first" recovery hint."""
    from precis.errors import NotFound

    with pytest.raises(NotFound, match="not found") as exc:
        handler.tag(id="never-fetched-slug", add=["bookmark"])
    assert exc.value.next is not None
    # Recovery hint tells the agent to fetch first.
    assert 'get {"path": "web/get"' in exc.value.next


def test_tag_requires_add_or_remove(handler: WebHandler) -> None:
    handler.get(id="https://example.com/article")
    with pytest.raises(BadInput, match="requires add= or remove="):
        handler.tag(id="example-com-article")


def test_untag_removes(handler: WebHandler) -> None:
    handler.get(id="https://example.com/article")
    handler.tag(id="example-com-article", add=["bookmark"])
    resp = handler.tag(id="example-com-article", remove=["bookmark"])
    assert "-1 tag" in resp.body
    ref = handler.store.get_ref(kind="web", id="example-com-article")
    assert ref is not None
    tags = handler.store.tags_for(ref.id)
    assert all(t.value != "bookmark" for t in tags)


# ── link (cross-reference) ──────────────────────────────────────────
#
# The canonical use-case the user named: link a fetched page to a
# memory that explains why it matters. ``target='memory:123'`` or
# ``target='paper:slug'`` both work.


def test_link_to_memory(handler: WebHandler, hub: Hub) -> None:
    """Link a web ref to a memory ref — the most common bookmark
    pattern ("I kept this page for the idea I wrote down in
    memory 42")."""
    # Seed a memory to link against.
    store = hub.live_store
    assert store is not None
    mem = store.insert_ref(kind="memory", slug=None, title="the idea")
    # Fetch the web page.
    handler.get(id="https://example.com/article")
    # Link web → memory.
    resp = handler.link(
        id="example-com-article",
        target=f"memory:{mem.id}",
    )
    assert "+1 link" in resp.body
    # The link must actually land.
    web_ref = handler.store.get_ref(kind="web", id="example-com-article")
    assert web_ref is not None
    links = handler.store.links_for(web_ref.id, direction="out")
    assert len(links) == 1
    assert links[0].dst_ref_id == mem.id


def test_link_to_paper(handler: WebHandler, hub: Hub) -> None:
    """``target='paper:slug'`` works the same way — web pages as
    supplementary reading for a paper."""
    store = hub.live_store
    assert store is not None
    paper = store.insert_ref(kind="paper", slug="miller2000food", title="Food")
    handler.get(id="https://example.com/article")
    resp = handler.link(
        id="example-com-article",
        target="paper:miller2000food",
    )
    assert "+1 link" in resp.body
    web_ref = handler.store.get_ref(kind="web", id="example-com-article")
    assert web_ref is not None
    links = handler.store.links_for(web_ref.id, direction="out")
    assert any(link.dst_ref_id == paper.id for link in links)


def test_unlink_removes(handler: WebHandler, hub: Hub) -> None:
    store = hub.live_store
    assert store is not None
    mem = store.insert_ref(kind="memory", slug=None, title="the idea")
    handler.get(id="https://example.com/article")
    handler.link(id="example-com-article", target=f"memory:{mem.id}")
    resp = handler.link(
        id="example-com-article",
        target=f"memory:{mem.id}",
        mode="remove",
    )
    assert "-1 link" in resp.body


def test_link_requires_target(handler: WebHandler) -> None:
    handler.get(id="https://example.com/article")
    with pytest.raises(BadInput, match="requires target="):
        handler.link(id="example-com-article")


def test_link_bad_mode_rejected(handler: WebHandler) -> None:
    handler.get(id="https://example.com/article")
    with pytest.raises(BadInput, match="link mode must be"):
        handler.link(
            id="example-com-article",
            target="memory:1",
            mode="toggle",
        )


# ── KindSpec advertises the new verbs ───────────────────────────────


def test_kindspec_declares_search_tag_link() -> None:
    """The dispatcher uses these flags to wire tools/list — if they
    regress, ``search(kind='web')`` stops showing up in the MCP
    surface even though the handler method still exists."""
    spec = WebHandler.spec
    assert spec.supports_search is True
    assert spec.supports_search_hits is True
    assert spec.supports_tag is True
    assert spec.supports_link is True
