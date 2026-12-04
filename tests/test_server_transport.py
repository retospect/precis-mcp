"""``precis serve``'s optional network transport (§H cycle b, deliverable 3
— the sandbox_run ``precis_access:read`` callback): the bearer-token
gate that guards ``sse``/``streamable-http``, and ``main()``'s
transport branching. ``stdio`` — every existing caller — must stay
byte-identical; the pure token-check function and the ASGI middleware
wrapping it are unit-tested directly, mirroring
``test_edit_schema.py``'s precedent for importing ``precis.server``
narrowly (not through the full MCP tool-dispatch surface).
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from precis import server

_NEEDS_SIGHUP = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: precis.install_watchdog reads signal.SIGHUP at import",
)

# ── pure token check ────────────────────────────────────────────────


def test_check_bearer_token_accepts_exact_match() -> None:
    assert server._check_bearer_token("Bearer tok123", "tok123") is True


def test_check_bearer_token_rejects_missing_header() -> None:
    assert server._check_bearer_token(None, "tok123") is False


def test_check_bearer_token_rejects_wrong_token() -> None:
    assert server._check_bearer_token("Bearer wrong", "tok123") is False


def test_check_bearer_token_rejects_missing_bearer_prefix() -> None:
    assert server._check_bearer_token("tok123", "tok123") is False


def test_check_bearer_token_rejects_empty_expected_mismatch() -> None:
    # An empty header never matches even a would-be-empty expected token —
    # the caller (main()) already refuses to start with no token at all.
    assert server._check_bearer_token("", "tok123") is False


def test_check_bearer_token_uses_constant_time_compare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 4: must delegate to secrets.compare_digest (constant-time),
    # not a plain ``==`` that short-circuits on the first mismatch — spy
    # on the real implementation to prove it's actually invoked, not just
    # that the boolean result happens to match.
    calls: list[tuple[str, str]] = []
    real_compare_digest = server.secrets.compare_digest

    def spy(a: str, b: str) -> bool:
        calls.append((a, b))
        return bool(real_compare_digest(a, b))

    monkeypatch.setattr(server.secrets, "compare_digest", spy)
    assert server._check_bearer_token("Bearer tok123", "tok123") is True
    assert calls == [("Bearer tok123", "Bearer tok123")]


# ── ASGI middleware (Starlette TestClient) ─────────────────────────


def _tiny_app() -> Any:
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def _ok(request: Any) -> Any:
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/probe", _ok)])


def test_install_token_auth_rejects_missing_token() -> None:
    from starlette.testclient import TestClient

    app = _tiny_app()
    server._install_token_auth(app, token="s3cr3t")
    client = TestClient(app)
    resp = client.get("/probe")
    assert resp.status_code == 401


def test_install_token_auth_rejects_wrong_token() -> None:
    from starlette.testclient import TestClient

    app = _tiny_app()
    server._install_token_auth(app, token="s3cr3t")
    client = TestClient(app)
    resp = client.get("/probe", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


def test_install_token_auth_accepts_correct_token() -> None:
    from starlette.testclient import TestClient

    app = _tiny_app()
    server._install_token_auth(app, token="s3cr3t")
    client = TestClient(app)
    resp = client.get("/probe", headers={"Authorization": "Bearer s3cr3t"})
    assert resp.status_code == 200
    assert resp.text == "ok"


@pytest.mark.parametrize(
    "bindings",
    ["{secret", "[]", '{"secret": "pcb"}', json.dumps({"a" * 64: "secret"})],
)
def test_malformed_domain_bindings_refuse_startup_without_echo(
    bindings: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(server._TOKEN_DOMAINS_ENV, bindings)
    with pytest.raises(ValueError, match=server._TOKEN_DOMAINS_ENV) as error:
        server._install_token_auth(_tiny_app(), token="test-token")
    assert "secret" not in str(error.value)


# ── per-slice bearer grants (gr543694) ─────────────────────────────


def _scope_echo_app() -> Any:
    """A Starlette app whose /probe echoes the grant the middleware stamped."""
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    from precis import principal, slice_tokens

    async def _probe(request: Any) -> Any:
        scope = request.scope
        return PlainTextResponse(
            f"{scope.get(slice_tokens.SCOPE_SLICE_ID)}"
            f"|{scope.get(slice_tokens.SCOPE_AGENTLOG_ID)}"
            f"|{scope.get(principal.SCOPE_INSTALL)}"
        )

    return Starlette(routes=[Route("/probe", _probe)])


def test_install_token_auth_accepts_a_minted_slice_token(tmp_path: Any) -> None:
    from starlette.testclient import TestClient

    from precis import slice_tokens

    app = _scope_echo_app()
    server._install_token_auth(app, token="s3cr3t", slice_dir=tmp_path)
    token = slice_tokens.mint(tmp_path, "td42", agentlog_id=777)
    resp = TestClient(app).get("/probe", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.text == "td42|777|None"  # the grant reaches the ASGI scope


def test_install_token_auth_stamps_install_on_the_shared_token(
    tmp_path: Any,
) -> None:
    from starlette.testclient import TestClient

    app = _scope_echo_app()
    server._install_token_auth(app, token="s3cr3t", slice_dir=tmp_path)
    resp = TestClient(app).get("/probe", headers={"Authorization": "Bearer s3cr3t"})
    assert resp.status_code == 200
    assert resp.text == "None|None|True"  # install stamp, no grant stamps


def test_install_token_auth_clears_stale_stamps(tmp_path: Any) -> None:
    """An upstream layer's leftover stamps never reach dispatch: the
    middleware pops every auth key before checking this request's own
    credential — a slice call re-stamps its grant only, an install call
    the install flag only."""
    from starlette.testclient import TestClient
    from starlette.types import ASGIApp, Receive, Scope, Send

    from precis import principal, slice_tokens

    class _StaleStamps:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            scope[principal.SCOPE_INSTALL] = True
            scope[slice_tokens.SCOPE_SLICE_ID] = "td99"
            scope[slice_tokens.SCOPE_AGENTLOG_ID] = 1
            await self.app(scope, receive, send)

    app = _scope_echo_app()
    server._install_token_auth(app, token="s3cr3t", slice_dir=tmp_path)
    app.add_middleware(_StaleStamps)  # outermost: injects before auth pops
    client = TestClient(app)
    resp = client.get("/probe", headers={"Authorization": "Bearer s3cr3t"})
    assert resp.status_code == 200
    assert resp.text == "None|None|True"  # stale grant stamps popped
    token = slice_tokens.mint(tmp_path, "td42")
    resp = client.get("/probe", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.text == "td42|None|None"  # stale install stamp popped


def test_install_token_auth_rejects_a_revoked_slice_token(tmp_path: Any) -> None:
    from starlette.testclient import TestClient

    from precis import slice_tokens

    app = _tiny_app()
    server._install_token_auth(app, token="s3cr3t", slice_dir=tmp_path)
    token = slice_tokens.mint(tmp_path, "td42")
    client = TestClient(app)
    slice_tokens.revoke(tmp_path, "td42")
    resp = client.get("/probe", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    # an unknown td<id>.<hex> shape never reaches the filesystem lookup
    resp = client.get("/probe", headers={"Authorization": f"Bearer td99.{'a' * 64}"})
    assert resp.status_code == 401


# ── credential-class allow-list (PRECIS_MCP_CREDENTIAL_CLASSES) ──

_BEARER = {"Authorization": "Bearer s3cr3t"}


def _class_client(classes: Any, *, token: str | None = "s3cr3t", slice_dir: Any = None):
    from starlette.testclient import TestClient

    app = _scope_echo_app()
    server._install_token_auth(app, token=token, slice_dir=slice_dir, classes=classes)
    return TestClient(app)


def test_oauth_only_gate_refuses_install_and_slice_like_a_wrong_token(
    tmp_path: Any,
) -> None:
    from precis import slice_tokens

    client = _class_client(frozenset({"oauth"}), slice_dir=tmp_path)
    grant = slice_tokens.mint(tmp_path, "td42")
    wrong = client.get("/probe", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    for header in (_BEARER, {"Authorization": f"Bearer {grant}"}):
        refused = client.get("/probe", headers=header)
        assert refused.status_code == 401
        assert refused.content == wrong.content
        assert dict(refused.headers) == dict(wrong.headers)


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("name", ["install", "slice"])
def test_install_and_slice_are_accepted_only_when_listed(
    name: str, listed: bool, tmp_path: Any
) -> None:
    from precis import slice_tokens

    classes = frozenset({name} if listed else {"oauth"})
    client = _class_client(classes, slice_dir=tmp_path)
    header = (
        _BEARER
        if name == "install"
        else {"Authorization": f"Bearer {slice_tokens.mint(tmp_path, 'td42')}"}
    )
    assert client.get("/probe", headers=header).status_code == (200 if listed else 401)


def test_default_classes_accept_install_and_slice(tmp_path: Any) -> None:
    from precis import slice_tokens

    grant = slice_tokens.mint(tmp_path, "td42")
    for classes in (None, frozenset(server.mcp_identity.CREDENTIAL_CLASSES)):
        client = _class_client(classes, slice_dir=tmp_path)
        assert client.get("/probe", headers=_BEARER).status_code == 200
        header = {"Authorization": f"Bearer {grant}"}
        assert client.get("/probe", headers=header).status_code == 200


def test_the_install_check_never_runs_without_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from precis import slice_tokens

    def _unexpected(*args: Any) -> bool:
        raise AssertionError("install check ran")

    monkeypatch.setattr(server, "_check_bearer_token", _unexpected)
    client = _class_client(frozenset({"slice"}), token=None, slice_dir=tmp_path)
    grant = slice_tokens.mint(tmp_path, "td42")
    assert client.get("/probe", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/probe").status_code == 401
    header = {"Authorization": f"Bearer {grant}"}
    assert client.get("/probe", headers=header).status_code == 200


def test_install_accepted_without_a_token_raises() -> None:
    for classes in (None, frozenset({"install"}), frozenset({"install", "oauth"})):
        for token in (None, ""):
            with pytest.raises(ValueError, match="PRECIS_MCP_CREDENTIAL_CLASSES"):
                server._install_token_auth(_tiny_app(), token=token, classes=classes)
    # not accepted: no token needed
    server._install_token_auth(_tiny_app(), token=None, classes=frozenset({"slice"}))


def _stub_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    async def fake_serve(self: Any, sockets: Any = None) -> None:
        return None

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    # configure_transport / the icon swap mutate these; keep them test-local.
    monkeypatch.setattr(server, "mcp", FastMCP("classes-test"))
    monkeypatch.setattr(server, "_MCP_ICONS", list(server._MCP_ICONS))
    monkeypatch.delenv("PRECIS_MCP_SLICE_TOKEN_DIR", raising=False)
    monkeypatch.delenv("PRECIS_MCP_CREDENTIAL_CLASSES", raising=False)


def _configure_oauth(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    if on:
        monkeypatch.setenv("PRECIS_OAUTH_ISSUER", "https://auth.example")
        monkeypatch.setenv("PRECIS_OAUTH_RESOURCE", "https://mcp.example:8443/mcp")
    else:
        monkeypatch.delenv("PRECIS_OAUTH_ISSUER", raising=False)
        monkeypatch.delenv("PRECIS_OAUTH_RESOURCE", raising=False)


def test_run_network_transport_passes_the_parsed_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_serve(monkeypatch)
    seen: list[Any] = []
    monkeypatch.setattr(
        server, "_install_token_auth", lambda app, **kw: seen.append(kw["classes"])
    )
    kwargs: dict[str, Any] = {
        "transport": "streamable-http",
        "host": "127.0.0.1",
        "port": 1,
        "token": "tok",
    }
    server._run_network_transport(**kwargs)
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", " Install, SLICE\toauth ")
    server._run_network_transport(**kwargs)
    assert seen == [
        frozenset(server.mcp_identity.CREDENTIAL_CLASSES),
        frozenset({"install", "slice", "oauth"}),
    ]
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth,bearer")
    with pytest.raises(ValueError, match="PRECIS_MCP_CREDENTIAL_CLASSES.*bearer"):
        server._run_network_transport(**kwargs)


def test_oauth_only_endpoint_starts_without_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_serve(monkeypatch)
    _configure_oauth(monkeypatch, True)
    monkeypatch.setattr(server, "_runtime", SimpleNamespace(store=object()))
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth")
    server._run_network_transport(
        transport="streamable-http", host="127.0.0.1", port=1, token=None
    )


@pytest.mark.parametrize(
    ("classes", "oauth", "store", "transport", "token"),
    [
        ("oauth", False, True, "streamable-http", None),  # no OAuth configuration
        ("oauth", True, False, "streamable-http", None),  # no store
        ("oauth", True, True, "sse", None),  # legacy SSE carries no OAuth
        ("personal", False, False, "streamable-http", None),  # no store
        ("capability", False, True, "sse", None),  # streamable-http only
        ("slice", False, True, "streamable-http", None),  # no slice dir
        ("install", False, True, "streamable-http", None),  # no token
    ],
)
def test_startup_refuses_when_no_accepted_class_can_authenticate(
    monkeypatch: pytest.MonkeyPatch,
    classes: str,
    oauth: bool,
    store: bool,
    transport: str,
    token: str | None,
) -> None:
    _stub_serve(monkeypatch)
    _configure_oauth(monkeypatch, oauth)
    monkeypatch.setattr(
        server, "_runtime", SimpleNamespace(store=object() if store else None)
    )
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", classes)
    with pytest.raises(ValueError, match="PRECIS_MCP_CREDENTIAL_CLASSES"):
        server._run_network_transport(
            transport=transport, host="127.0.0.1", port=1, token=token
        )


def test_startup_needs_only_one_usable_class(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A class that cannot authenticate is tolerated beside one that can."""
    _stub_serve(monkeypatch)
    _configure_oauth(monkeypatch, False)
    monkeypatch.setattr(server, "_runtime", SimpleNamespace(store=None))
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth slice")
    monkeypatch.setenv("PRECIS_MCP_SLICE_TOKEN_DIR", str(tmp_path))
    server._run_network_transport(
        transport="streamable-http", host="127.0.0.1", port=1, token=None
    )


