"""remarkable_send job_type — registration, the target-folder resolution,
and the plugin dispatch guards against a fake DispatchContext."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from precis.dispatch import Hub
from precis.handlers.draft import DraftHandler
from precis.handlers.todo import TodoHandler
from precis.workers.job_types import get_job_type, known_job_types
from precis.workers.job_types import remarkable_send as rs


def test_compile_timeout_default_and_override(monkeypatch: Any) -> None:
    # Book-scale sends need minutes; the shared 120s latexmk default timed
    # out nano-computer's ~460-page + 737-entry-biber compile (job 339649).
    monkeypatch.delenv("PRECIS_RM_COMPILE_TIMEOUT_S", raising=False)
    assert rs._compile_timeout_s() == 600
    monkeypatch.setenv("PRECIS_RM_COMPILE_TIMEOUT_S", "45")
    assert rs._compile_timeout_s() == 45


def test_remarkable_send_registered() -> None:
    spec = get_job_type("remarkable_send")
    assert spec is not None
    assert spec.dispatch is not None  # runs via plugin dispatch, not claude
    assert "claude_inproc" in spec.compatible_executors
    assert not spec.requires
    assert "remarkable_send" in known_job_types()


@dataclass
class _FakeCtx:
    store: Any
    meta: dict[str, Any]
    ref_id: int = 0
    title: str = "remarkable_send"
    events: list[tuple[str, str]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    meta_set: dict[str, Any] = field(default_factory=dict)

    def append_chunk(self, kind: str, text: str) -> None:
        self.events.append((kind, text))

    def set_meta(self, **kw: Any) -> None:
        self.meta_set.update(kw)

    def record_failure(self, reason: str) -> None:
        self.failures.append(reason)


def _arm_paired_device(monkeypatch: Any, login: str = "reto") -> None:
    """Pair ``login``'s own device in the vault — there is no
    deployment-wide fallback secret, so every test that needs the
    credential gate open needs a concrete per-user vault entry."""
    from precis import secrets as vault_mod

    box = {f"REMARKABLE_RMAPI_CONFIG:{login}": "devicetoken: t\n"}
    monkeypatch.setattr(
        vault_mod,
        "get_secret",
        lambda n, *, store=None, default=None: box.get(n, default),
    )


def _project_and_draft(hub: Hub) -> str:
    receipt = TodoHandler(hub=hub).put(text="proj").body
    match = re.search(r'"id": (\d+)', receipt)
    assert match, receipt
    pid = int(match[1])
    DraftHandler(hub=hub).put(id="d1", title="T", project=pid)
    DraftHandler(hub=hub).put(
        id="d1", chunk_kind="paragraph", text="prose.", at={"last": True}
    )
    return "d1"


def test_target_folder_default_setting_and_override(hub: Hub) -> None:
    from precis.budget.settings import set_setting

    ctx = _FakeCtx(store=hub.live_store, meta={})
    # no setting → default
    assert rs._target_folder(ctx, {}) == "/Precis"
    # app_settings value wins over the default
    set_setting(hub.live_store, rs.TARGET_FOLDER_KEY, "/Reading")
    assert rs._target_folder(ctx, {}) == "/Reading"
    # an explicit params.folder wins over the setting
    assert rs._target_folder(ctx, {"folder": "/Inbox"}) == "/Inbox"


def test_dispatch_fails_without_credential(hub: Hub, monkeypatch: Any) -> None:
    """No ``params.user`` at all (no signed-in user threaded in) fails with
    a message pointing at signing in + pairing, not a generic credential
    error — there is no deployment-wide secret to check instead."""
    monkeypatch.delenv("REMARKABLE_RMAPI_CONFIG", raising=False)
    monkeypatch.delenv("REMARKABLE_TOKEN", raising=False)
    slug = _project_and_draft(hub)
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(store=hub.live_store, meta={"params": {"draft": slug}})
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert any("no signed-in user" in f for f in ctx.failures), ctx.failures


def test_dispatch_fails_without_latexmk(hub: Hub, monkeypatch: Any) -> None:
    # Credential present (so we get past the gate), but the test host has no
    # latexmk → the send fails cleanly before any upload is attempted.
    _arm_paired_device(monkeypatch)
    monkeypatch.setenv("PRECIS_LATEXMK_BIN", "definitely-not-a-real-latexmk-bin")
    slug = _project_and_draft(hub)
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert any("latexmk" in f for f in ctx.failures), ctx.failures


def test_dispatch_compiles_with_send_scoped_timeout(hub: Hub, monkeypatch: Any) -> None:
    # The compile call must carry _compile_timeout_s(), not the shared
    # 120s default that timed out nano-computer's book-scale send.
    import precis.export.compile as compile_mod
    from precis.export.compile import CompileResult

    _arm_paired_device(monkeypatch)
    monkeypatch.setenv("PRECIS_RM_COMPILE_TIMEOUT_S", "777")
    monkeypatch.setattr(compile_mod, "have_latexmk", lambda: True)
    seen: dict[str, Any] = {}

    def _fake_compile(out_dir: Any, *, timeout_s: int | None = None) -> CompileResult:
        seen["timeout_s"] = timeout_s
        return CompileResult(ok=False, pdf=None, returncode=1, log_tail="stub")

    monkeypatch.setattr(compile_mod, "compile_pdf", _fake_compile)
    slug = _project_and_draft(hub)
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert seen["timeout_s"] == 777
    assert any("latexmk failed" in f for f in ctx.failures), ctx.failures


def test_placeholder_figures_waives_imageless_gate(hub: Hub, monkeypatch: Any) -> None:
    """An image-less (caption-only) figure blocks the send by default, but the
    ``placeholder_figures`` opt-in waives it — proven by dispatch reaching the
    later latexmk failure — and logs a placeholder warning event."""
    _arm_paired_device(monkeypatch)
    monkeypatch.setenv("PRECIS_LATEXMK_BIN", "definitely-not-a-real-latexmk-bin")
    slug = _project_and_draft(hub)
    DraftHandler(hub=hub).put(
        id=slug, chunk_kind="figure", text="Fig 1: planned TEM observation."
    )
    spec = get_job_type("remarkable_send")
    assert spec is not None and spec.dispatch is not None
    ctx = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    spec.dispatch(ctx, spec)
    assert any("not cleared" in f for f in ctx.failures), ctx.failures
    ctx2 = _FakeCtx(
        store=hub.live_store,
        meta={"params": {"draft": slug, "user": "reto", "placeholder_figures": True}},
    )
    spec.dispatch(ctx2, spec)
    assert not any("not cleared" in f for f in ctx2.failures), ctx2.failures
    assert any("latexmk" in f for f in ctx2.failures), ctx2.failures
    assert any("placeholder" in t for _k, t in ctx2.events), ctx2.events


def test_placeholder_figures_withholds_a_licensing_block(
    hub: Hub, monkeypatch: Any
) -> None:
    """Under ``placeholder_figures`` a third-party figure WITH a real image and
    no granted permission no longer fails the send: its handle is passed to
    the exporter as ``withheld_figures``. Without the opt-in it is a hard
    stop."""
    import base64

    from precis.export import compile as compile_mod
    from precis.export import latex as latex_mod

    _arm_paired_device(monkeypatch)
    slug = _project_and_draft(hub)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
    DraftHandler(hub=hub).put(
        id=slug,
        chunk_kind="figure",
        text="Fig 1 (borrowed).",
        image=png,
        origin="third_party",
        permission={"publisher": "X", "permission_id": "Y", "status": "requested"},
    )
    spec = get_job_type("remarkable_send")
    assert spec is not None and spec.dispatch is not None
    seen: dict[str, Any] = {}

    def _fake_export(*_a: Any, **kw: Any) -> Any:
        seen.update(kw)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr(latex_mod, "export_draft", _fake_export)
    monkeypatch.setattr(compile_mod, "have_latexmk", lambda: True)

    # Without the opt-in: still a hard stop, exporter never reached.
    ctx0 = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    spec.dispatch(ctx0, spec)
    assert any("not cleared" in f for f in ctx0.failures), ctx0.failures
    assert not seen

    ctx = _FakeCtx(
        store=hub.live_store,
        meta={"params": {"draft": slug, "user": "reto", "placeholder_figures": True}},
    )
    spec.dispatch(ctx, spec)
    assert not any("not cleared" in f for f in ctx.failures), ctx.failures
    assert any("withheld" in t for _k, t in ctx.events), ctx.events
    handle = next(iter(seen["withheld_figures"]))
    assert handle.startswith("dc")
    assert any(handle in t for _k, t in ctx.events), ctx.events


def test_dispatch_fails_on_unknown_draft(hub: Hub) -> None:
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(store=hub.live_store, meta={"params": {"draft": "nope"}})
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert any("no draft" in f for f in ctx.failures)


def test_dispatch_fails_without_credential_mentions_account_pairing(
    hub: Hub, monkeypatch: Any
) -> None:
    """The failure message points at self-service pairing, not just the vault."""
    monkeypatch.delenv("REMARKABLE_RMAPI_CONFIG", raising=False)
    monkeypatch.delenv("REMARKABLE_TOKEN", raising=False)
    slug = _project_and_draft(hub)
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert any("/account" in f for f in ctx.failures), ctx.failures


def test_dispatch_threads_the_user_param_into_the_credential_gate(
    hub: Hub, monkeypatch: Any
) -> None:
    """A per-user vault credential (no global one) must satisfy the gate
    when ``params.user`` names that login — proves the job threads
    ``params.user`` into ``remarkable_configured(..., login=...)``."""
    from precis import secrets as vault_mod

    monkeypatch.delenv("REMARKABLE_RMAPI_CONFIG", raising=False)
    monkeypatch.delenv("REMARKABLE_TOKEN", raising=False)
    box = {"REMARKABLE_RMAPI_CONFIG:reto": "devicetoken: t\n"}
    monkeypatch.setattr(
        vault_mod,
        "get_secret",
        lambda n, *, store=None, default=None: box.get(n, default),
    )
    # Latexmk is not installed on the test host, so dispatch fails a step
    # *after* the credential gate — proving the gate itself passed.
    monkeypatch.setenv("PRECIS_LATEXMK_BIN", "definitely-not-a-real-latexmk-bin")
    slug = _project_and_draft(hub)
    spec = get_job_type("remarkable_send")
    ctx = _FakeCtx(
        store=hub.live_store, meta={"params": {"draft": slug, "user": "reto"}}
    )
    assert spec is not None and spec.dispatch is not None
    spec.dispatch(ctx, spec)
    assert any("latexmk" in f for f in ctx.failures), ctx.failures
    assert not any("credential" in f for f in ctx.failures), ctx.failures
