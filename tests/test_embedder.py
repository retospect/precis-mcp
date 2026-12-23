"""Tests for the embedder abstraction (Protocol + MockEmbedder)."""

from __future__ import annotations

import math
import sys

import pytest

from precis.embedder import (
    _BGE_M3_MAX_CHARS,
    BgeM3Embedder,
    Embedder,
    MockEmbedder,
    RemoteEmbedder,
    make_embedder,
)


class TestMockEmbedder:
    def test_default_dim(self) -> None:
        e = MockEmbedder()
        assert e.dim == 1024
        assert e.model == "mock"

    def test_custom_dim(self) -> None:
        e = MockEmbedder(dim=64)
        v = e.embed_one("hello")
        assert len(v) == 64

    def test_zero_dim_raises(self) -> None:
        with pytest.raises(ValueError):
            MockEmbedder(dim=0)

    def test_deterministic(self) -> None:
        e = MockEmbedder(dim=32)
        a = e.embed_one("the quick brown fox")
        b = e.embed_one("the quick brown fox")
        assert a == b

    def test_different_text_different_vectors(self) -> None:
        e = MockEmbedder(dim=32)
        a = e.embed_one("alpha")
        b = e.embed_one("beta")
        assert a != b

    def test_unit_norm(self) -> None:
        e = MockEmbedder(dim=128)
        v = e.embed_one("normalize me")
        norm = math.sqrt(sum(x * x for x in v))
        assert abs(norm - 1.0) < 1e-6

    def test_batch_matches_one_by_one(self) -> None:
        e = MockEmbedder(dim=64)
        texts = ["a", "b", "c"]
        batch = e.embed(texts)
        one_by_one = [e.embed_one(t) for t in texts]
        assert batch == one_by_one

    def test_empty_batch(self) -> None:
        e = MockEmbedder(dim=32)
        assert e.embed([]) == []