def _stub_main(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.setattr(
        server, "_run_network_transport", lambda **kw: captured.update(kw)
    )
    monkeypatch.setattr(
        "precis.install_watchdog.install_drain_signal", lambda **kw: False
    )
    return captured


@_NEEDS_SIGHUP
def test_main_without_install_never_consults_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _stub_main(monkeypatch)
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth")
    monkeypatch.setenv("PRECIS_MCP_TOKEN", "from-env")
    monkeypatch.setattr(
        server,
        "mounted_secret",
        lambda name: pytest.fail("the token secret must not be read"),
    )
    server.main(transport="streamable-http", token="from-arg")
    assert captured["token"] is None


@_NEEDS_SIGHUP
def test_main_with_install_listed_still_requires_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _stub_main(monkeypatch)
    monkeypatch.delenv("PRECIS_MCP_TOKEN", raising=False)
    monkeypatch.setattr(server, "mounted_secret", lambda name: None)
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth, install")
    with pytest.raises(ValueError, match="requires --token"):
        server.main(transport="streamable-http")
    monkeypatch.setenv("PRECIS_MCP_TOKEN", "from-env")
    server.main(transport="streamable-http")
    assert captured["token"] == "from-env"


@_NEEDS_SIGHUP
def test_main_rejects_an_unknown_class_before_the_token_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_main(monkeypatch)
    monkeypatch.delenv("PRECIS_MCP_TOKEN", raising=False)
    monkeypatch.setenv("PRECIS_MCP_CREDENTIAL_CLASSES", "oauth,static")
    with pytest.raises(ValueError, match="PRECIS_MCP_CREDENTIAL_CLASSES.*static"):
        server.main(transport="streamable-http")


# ── session idle timeout + /mcp session-id logging (gr538272) ─────


def test_session_idle_timeout_reaches_the_session_manager() -> None:
    """The 24 h override must land on the SDK's session manager, not just
    ``FastMCP.settings`` — ``streamable_http_app()`` is the conduit that
    builds ``StreamableHTTPSessionManager`` from the setting."""
    server.mcp.streamable_http_app()
    manager = server.mcp.session_manager
    assert manager.session_idle_timeout == 24 * 60 * 60


def _session_status_app() -> Any:
    """A Starlette app whose /mcp endpoint returns the status the caller
    asks for via ``x-status`` — body ``x-body`` or ``the-body`` — wrapped
    in the session-log middleware."""
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def _endpoint(request: Any) -> Any:
        return PlainTextResponse(
            request.headers.get("x-body", "the-body"),
            status_code=int(request.headers["x-status"]),
        )

    app = Starlette(
        routes=[
            Route("/mcp", _endpoint, methods=["POST"]),
            Route("/other", _endpoint, methods=["POST"]),
        ]
    )
    server._install_session_log(app, mcp_path="/mcp")
    return app


def test_session_log_middleware_logs_the_id_hash_on_a_404(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 404 carries the sha256[:8] hash of Mcp-Session-Id; status and
    body pass through untouched (the MCP spec requires the 404)."""
    from starlette.testclient import TestClient

    raw_id = "deadbeefsessionid0123456789abcdef"
    client = TestClient(_session_status_app())
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post(
            "/mcp", headers={"x-status": "404", "mcp-session-id": raw_id}
        )

    expected = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
    messages = [r.getMessage() for r in caplog.records]
    assert any("404" in m and expected in m for m in messages)
    assert resp.status_code == 404
    assert resp.text == "the-body"


def test_session_log_middleware_marks_a_missing_id_on_a_400(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The resend-without-id case answers 400 and logs ``session=-`` —
    there is no id to hash."""
    from starlette.testclient import TestClient

    client = TestClient(_session_status_app())
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post("/mcp", headers={"x-status": "400"})

    assert any("session=-" in r.getMessage() for r in caplog.records)
    assert resp.status_code == 400
    assert resp.text == "the-body"


def test_session_log_middleware_never_logs_the_raw_session_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from starlette.testclient import TestClient

    raw_id = "deadbeefsessionid0123456789abcdef"
    client = TestClient(_session_status_app())
    with caplog.at_level(logging.DEBUG, logger="precis.server"):
        client.post("/mcp", headers={"x-status": "404", "mcp-session-id": raw_id})
        client.post("/mcp", headers={"x-status": "400", "mcp-session-id": raw_id})

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert raw_id not in logged


def test_session_log_middleware_ignores_ok_and_other_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from starlette.testclient import TestClient

    client = TestClient(_session_status_app())
    with caplog.at_level(logging.DEBUG, logger="precis.server"):
        client.post("/mcp", headers={"x-status": "200"})
        client.post("/other", headers={"x-status": "404"})

    assert not [r for r in caplog.records if "session=" in r.getMessage()]


# ── missing-session-id recovery + failure-line detail (gr660591) ──


def _edge_app(*installers: Any) -> Any:
    """A Starlette /mcp endpoint echoing its request body, wrapped in the
    given middleware installers — applied in order, so the first lands
    innermost exactly like ``_run_network_transport``."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def _endpoint(request: Any) -> Any:
        return JSONResponse({"echo": (await request.body()).decode("utf-8")})

    app = Starlette(
        routes=[Route("/mcp", _endpoint, methods=["GET", "POST", "DELETE"])]
    )
    for install in installers:
        install(app, mcp_path="/mcp")
    return app


def _tools_call_body() -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get", "arguments": {}},
        }
    ).encode("utf-8")


def _initialize_body() -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        }
    ).encode("utf-8")


def test_session_recover_answers_a_missing_id_like_a_stale_session() -> None:
    """The SDK's bare ``400 Missing session ID`` never reaches the client:
    a session-id-less non-initialize POST gets the stale-session 404 +
    ``mcp-session-error: reinitialize`` it already recovers from
    (gr660591)."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.post("/mcp", content=_tools_call_body())
    assert resp.status_code == 404
    assert resp.headers["mcp-session-error"] == "reinitialize"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["error"]["message"] == "Session not found"
    notified = client.post(
        "/mcp",
        content=json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ).encode("utf-8"),
    )
    assert notified.status_code == 404
    assert notified.headers["mcp-session-error"] == "reinitialize"


def test_session_recover_lets_a_bare_initialize_through() -> None:
    """``initialize`` is the one request that must arrive without an id —
    it passes through with its body intact."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.post("/mcp", content=_initialize_body())
    assert resp.status_code == 200
    assert resp.json()["echo"] == _initialize_body().decode("utf-8")


def test_session_recover_answers_a_missing_id_on_get_and_delete() -> None:
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    for method in ("GET", "DELETE"):
        resp = client.request(method, "/mcp")
        assert resp.status_code == 404
        assert resp.headers["mcp-session-error"] == "reinitialize"


def test_session_recover_never_intercepts_a_present_id() -> None:
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.post(
        "/mcp",
        content=_tools_call_body(),
        headers={"mcp-session-id": "deadbeefsessionid0123456789abcdef"},
    )
    assert resp.status_code == 200
    assert resp.json()["echo"] == _tools_call_body().decode("utf-8")


def test_session_recover_answers_an_unreadable_body_with_404() -> None:
    """A body that cannot name an ``initialize`` cannot open a session."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.post("/mcp", content=b"{not json")
    assert resp.status_code == 404
    assert resp.headers["mcp-session-error"] == "reinitialize"


def test_session_recover_leaves_other_methods_to_the_app() -> None:
    """OPTIONS and friends sit outside the session grammar — the app's
    own answer (a 405 here) stands, not the recovery's 404."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.request("OPTIONS", "/mcp")
    assert resp.status_code == 405
    assert "mcp-session-error" not in resp.headers


def test_session_log_names_the_rpc_method_and_error_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The failure line now carries the JSON-RPC method the client
    attempted and an excerpt of the error body — what an upstream report
    needs (gr660591). The synthesized missing-id 404 logs the same way."""
    from starlette.testclient import TestClient

    client = TestClient(
        _edge_app(server._install_session_recover, server._install_session_log)
    )
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post("/mcp", content=_tools_call_body())

    assert resp.status_code == 404
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "session=-" in m and "rpc=tools/call" in m and "Session not found" in m
        for m in messages
    )


def test_session_log_replays_the_request_body_to_the_app() -> None:
    """Buffering the POST for the failure line must not eat it — the app
    still reads the body whole."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_log))
    resp = client.post("/mcp", content=_tools_call_body())
    assert resp.status_code == 200
    assert resp.json()["echo"] == _tools_call_body().decode("utf-8")


def test_session_log_sanitizes_sdk_validation_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SDK's 400 on an unvalidateable request echoes Pydantic's
    ``str`` — ``input_value`` spans carry the client's tool arguments
    verbatim, and this logger is outside the protocol payload filters.
    The failure line must keep only the dump's static first line, like
    the wire-log filters do for shared/session.py (review td661882)."""
    from starlette.testclient import TestClient

    leak = "PRIVATE-CLIENT-DATA"
    sdk_body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "server-error",
            "error": {
                "code": -32600,
                "message": (
                    "Validation error: 1 validation error for JSONRPCRequest\n"
                    "params.arguments\n"
                    "  Input should be a valid dictionary [type=dict_type, "
                    f"input_value={{'text': '{leak}'}}, input_type=dict]\n"
                    "    For further information visit "
                    "https://errors.pydantic.dev/2.12/v/dict_type"
                ),
            },
        }
    )
    client = TestClient(_session_status_app())
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post("/mcp", headers={"x-status": "400", "x-body": sdk_body})

    assert resp.status_code == 400
    messages = [r.getMessage() for r in caplog.records]
    assert any("validation error for JSONRPCRequest" in m for m in messages)
    logged = "\n".join(messages)
    assert leak not in logged
    # the location lines can carry client dict keys — first line only
    assert "params.arguments" not in logged
    assert "input_value" not in logged


def test_session_log_escapes_and_bounds_rpc_method_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Method names are client controlled: a newline must reach the log
    as an escape, not a forged second line, and a pathological name —
    or a crowd of them — is bounded (review td661882)."""
    from starlette.testclient import TestClient

    forged = "forged\nmcp POST /mcp -> 200 session=ok rpc=admin"
    long_name = "x" * 500
    batch = json.dumps(
        [
            {"jsonrpc": "2.0", "id": 1, "method": forged},
            {"jsonrpc": "2.0", "id": 2, "method": long_name},
        ]
    ).encode("utf-8")
    crowd = json.dumps(
        [
            {"jsonrpc": "2.0", "id": i, "method": f"method{i}"}
            for i in range(server._SESSION_LOG_METHODS_MAX + 2)
        ]
    ).encode("utf-8")
    client = TestClient(_session_status_app())
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post("/mcp", headers={"x-status": "404"}, content=batch)
        crowd_resp = client.post("/mcp", headers={"x-status": "404"}, content=crowd)

    assert resp.status_code == 404 == crowd_resp.status_code
    messages = [r.getMessage() for r in caplog.records]
    assert messages
    # every record is one physical line — the newline cannot forge a
    # second one — and the name logs in its escaped form
    assert all("\n" not in m for m in messages)
    logged = "\n".join(messages)
    assert "forged\\n" in logged
    # a 500-char name is cut to the per-method cap
    assert "x" * server._SESSION_LOG_METHOD_CAP in logged
    assert "x" * (server._SESSION_LOG_METHOD_CAP + 1) not in logged
    # the crowd past _SESSION_LOG_METHODS_MAX collapses into a count
    assert "(+2 more)" in logged


def test_missing_id_gets_the_stale_session_answer_on_the_real_app(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End-to-end on a real FastMCP streamable app in production
    middleware order (gr660591): a session-id-less ``tools/call`` gets
    the stale-session 404 + hint rather than the SDK's bare 400, a bare
    ``initialize`` still opens a session, an id-bearing call still
    reaches the SDK, and an unauthenticated caller still earns its 401
    before the recovery runs (it and the failure logger install inside
    the bearer gate)."""
    import asyncio

    import httpx
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("session-recover-test")
    app = mcp.streamable_http_app()
    server._install_session_recover(app, mcp_path="/mcp")
    server._install_session_log(app, mcp_path="/mcp")
    server._install_token_auth(app, token="install")
    auth = {
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer install",
    }
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "get", "arguments": {"kind": "learning", "id": "/x"}},
    }

    async def exercise() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8000",
            ) as client,
        ):
            missing = await client.post("/mcp", headers=auth, json=call)
            assert missing.status_code == 404
            assert missing.headers["mcp-session-error"] == "reinitialize"
            assert missing.json()["error"]["message"] == "Session not found"
            initialized = await client.post(
                "/mcp",
                headers=auth,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                },
            )
            assert initialized.status_code == 200
            session = initialized.headers["mcp-session-id"]
            bound = await client.post(
                "/mcp", headers={**auth, "mcp-session-id": session}, json=call
            )
            assert bound.status_code == 200
            for method in ("GET", "DELETE"):
                resp = await client.request(method, "/mcp", headers=auth)
                assert resp.status_code == 404
                assert resp.headers["mcp-session-error"] == "reinitialize"
            denied = await client.post(
                "/mcp", headers={"Accept": auth["Accept"]}, json=call
            )
            assert denied.status_code == 401

    with caplog.at_level(logging.WARNING, logger="precis.server"):
        asyncio.run(exercise())
    assert any(
        "session=-" in r.getMessage() and "rpc=tools/call" in r.getMessage()
        for r in caplog.records
    )