class TestMakeEmbedder:
    def test_mock_factory(self) -> None:
        e = make_embedder("mock", dim=64)
        assert isinstance(e, MockEmbedder)
        assert e.dim == 64

    def test_unknown_name_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown embedder"):
            make_embedder("nonsense")

    def test_bge_m3_construction_is_lazy(self) -> None:
        # Constructing the embedder must NOT load torch /
        # sentence-transformers — those are deferred to first embed()
        # to keep MCP startup fast (Windsurf and similar clients have
        # short handshake timeouts). Verifies the change in dba51f23.
        e = make_embedder("bge-m3")
        assert e.dim == 1024  # documented constant; no model load needed
        # ``model`` returns the precis **registry key** (FK target in
        # the ``embedders`` table), not the HuggingFace id. The HF id
        # ``BAAI/bge-m3`` is an internal constant the embedder uses
        # only when actually loading weights.
        assert e.model == "bge-m3"

    def test_remote_default_timeout_is_300s(self, monkeypatch) -> None:
        # embedder-wedge-hardening.md §5: the 2026-08-10 birch/alder
        # incident was a client timeout (30s) shorter than a real CPU-host
        # batch's compute time — the embedder finished, the client had
        # already hung up, and every retry recomputed (and re-timed-out
        # on) the same batch. 300s is the new floor.
        monkeypatch.delenv("PRECIS_EMBEDDER_TIMEOUT", raising=False)
        e = make_embedder("remote", url="http://127.0.0.1:8181")
        assert isinstance(e, RemoteEmbedder)
        assert e._timeout == 300.0

    def test_remote_timeout_env_override_reaches_remote_embedder(
        self, monkeypatch
    ) -> None:
        # The factory-level env fallback (used by bare `make_embedder(...)`
        # call sites that don't thread PrecisConfig.embedder_timeout
        # through explicitly).
        monkeypatch.setenv("PRECIS_EMBEDDER_TIMEOUT", "45")
        e = make_embedder("remote", url="http://127.0.0.1:8181")
        assert isinstance(e, RemoteEmbedder)
        assert e._timeout == 45.0

    def test_remote_explicit_timeout_wins_over_env(self, monkeypatch) -> None:
        monkeypatch.setenv("PRECIS_EMBEDDER_TIMEOUT", "45")
        e = make_embedder("remote", url="http://127.0.0.1:8181", timeout=12.0)
        assert isinstance(e, RemoteEmbedder)
        assert e._timeout == 12.0

    def test_bge_m3_clear_error_on_missing_dep(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "sentence_transformers", None)
        e = make_embedder("bge-m3")
        with pytest.raises(
            ImportError, match=r"sentence-transformers.*precis-mcp\[embed\]"
        ):
            e.embed_one("anything")
        with pytest.raises(ImportError, match=r"precis-mcp\[embed\]"):
            e.warmup()

    def test_installed_backend_can_still_be_warming(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.errors import Upstream

        monkeypatch.setattr(
            "precis.embedder.importlib.util.find_spec", lambda name: object()
        )
        with pytest.raises(Upstream, match="warming"):
            make_embedder("bge-m3").embed_one("anything")


class _RecordingEncoder:
    """Stand-in for ``sentence_transformers.SentenceTransformer``.

    Records every batch passed to ``encode()`` so tests can assert what
    the real model would have received. Returns deterministic
    zero-vectors so the surrounding code path runs end-to-end.
    """

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def encode(self, texts, normalize_embeddings: bool = True):
        self.calls.append(list(texts))
        return [[0.0] * self.dim for _ in texts]


class TestBgeM3CharTruncation:
    """Defensive char-level truncation in :class:`BgeM3Embedder`.

    Regression for the MPS-OOM failure on a corrupted-OCR table block
    (~192 KiB single string) that bypassed upstream chunking. Without
    truncation, sentence-transformers tried to allocate ~73 GiB on MPS
    before the tokenizer's 8192-token cap kicked in.
    """

    def _embedder_with_fake_encoder(self) -> tuple[BgeM3Embedder, _RecordingEncoder]:
        e = BgeM3Embedder()
        fake = _RecordingEncoder(dim=1024)
        e._st = fake
        return e, fake

    def test_short_text_passes_through_untruncated(self) -> None:
        e, fake = self._embedder_with_fake_encoder()
        e.embed_one("a short paragraph")
        assert fake.calls == [["a short paragraph"]]

    def test_oversized_text_is_truncated(self) -> None:
        e, fake = self._embedder_with_fake_encoder()
        big = "x" * (_BGE_M3_MAX_CHARS * 4)
        e.embed_one(big)
        sent = fake.calls[0][0]
        assert len(sent) == _BGE_M3_MAX_CHARS
        assert sent == big[:_BGE_M3_MAX_CHARS]

    def test_block_count_preserved_in_batch(self) -> None:
        # The store relies on len(texts) == len(returned_vectors). The
        # truncation guard must not split or drop any input.
        e, fake = self._embedder_with_fake_encoder()
        texts = [
            "small one",
            "y" * (_BGE_M3_MAX_CHARS * 2),
            "small two",
            "z" * (_BGE_M3_MAX_CHARS + 1),
        ]
        result = e.embed(texts)
        assert len(result) == len(texts)
        sent = fake.calls[0]
        assert len(sent) == 4
        assert sent[0] == "small one"
        assert sent[2] == "small two"
        assert len(sent[1]) == _BGE_M3_MAX_CHARS
        assert len(sent[3]) == _BGE_M3_MAX_CHARS

    def test_under_cap_inputs_pass_by_identity(self) -> None:
        # Pin the implementation choice that under-cap strings are not
        # copied (hot path stays allocation-free for typical paragraphs).
        e, fake = self._embedder_with_fake_encoder()
        small = "fits easily"
        big = "x" * (_BGE_M3_MAX_CHARS + 100)
        e.embed([small, big])
        sent = fake.calls[0]
        assert sent[0] is small
        assert sent[1] is not big

    def test_default_cap_is_safe_for_bge_m3_attention(self) -> None:
        # Sanity bound: keep the constant in a tight range so future
        # tuning is deliberate.
        assert 8_000 <= _BGE_M3_MAX_CHARS <= 32_000

    def test_empty_batch_short_circuits_before_load(self) -> None:
        # Empty batches must not trigger model load at all — important
        # for slim test environments without sentence-transformers.
        e = BgeM3Embedder()
        assert e.embed([]) == []


class TestLoadDeadline:
    """embedder-wedge-hardening.md §2 — a hung model load must EXIT, not
    hang forever behind a watchdog that just restarts into the same hang.

    ``_exit_process`` is monkeypatched so the test never actually kills
    the test process — it records the call instead. The stubbed loader
    genuinely never returns (blocks on an ``Event`` with no timeout), so
    ``_load_with_deadline`` runs on a background daemon thread; the test
    waits on the exit call rather than on the (never-returning) call
    itself.
    """

    def test_hung_loader_triggers_exit_within_deadline(self, monkeypatch) -> None:
        import threading

        from precis import embedder as embedder_mod

        exited = threading.Event()
        codes: list[int] = []

        def fake_exit(code: int) -> None:
            codes.append(code)
            exited.set()

        monkeypatch.setattr(embedder_mod, "_exit_process", fake_exit)

        def hanging_loader() -> object:
            threading.Event().wait()  # never returns
            return None  # pragma: no cover - unreachable

        t = threading.Thread(
            target=embedder_mod._load_with_deadline,
            args=(hanging_loader,),
            kwargs={"deadline_s": 0.05, "what": "test-loader"},
            daemon=True,
        )
        t.start()

        assert exited.wait(timeout=5.0), "deadline watchdog never fired"
        assert codes == [1]

    def test_fast_loader_never_triggers_exit(self, monkeypatch) -> None:
        from precis import embedder as embedder_mod

        calls: list[int] = []
        monkeypatch.setattr(embedder_mod, "_exit_process", calls.append)

        result = embedder_mod._load_with_deadline(
            lambda: "loaded", deadline_s=5.0, what="test-loader"
        )
        assert result == "loaded"
        assert calls == []

    def test_load_deadline_env_override(self, monkeypatch) -> None:
        from precis import embedder as embedder_mod

        monkeypatch.setenv(embedder_mod.PRECIS_EMBEDDER_LOAD_DEADLINE_ENV, "42")
        assert embedder_mod._load_deadline_s() == 42.0

    def test_load_deadline_default(self, monkeypatch) -> None:
        from precis import embedder as embedder_mod

        monkeypatch.delenv(
            embedder_mod.PRECIS_EMBEDDER_LOAD_DEADLINE_ENV, raising=False
        )
        assert embedder_mod._load_deadline_s() == 600.0

    def test_load_deadline_malformed_env_falls_back_to_default(
        self, monkeypatch
    ) -> None:
        from precis import embedder as embedder_mod

        monkeypatch.setenv(
            embedder_mod.PRECIS_EMBEDDER_LOAD_DEADLINE_ENV, "not-a-number"
        )
        assert embedder_mod._load_deadline_s() == 600.0


class TestProtocol:
    def test_mock_satisfies_protocol(self) -> None:
        e = MockEmbedder(dim=8)
        assert isinstance(e, Embedder)

    def test_protocol_accepts_minimal_impl(self) -> None:
        class Minimal:
            @property
            def dim(self) -> int:
                return 4

            @property
            def model(self) -> str:
                return "tiny"

            def embed(self, texts: list[str]) -> list[list[float]]:
                return [[0.0] * 4 for _ in texts]

            def embed_one(self, text: str) -> list[float]:
                return [0.0] * 4

            def is_ready(self) -> bool:
                return True

            def warmup(self) -> None:
                return None

            def unload(self) -> None:
                return None

        assert isinstance(Minimal(), Embedder)