def test_an_unfinished_upload_does_not_delay_the_401() -> None:
    """A 401 never waits on the request body: the session middlewares
    buffer it inside the bearer gate, so an unauthenticated caller whose
    upload never finishes still earns its refusal without a single body
    read (review td661882 — the outermost logger used to drain first)."""
    import asyncio

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.types import Message

    async def _endpoint(request: Any) -> Any:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/mcp", _endpoint, methods=["POST"])])
    # Production order (innermost first): recover, log, bearer gate.
    server._install_session_recover(app, mcp_path="/mcp")
    server._install_session_log(app, mcp_path="/mcp")
    server._install_token_auth(app, token="s3cr3t")

    reads = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        # An upload that stalls: http.request chunks that never end.
        return {"type": "http.request", "body": b"x", "more_body": reads < 3}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [],
        "extensions": {},
        "client": ("127.0.0.1", 12345),
        "server": ("localhost", 8000),
    }
    asyncio.run(app(scope, receive, send))

    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert statuses == [401]
    assert reads == 0


def test_session_recover_survives_a_pathologically_nested_body() -> None:
    """``json.loads`` fails a deeply nested body with ``RecursionError``,
    not ``ValueError`` — an unreadable body still cannot be an
    ``initialize`` and earns the same 404 + reinitialize hint rather
    than a 500 (review td661882)."""
    from starlette.testclient import TestClient

    client = TestClient(_edge_app(server._install_session_recover))
    resp = client.post("/mcp", content=b"[" * 100_000)
    assert resp.status_code == 404
    assert resp.headers["mcp-session-error"] == "reinitialize"


def test_session_log_survives_a_pathologically_nested_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The failure-line ``rpc=`` lookup hits the same ``RecursionError``
    — it must degrade to ``rpc=-``, not break the emit (review
    td661882)."""
    from starlette.testclient import TestClient

    client = TestClient(_session_status_app())
    with caplog.at_level(logging.WARNING, logger="precis.server"):
        resp = client.post("/mcp", headers={"x-status": "404"}, content=b"[" * 100_000)
    assert resp.status_code == 404
    assert any("rpc=-" in r.getMessage() for r in caplog.records)


# ── main()'s transport branching (stdio stays byte-identical) ──────


@pytest.fixture(autouse=True)
def _no_nas_attest(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() starts the NAS-attest thread on ``runtime.store``; these tests
    stub the runtime as a bare object, so the thread is stubbed too."""
    monkeypatch.setattr(
        "precis.workers.heartbeat.start_nas_attest_thread", lambda *a, **k: None
    )


@_NEEDS_SIGHUP
def test_main_stdio_default_calls_mcp_run_stdio_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No transport/host/port/token ever consulted on the stdio path —
    exactly the pre-existing ``mcp.run(transport="stdio")`` call."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.setattr(server.mcp, "run", lambda transport: calls.append((transport,)))
    monkeypatch.setattr(
        server,
        "_run_network_transport",
        lambda **kw: pytest.fail("must not be called on the stdio path"),
    )

    server.main()

    assert calls == [("stdio",)]


@_NEEDS_SIGHUP
def test_main_network_transport_requires_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.delenv("PRECIS_MCP_TOKEN", raising=False)

    with pytest.raises(ValueError, match="requires --token"):
        server.main(transport="streamable-http")


@_NEEDS_SIGHUP
def test_main_network_transport_dispatches_with_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.setattr(
        server, "_run_network_transport", lambda **kw: captured.update(kw)
    )

    server.main(transport="sse", host="0.0.0.0", port=9999, token="tok")

    assert captured == {
        "transport": "sse",
        "host": "0.0.0.0",
        "port": 9999,
        "token": "tok",
        "fd": None,
        "uds": None,
    }


@_NEEDS_SIGHUP
def test_main_network_transport_passes_an_inherited_fd_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.setattr(
        server, "_run_network_transport", lambda **kw: captured.update(kw)
    )
    # main() would install a real SIGHUP drain handler (-> os._exit) in the
    # xdist worker and never restore it.
    monkeypatch.setattr(
        "precis.install_watchdog.install_drain_signal", lambda **kw: False
    )

    server.main(transport="streamable-http", token="tok", fd=7)

    assert captured["fd"] == 7


def test_run_network_transport_serves_on_the_inherited_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``fd`` the server must serve on that listening socket, not bind
    host:port itself — the supervisor keeps the port bound across restarts."""
    import socket

    import uvicorn

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    seen: list[Any] = []

    async def fake_serve(self: Any, sockets: Any = None) -> None:
        seen.append(sockets)

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    try:
        server._run_network_transport(
            transport="streamable-http",
            host="127.0.0.1",
            port=1,
            token="tok",
            fd=listener.fileno(),
        )
        assert len(seen) == 1
        (sock,) = seen[0]
        assert sock.getsockname() == listener.getsockname()
        sock.detach()  # same fd as the listener; let only the listener close it
    finally:
        listener.close()


@_NEEDS_SIGHUP
def test_main_network_transport_falls_back_to_env_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)
    monkeypatch.setattr(
        server, "_run_network_transport", lambda **kw: captured.update(kw)
    )
    monkeypatch.setenv("PRECIS_MCP_TOKEN", "from-env")

    server.main(transport="streamable-http")

    assert captured["token"] == "from-env"


@_NEEDS_SIGHUP
def test_main_rejects_unknown_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_log_version_banner", lambda: None)
    monkeypatch.setattr(server, "_init_runtime", lambda: SimpleNamespace(store=None))
    monkeypatch.setattr(server, "_warm_embedder_background", lambda runtime: None)

    with pytest.raises(ValueError, match="unknown --transport"):
        server.main(transport="carrier-pigeon", token="tok")


# ── md index background warmup (see precis.md_index package docstring) ──


def _join_warmup_threads() -> None:
    """Wait for any live ``precis-md-index-warmup`` daemon thread.

    The function under test only *starts* a background thread and
    returns immediately (mirrors ``_warm_embedder_background``); tests
    need the work actually done before asserting on its effects.
    """
    import threading

    for t in threading.enumerate():
        if t.name == "precis-md-index-warmup":
            t.join(timeout=5)
            assert not t.is_alive(), "md warmup thread outlived its test"


@pytest.fixture(autouse=True)
def _no_warmup_thread_leaks(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A warm pass still running after its test writes the process-global
    ``vectors._WARMUP_STATE`` into whichever test runs next on the worker
    (gr503085: the cold-status test saw a stray ``md_vector_warmup`` row).
    Joining at teardown pins the leak on the test that started it;
    requesting ``monkeypatch`` orders the join before its undo, so a pass
    never runs on restored module constants (e.g. a 2s retry backoff)."""
    yield
    _join_warmup_threads()


def test_warm_md_index_background_noop_on_bare_object() -> None:
    """A runtime double with no ``hub`` attribute (matches the
    ``_init_runtime`` monkeypatch other tests in this module use)
    must not raise — mirrors ``_warm_embedder_background``'s
    defensive ``getattr`` style."""
    server._warm_md_index_background(object())  # type: ignore[arg-type]


def test_warm_md_index_background_noop_when_md_not_registered() -> None:
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.runtime import PrecisRuntime

    rt = PrecisRuntime(config=PrecisConfig(), hub=boot())
    server._warm_md_index_background(rt)
    _join_warmup_threads()


def test_warm_md_index_background_noop_without_embedder(tmp_path: Any) -> None:
    """Storeless boot has no embedder; ``vector_cache`` is ``None`` on
    the handler and the warmup must no-op rather than error."""
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.runtime import PrecisRuntime

    rt = PrecisRuntime(config=PrecisConfig(), hub=boot(md_roots=f"r:{tmp_path}"))
    server._warm_md_index_background(rt)
    _join_warmup_threads()


def test_warm_md_index_background_embeds_missing_and_flushes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an embedder wired, warmup embeds every block missing from
    the vector cache and persists the cache to disk (flush)."""
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=MockEmbedder(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None
    assert handler.vector_cache is not None
    assert len(handler.vector_cache) == 0

    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert len(handler.vector_cache) > 0
    assert handler.vector_cache.npz_path.is_file()
    assert handler.vector_cache.manifest_path.is_file()


def test_warm_md_index_retries_a_transient_failure_and_records_warm(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr457326: a single timed-out batch must not strand the cache.

    The pass runs exactly once per process, so before this there was no
    "next successful pass" — one blip left md search lexical-only for the
    process's whole lifetime, which on the shared session server is every
    session on the machine.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    class _FailsOnce(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def embed(self, texts: list[str]) -> Any:
            self.attempts += 1
            if self.attempts == 1:
                # What a bare TimeoutError becomes by the time it leaves
                # RemoteEmbedder._call — the retryable classification.
                raise EmbedderUnavailable("timed out", last_status=None)
            return super().embed(texts)

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=_FailsOnce(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None and handler.vector_cache is not None

    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert len(handler.vector_cache) > 0
    assert "warm" in (vectors_mod.warmup_state() or "")


def test_warm_md_index_gives_up_and_records_a_cold_cache(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A permanently-unavailable embedder is bounded, and says so.

    Two halves of gr457326: the retry is not unbounded (a down embedder
    must not leave a thread looping for the process's life), and the
    outcome is recorded for `precis-status` instead of living only in a
    background thread's traceback.

    The outcome is "warm with gaps", not COLD: since gr459088 a
    retryable error that outlasts the per-batch budget skips that batch
    rather than aborting the pass, so even a fully-down embedder reports
    what it skipped. COLD is now reserved for a non-retryable error —
    see `test_warm_md_index_does_not_retry_a_deterministic_error`.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_ATTEMPTS", 2)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    class _AlwaysFails(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def embed(self, texts: list[str]) -> Any:
            self.attempts += 1
            raise EmbedderUnavailable("at capacity", last_status=429)

    embedder = _AlwaysFails()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )

    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert embedder.attempts == 2  # bounded, not looping forever
    state = vectors_mod.warmup_state() or ""
    assert "gaps" in state
    assert "skipped" in state
    assert "0 new" in state


def test_warm_md_index_retries_the_failing_batch_not_the_whole_pass(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass must not restart from batch 0 when a later batch fails.

    The shape gr457326's first fix got wrong, measured on the shared
    server 2026-09-30: with the retry at the pass level, a failure
    unwinds everything and the next attempt re-embeds from the start,
    so at ~315 batches a first-batch failure means no batch ever lands.
    Here batch 2 fails once; the assertion is that batches 0 and 1 are
    embedded exactly once each — i.e. the retry resumed in place.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_SIZE", 1)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text(
        "# One\n\nAlpha body.\n\n# Two\n\nBeta body.\n\n# Three\n\nGamma body.\n",
        encoding="utf-8",
    )

    class _ThirdBatchFailsOnce(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.batches: list[list[str]] = []
            self.failed = False

        def embed(self, texts: list[str]) -> Any:
            self.batches.append(list(texts))
            if len(self.batches) == 3 and not self.failed:
                self.failed = True
                raise EmbedderUnavailable("at capacity", last_status=429)
            return super().embed(texts)

    embedder = _ThirdBatchFailsOnce()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None and handler.vector_cache is not None

    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert "warm" in (vectors_mod.warmup_state() or "")
    # The first two batches went out once each — no restart from zero.
    first_two = embedder.batches[:2]
    for sent in first_two:
        assert embedder.batches.count(sent) == 1
    # The failing batch is the only one sent twice.
    assert embedder.batches[2] == embedder.batches[3]


def test_warm_md_index_honours_the_services_retry_after_hint(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 carrying `retry_after_s` overrides the backoff ladder.

    The admission queue knows when it will have room; guessing 30s at a
    429 that clears in 0.6s is what burned the retry budget in the
    measured failure.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 99.0)  # never used
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    slept: list[float] = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    class _BusyOnce(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def embed(self, texts: list[str]) -> Any:
            self.calls += 1
            if self.calls == 1:
                raise EmbedderUnavailable(
                    "at capacity", retry_after_s=0.25, last_status=429
                )
            return super().embed(texts)

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=_BusyOnce(), md_roots=f"r:{root}")
    )
    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert slept == [0.25]  # the hint, not the 99s ladder
    assert "warm" in (vectors_mod.warmup_state() or "")


def test_warm_md_index_does_not_retry_a_deterministic_error(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only `EmbedderUnavailable` is retryable.

    A dim mismatch or a short vector list is deterministic — retrying it
    six times per batch across hundreds of batches would turn a config
    error into a hang, so it fails the pass on the first occurrence.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    class _Misconfigured(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def embed(self, texts: list[str]) -> Any:
            self.calls += 1
            raise ValueError("dim mismatch: 512 != 1024")

    embedder = _Misconfigured()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )
    server._warm_md_index_background(rt)
    _join_warmup_threads()

    assert embedder.calls == 1  # no retry at all
    state = vectors_mod.warmup_state() or ""
    assert "COLD" in state
    assert "ValueError" in state


def test_cold_md_search_rearms_the_warm_pass(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search against an incomplete cache starts another warm pass.

    gr457326 Do-next 2b. The boot pass is one shot against whatever the
    embedder is doing at boot, and on the shared session server the
    checkout watchdog restarts the process every few minutes during a
    qland burst — so the pass can spend its whole budget in the worst
    window and then stay dead. Measured 2026-10-01T00:19Z: the pass gave
    up while the embedder was busy and `inflight` was 0 three minutes
    later, with nothing able to go back for it.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_ATTEMPTS", 1)
    monkeypatch.setattr(server, "_MD_WARMUP_REARM_COOLDOWN_S", 0.0)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    class _DownThenUp(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.down = True

        def embed(self, texts: list[str]) -> Any:
            if self.down:
                raise EmbedderUnavailable("at capacity", last_status=429)
            return super().embed(texts)

    embedder = _DownThenUp()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None and handler.vector_cache is not None

    server._warm_md_index_background(rt)
    _join_warmup_threads()
    assert len(handler.vector_cache) == 0
    assert "gaps" in (vectors_mod.warmup_state() or "")

    # The embedder recovers. A search is what notices.
    embedder.down = False
    handler.search(q="body")
    _join_warmup_threads()

    assert len(handler.vector_cache) > 0
    assert "warm" in (vectors_mod.warmup_state() or "")


def test_md_search_does_not_rearm_a_warm_cache(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fully-warm cache must not start a pass per search."""
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_REARM_COOLDOWN_S", 0.0)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=MockEmbedder(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None

    server._warm_md_index_background(rt)
    _join_warmup_threads()
    assert len(handler.vector_cache) > 0

    starts: list[int] = []
    assert handler.rearm_warmup is not None

    def _count() -> bool:
        starts.append(1)
        return True

    handler.rearm_warmup = _count
    handler.search(q="body")
    assert starts == []  # nothing cold, nothing nudged


def test_rearm_is_non_blocking_and_single_flight(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook declines while a pass runs, and never waits on one.

    A search thread that blocked on an embed would hand the request path
    exactly the stall the background pass exists to avoid.
    """
    import threading

    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_REARM_COOLDOWN_S", 0.0)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    release = threading.Event()

    class _Blocks(MockEmbedder):
        def embed(self, texts: list[str]) -> Any:
            release.wait(timeout=10)
            return super().embed(texts)

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=_Blocks(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None

    server._warm_md_index_background(rt)
    assert handler.rearm_warmup is not None

    # The boot pass is parked inside embed(); a second arm must decline
    # rather than queue behind it or spawn a duplicate.
    assert handler.rearm_warmup() is False
    release.set()
    _join_warmup_threads()
    assert len(handler.vector_cache) > 0


def test_rearm_cooldown_backs_off_while_the_embedder_stays_down(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consecutive failures double the cooldown; a success resets it.

    Found by dogfooding the re-arm on 2026-10-01: a pass against a down
    embedder costs ~2 min of retries, and on a flat 60s floor every
    searching session on the machine can start one a minute. The
    embedder it is hammering sheds rather than queues (gr458940), so a
    flat floor turns the warm pass into an amplifier of the 429 storm
    that is already starving it.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_ATTEMPTS", 1)
    monkeypatch.setattr(server, "_MD_WARMUP_REARM_COOLDOWN_S", 10.0)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    clock = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])

    class _Down(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.down = True

        def embed(self, texts: list[str]) -> Any:
            if self.down:
                raise EmbedderUnavailable("at capacity", last_status=429)
            return super().embed(texts)

    embedder = _Down()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None

    server._warm_md_index_background(rt)  # failure 1
    _join_warmup_threads()
    rearm = handler.rearm_warmup
    assert rearm is not None

    # One failure -> 20s. At +15s still cooling, at +25s allowed.
    clock[0] += 15
    assert rearm() is False
    clock[0] += 10
    assert rearm() is True  # failure 2
    _join_warmup_threads()

    # Two failures -> 40s. +25s is no longer enough.
    clock[0] += 25
    assert rearm() is False
    clock[0] += 20
    assert rearm() is True  # failure 3
    _join_warmup_threads()

    # A success resets the ladder back to the base cooldown. Three
    # failures would have put it at 80s, so a 15s gap being allowed is
    # the reset, and is what distinguishes it from a stuck ladder.
    embedder.down = False
    clock[0] += 100
    assert rearm() is True
    _join_warmup_threads()
    assert "warm" in (vectors_mod.warmup_state() or "")
    assert len(handler.vector_cache) > 0
    clock[0] += 5
    assert rearm() is False  # inside the 10s base
    clock[0] += 10
    assert rearm() is True  # past it — the ladder really did reset


def test_rearm_cooldown_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The doubling has a ceiling, so a long outage cannot park the
    re-arm past the point of usefulness."""
    assert server._MD_WARMUP_REARM_COOLDOWN_CAP_S >= (
        server._MD_WARMUP_REARM_COOLDOWN_S * 2
    )
    assert server._MD_WARMUP_REARM_COOLDOWN_CAP_S <= 3600.0


def test_one_unembeddable_batch_does_not_discard_the_rest(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch that cannot succeed costs one batch, not the whole pass.

    gr459088: batch 3 failed, burned its retries, and the pass aborted —
    discarding 1193 batches it had never attempted, so a pass netted 32
    vectors of 76k. At ~600 passes and a 900s cooldown ceiling that is
    days of wall time for work the embedder was perfectly able to do.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BACKOFF_S", 0.001)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_ATTEMPTS", 2)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_SIZE", 1)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_CHARS", None)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text(
        "# One\n\nAlpha.\n\n# Two\n\nBeta.\n\n# Three\n\nPOISON here.\n\n"
        "# Four\n\nDelta.\n\n# Five\n\nEpsilon.\n",
        encoding="utf-8",
    )

    class _OneBadBatch(MockEmbedder):
        def embed(self, texts: list[str]) -> Any:
            if any("POISON" in text for text in texts):
                raise EmbedderUnavailable("too big", last_status=429)
            return super().embed(texts)

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=_OneBadBatch(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None and handler.vector_cache is not None

    total_blocks = sum(
        len([b for _, b in handler.cache.get(r).all_blocks()])
        for r in handler.roots.values()
    )
    server._warm_md_index_background(rt)
    _join_warmup_threads()

    # Everything except the poisoned batch landed.
    assert len(handler.vector_cache) == total_blocks - 1
    state = vectors_mod.warmup_state() or ""
    assert "gaps" in state and "1 batch(es) skipped" in state


def test_batch_chars_caps_a_batch_by_length_not_count(tmp_path: Any) -> None:
    """Characters are the axis that predicts the deadline.

    Blocks in this repo run 3..22756 chars, so a count cap of 64 is
    anywhere between a trivial request and one that cannot finish in
    15s — which is why the count-capped first fix kept failing on
    whichever batch collected the long blocks.
    """
    from precis.md_index.vectors import _plan_batches

    class _B:
        def __init__(self, text: str) -> None:
            self.text = text

    by_sha = {
        "a": _B("x" * 100),
        "b": _B("x" * 100),
        "c": _B("x" * 900),
        "d": _B("x" * 10),
    }
    shas = ["a", "b", "c", "d"]

    # 250-char cap: a+b fit, c alone exceeds it, d opens a new batch.
    assert _plan_batches(shas, by_sha, batch_size=None, batch_chars=250) == [
        ["a", "b"],
        ["c"],
        ["d"],
    ]
    # A single oversized block still goes out alone rather than being
    # dropped here — skipping it is the caller's decision.
    assert _plan_batches(["c"], by_sha, batch_size=None, batch_chars=10) == [["c"]]
    # Count cap still works, and the two caps compose (whichever first).
    assert _plan_batches(shas, by_sha, batch_size=3, batch_chars=None) == [
        ["a", "b", "c"],
        ["d"],
    ]
    assert _plan_batches(shas, by_sha, batch_size=3, batch_chars=250) == [
        ["a", "b"],
        ["c"],
        ["d"],
    ]
    # No caps: one batch, the request path's behaviour.
    assert _plan_batches(shas, by_sha, batch_size=None, batch_chars=None) == [shas]
    assert _plan_batches([], by_sha, batch_size=None, batch_chars=None) == []


def test_warmup_state_is_visible_while_the_pass_is_still_running(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`md_vector_warmup` must exist during the pass, not only after it.

    gr459088 comment 7: `record_warmup_state` was only called on a batch
    error or at the terminal state, so a cleanly-warming process
    rendered no row at all — which is the one hour the field is for, and
    it made "warming normally" and "never started" look identical.
    Caught 63s into a healthy pass on ae7bdb6a.
    """
    import threading

    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.handlers import skill as skill_mod
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_SIZE", 1)
    monkeypatch.setattr(server, "_MD_WARMUP_BATCH_CHARS", None)
    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text(
        "# One\n\nAlpha.\n\n# Two\n\nBeta.\n\n# Three\n\nGamma.\n\n# Four\n\nDelta.\n",
        encoding="utf-8",
    )

    seen_mid_pass: list[str] = []
    gate = threading.Event()

    class _Watched(MockEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def embed(self, texts: list[str]) -> Any:
            self.calls += 1
            if self.calls == 3:
                # Two batches are cached by now; the row must already
                # say so rather than waiting for the pass to end.
                rows = dict(skill_mod._collect_runtime_info())
                seen_mid_pass.append(rows.get("md_vector_warmup", "<<missing>>"))
                gate.set()
            return super().embed(texts)

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=_Watched(), md_roots=f"r:{root}")
    )
    server._warm_md_index_background(rt)
    assert gate.wait(timeout=10), "pass never reached the third batch"
    _join_warmup_threads()

    assert seen_mid_pass, "no sample taken"
    state = seen_mid_pass[0]
    assert "warming" in state, state
    assert "batch 2/" in state, state  # two batches done when batch 3 began
    # And the terminal state still replaces it.
    assert "warm (" in (vectors_mod.warmup_state() or "")


def test_cold_md_warmup_is_visible_in_precis_status_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cold cache reaches the surface built to answer "why is search
    worse" — it used to exist only as a log line nobody reads."""
    from precis.handlers import skill as skill_mod
    from precis.md_index import vectors as vectors_mod

    monkeypatch.setattr(vectors_mod, "_WARMUP_STATE", None)
    assert "md_vector_warmup" not in dict(skill_mod._collect_runtime_info())

    monkeypatch.setattr(
        vectors_mod, "_WARMUP_STATE", "COLD after 4 attempt(s): TimeoutError"
    )
    rows = dict(skill_mod._collect_runtime_info())
    assert "COLD" in rows["md_vector_warmup"]


# ── md vector cache flush at shutdown ────────────────────────────────


def test_shutdown_runtime_flushes_md_vector_cache(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import MockEmbedder
    from precis.runtime import PrecisRuntime

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")

    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=MockEmbedder(), md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None and handler.vector_cache is not None
    blocks = [b for _, b in handler.cache.get(root.resolve()).all_blocks()]
    handler.vector_cache.embed_missing(blocks, handler.embedder)
    assert len(handler.vector_cache) > 0
    assert not handler.vector_cache.npz_path.is_file()

    monkeypatch.setattr(server, "_runtime", rt)
    server._shutdown_runtime()

    assert handler.vector_cache.npz_path.is_file()
    assert handler.vector_cache.manifest_path.is_file()
    assert server._runtime is None


def test_boot_survives_an_unreachable_embedder_and_warms_once_it_is_back(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr460206: a dead embedder at boot crash-looped the shared server.

    Resolving the md vector cache asks a remote embedder for its model, and
    its ``EmbedderUnavailable`` raised out of ``main`` on every generation.
    Boot must come up lexical-only, and a cold-cache search after the
    embedder returns must warm the cache.
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder
    from precis.handlers import md as md_mod
    from precis.md_index import vectors as vectors_mod
    from precis.runtime import PrecisRuntime

    class _FlakyEmbedder(MockEmbedder):
        down = True

        @property
        def model(self) -> str:
            if self.down:
                raise EmbedderUnavailable("embedder unreachable")
            return "mock"

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(md_mod, "_VECTOR_CACHE_PROBE_RETRY_S", 0.0)
    monkeypatch.setattr(server, "_MD_WARMUP_REARM_COOLDOWN_S", 0.0)
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("# Hello\n\nSome body text.\n", encoding="utf-8")
    embedder = _FlakyEmbedder()
    rt = PrecisRuntime(
        config=PrecisConfig(), hub=boot(embedder=embedder, md_roots=f"r:{root}")
    )
    handler = rt.hub.handler_for("md")
    assert handler is not None

    server._warm_md_index_background(rt)  # must not raise
    _join_warmup_threads()
    assert "COLD" in (vectors_mod.warmup_state() or "")
    assert handler.vector_cache is None

    embedder.down = False
    handler.search(q="hello")  # cold cache: the search re-arms the warm pass
    _join_warmup_threads()
    assert handler.vector_cache is not None
    assert len(handler.vector_cache) > 0


def test_md_vector_cache_probe_waits_before_retrying(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.dispatch import boot
    from precis.embedder import EmbedderUnavailable, MockEmbedder

    calls = [0]

    class _DeadEmbedder(MockEmbedder):
        @property
        def model(self) -> str:
            calls[0] += 1
            raise EmbedderUnavailable("embedder unreachable")

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    handler = boot(embedder=_DeadEmbedder(), md_roots=f"r:{tmp_path}").handler_for("md")
    assert handler is not None
    assert handler.vector_cache is None
    assert handler.vector_cache is None
    assert calls[0] == 1  # the second read is inside the pause


# ── scoped slice grants at the request boundary (gr574082, td574161) ──
#
# The recipe mirrors tests/test_mcp_identity.py: a real FastMCP app with
# the production tool surface and token auth, dispatch mocked out.


def _scope_mcp_app(
    store: Any, runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any]:
    from unittest.mock import Mock

    from mcp.server.fastmcp import FastMCP

    from precis.tools import core

    dispatched = Mock(return_value=("handler reached", False))
    monkeypatch.setattr(runtime_with_store, "dispatch_with_status", dispatched)
    monkeypatch.setattr(core, "_get_runtime", lambda: runtime_with_store)
    mcp = FastMCP("slice-scope-test", json_response=True)
    monkeypatch.setattr(server, "mcp", mcp)
    server._register_tools_from_registry()
    return mcp.streamable_http_app(), dispatched


def _scope_headers(raw: str, session: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {raw}",
    }
    if session is not None:
        headers["Mcp-Session-Id"] = session
    return headers


async def _scope_initialize(client: Any, raw: str) -> str:
    response = await client.post(
        "/mcp",
        headers=_scope_headers(raw),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "scope-test", "version": "1"},
            },
        },
    )
    assert response.status_code == 200, response.text
    session = response.headers["mcp-session-id"]
    ready = await client.post(
        "/mcp",
        headers=_scope_headers(raw, session),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert ready.status_code == 202, ready.text
    return session


async def _scope_call(
    client: Any, session: str, raw: str, call_id: int, **params: Any
) -> Any:
    return await client.post(
        "/mcp",
        headers=_scope_headers(raw, session),
        json={
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": params,
        },
    )


def _result_text(resp: Any) -> str:
    return str(resp.json()["result"]["content"][0]["text"])


@pytest.mark.parametrize("profile", ["typed", "dispatch"])
def test_scoped_slice_grants_gate_at_the_request_boundary(
    profile: str,
    store: Any,
    runtime_with_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """A scoped grant's ``scope=``/``refs=`` fields ride the minted file
    into the ASGI scope; the boundary enforces them before dispatch — a
    reader's put never reaches the handler, a triage's own-todo comment
    does, and a non-tool request under a scoped grant refuses outright."""
    import asyncio

    import httpx

    from precis import slice_tokens

    # _scope_mcp_app registers a fresh FastMCP instance under this profile.
    monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)

    def wire(verb: str, kind: str, **arguments: str) -> dict[str, Any]:
        if profile == "dispatch":
            name = "create" if verb == "put" else verb
            return {"name": name, "arguments": {"path": f"{kind}/{verb}", **arguments}}
        return {"name": verb, "arguments": {"kind": kind, **arguments}}

    reader = slice_tokens.mint(
        tmp_path, "td42", scope="reader", refs=("td900", "gr800")
    )
    triage = slice_tokens.mint(tmp_path, "td7", scope="triage", refs=("td7",))
    plain = slice_tokens.mint(tmp_path, "td9")
    app, dispatched = _scope_mcp_app(store, runtime_with_store, monkeypatch)
    server._install_token_auth(app, token="install", store=store, slice_dir=tmp_path)

    async def exercise() -> None:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8000",
            ) as client,
        ):
            session = await _scope_initialize(client, reader)
            ok = await _scope_call(
                client,
                session,
                reader,
                2,
                **wire("get", "skill", id="precis-overview"),
            )
            assert _result_text(ok) == "handler reached"
            refused = await _scope_call(
                client,
                session,
                reader,
                3,
                **wire("put", "todo", id="td900", text="x"),
            )
            assert "[error:Denied]" in _result_text(refused)
            # a non-tool request refuses at the boundary too
            resp = await client.post(
                "/mcp",
                headers=_scope_headers(reader, session),
                json={"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            )
            assert "error" in resp.json()
            dispatched.assert_called_once()  # only the get reached dispatch

            triage_session = await _scope_initialize(client, triage)
            ok = await _scope_call(
                client,
                triage_session,
                triage,
                5,
                **wire("put", "todo", id="td7", text="claiming"),
            )
            assert _result_text(ok) == "handler reached"
            refused = await _scope_call(
                client,
                triage_session,
                triage,
                6,
                **wire("put", "todo", id="td900", text="foreign"),
            )
            assert "[error:Denied]" in _result_text(refused)
            refused = await _scope_call(
                client,
                triage_session,
                triage,
                7,
                **wire("get", "memory", id="me1"),
            )
            assert "[error:Denied]" in _result_text(refused)

            # An unscoped grant and the install bearer behave as before.
            for raw in (plain, "install"):
                session = await _scope_initialize(client, raw)
                ok = await _scope_call(
                    client,
                    session,
                    raw,
                    8,
                    **wire("put", "memory", text="x"),
                )
                assert _result_text(ok) == "handler reached"

    asyncio.run(exercise())
