"""Tests for the authenticated ``precis.load.web`` WebService and /mcp parity."""

from __future__ import annotations

import ast
import html
import json
import re
import sys
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

pytest.importorskip("mcp_dispatch_web")

from mcp_dispatch import Dispatch
from mcp_dispatch_web import (
    SESSION_COOKIE,
    AppConfig,
    PasswordAuth,
    PasswordUser,
    Principal,
    StaticBearerAuth,
    WebApp,
    hash_password,
    render_page,
)
from precis_load import web as pure_web
from starlette.testclient import TestClient

from precis.load import hosts as load_hosts
from precis.load import serving as load_serving
from precis.load import view as load_view
from precis.load.overlay import (
    BenchmarkScore,
    DisplayOverlay,
    OfferingOverlay,
)
from precis.utils.llm.accounts import Pool
from precis.web import common as web_common
from precis.web import load as web_load
from precis.web.load import (
    LOAD_SCOPE,
    build_prod_web_app,
    build_web_app,
    create_prod_app,
    default_scope_policy,
    make_service,
)
from precis.web.load import (
    main as load_web_main,
)

_ORIGIN = "http://127.0.0.1:8000"
_HTTPS_ORIGIN = "https://precis.example.ts.net"
_SECRET = b"0123456789abcdef0123456789abcdef"


def _sample_overlay() -> DisplayOverlay:
    return DisplayOverlay(
        version=1,
        source="config:model-availability",
        offerings=(
            OfferingOverlay(
                key="gpt-6-3-astra@codex/codex",
                label="GPT-6.3 Astra",
                provider="codex",
                model="gpt-6.3-astra",
                effort="xhigh",
                cleverness_rank=1,
                billing="subscription",
                pools=("llm:codex:weekly",),
                group="plan",
                vendor_class="openai",
                context_window=400_000,
                coding=BenchmarkScore(68.2, "terminal-bench"),
                reasoning=BenchmarkScore(66.9, "hle-diamond"),
                run="codex exec -m gpt-6.3-astra",
            ),
            OfferingOverlay(
                key="kimi-k3-1-pro@kimi/kimi",
                label="Kimi K3.1 Pro",
                provider="kimi",
                model="kimi-k3.1-pro",
                effort=None,
                cleverness_rank=2,
                billing="subscription",
                pools=("llm:kimi:5h", "llm:kimi:monthly"),
                group="code",
                vendor_class="moonshot",
                context_window=1_000_000,
                coding=BenchmarkScore(60.1, "terminal-bench"),
                reasoning=BenchmarkScore(52.4, "hle-diamond"),
                run="kimi -p",
            ),
            OfferingOverlay(
                key="qwen3.5-122b-a10b@local/local",
                label="Qwen3.5 122B-A10B",
                provider="local",
                model="qwen3.5-122b-a10b",
                effort=None,
                cleverness_rank=3,
                billing="local",
                pools=(),
                group="code",
                vendor_class="local",
                host="host-a",
                run="sglang-ask --model qwen3.5-122b-a10b",
            ),
            OfferingOverlay(
                key="claude-opus@api/metered",
                label="Claude Opus Metered",
                provider="anthropic",
                model="claude-opus",
                effort=None,
                cleverness_rank=4,
                billing="metered",
                pools=(),
                group="plan",
                vendor_class="claude",
                run=None,
            ),
        ),
    )


def _pool(
    now: datetime, key: str, left: float, window_left: float, seconds: int = 604_800
) -> Pool:
    return Pool(
        provider=key,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=100.0,
        used_reported=100.0 - left,
        remaining_reported=left,
        reported_at=now - timedelta(seconds=10),
        source="provider",
        confidence=None,
        reset_rule=f"rolling:{seconds}",
        resets_at=now + timedelta(seconds=seconds * window_left / 100),
        expires_at=None,
        parked_until=None,
        stale=False,
    )


def _sample_pools(now: datetime) -> dict[str, Pool]:
    return {
        "llm:codex:weekly": _pool(now, "llm:codex:weekly", left=90.0, window_left=72.0),
        "llm:kimi:5h": _pool(
            now, "llm:kimi:5h", left=98.0, window_left=40.0, seconds=18_000
        ),
        "llm:kimi:monthly": _pool(
            now, "llm:kimi:monthly", left=68.0, window_left=23.0, seconds=2_592_000
        ),
    }


class _ReadOnlyStore:
    """Stub store that asserts zero writes are ever attempted."""

    def __init__(self) -> None:
        self.writes = 0

    def __getattr__(self, name: str) -> Any:
        if any(tok in name for tok in ("write", "insert", "update", "delete", "put")):
            self.writes += 1
            raise AssertionError(f"Unexpected write method {name!r} on read-only view")
        raise AttributeError(name)


def _patch_load_sources(
    monkeypatch: pytest.MonkeyPatch,
    *,
    overlay: DisplayOverlay | None = None,
) -> _ReadOnlyStore:
    now = datetime.now(UTC)
    store = _ReadOnlyStore()
    ov = overlay if overlay is not None else _sample_overlay()
    pools = _sample_pools(now)
    serving_block = load_serving.ServingBlock(
        rows=(
            load_serving.ServingRow(
                host="host-a",
                running=0.0,
                queued=0.0,
                kv_usage=0.12,
                age_s=15.0,
                stale=False,
            ),
        )
    )
    hosts_block = load_hosts.HostsBlock(
        rows=(
            load_hosts.HostRow(
                host="host-b",
                load1=1.25,
                load5=1.10,
                mem_used_pct=12.0,
                slices_running=None,
                age_s=5.0,
                stale=False,
            ),
            load_hosts.HostRow(
                host="old-box",
                load1=0.10,
                load5=0.15,
                mem_used_pct=5.0,
                slices_running=0.0,
                age_s=86_400.0 * 3,
                stale=True,
            ),
        )
    )
    monkeypatch.setattr(load_view, "_overlay", lambda _s: ov)
    monkeypatch.setattr(load_view, "_pools", lambda _s: load_view.PoolBook(pools))
    monkeypatch.setattr(load_view.serving, "read", lambda _s, _n: serving_block)
    monkeypatch.setattr(load_view.hosts, "read", lambda _s, _n: hosts_block)
    return store


def _sign_in(client: TestClient, username: str, password: str, origin: str) -> None:
    r_login = client.get("/login")
    assert r_login.status_code == 200
    m = re.search(r"name='csrf_token' value='([^']+)'", r_login.text)
    assert m is not None
    r_post = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": m.group(1)},
        headers={"Origin": origin},
        follow_redirects=False,
    )
    assert r_post.status_code == 303
    assert SESSION_COOKIE in client.cookies


def _bearer_hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mcp_call(
    client: TestClient,
    tool: str,
    arguments: dict[str, Any],
    *,
    headers: dict[str, str],
) -> dict[str, Any]:
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **headers,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_authenticated_load_page_filters_formats_and_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Browser login serves /load HTML bullet bars, filters, TOON, JSON with zero DB writes."""
    store = _patch_load_sources(monkeypatch)
    # Compare independently requested representations at the same instant.
    monkeypatch.setattr(
        load_view,
        "PgLoadSource",
        partial(load_view.PgLoadSource, now=datetime.now(UTC)),
    )
    pw_auth = PasswordAuth(
        {"reto": PasswordUser(hash_password("pw123"), frozenset({LOAD_SCOPE}))},
        _SECRET,
        public_origin=_ORIGIN,
    )
    app = build_web_app(store=store, auth=pw_auth, public_origin=_ORIGIN)
    assert app.public_routes() == [("/login", ("GET", "HEAD", "POST"))]

    with TestClient(app.asgi, base_url=_ORIGIN, client=("127.0.0.1", 50000)) as client:
        # Unauthenticated requests are denied (redirect for HTML, 401 for API/formats)
        r_redir = client.get(
            "/load", headers={"Accept": "text/html"}, follow_redirects=False
        )
        assert r_redir.status_code == 302
        assert r_redir.headers["location"] == "/login?next=/load"
        assert client.get("/load/toon").status_code == 401
        assert client.get("/load/json").status_code == 401

        _sign_in(client, "reto", "pw123", _ORIGIN)

        # Authenticated HTML renders unified headroom bullet bar on every row and
        # uses compact status badges instead of verbose "open, use quickly" text
        r_html = client.get("/load")
        assert r_html.status_code == 200
        assert r_html.headers.get("cache-control") == "no-store"
        assert "<h1>LLMs</h1>" in r_html.text
        assert r_html.text.count('class="hr-bar') == 3
        assert "ld-badge ld-b-quick" in r_html.text
        assert ">use more<" in r_html.text
        assert "<strong>open, use quickly</strong>" not in r_html.text
        assert "class='ld-local'" in r_html.text
        assert "hr-unlimited" in r_html.text
        assert "GPT-6.3 Astra" in r_html.text
        assert "Kimi K3.1 Pro" in r_html.text
        assert "Qwen3.5 122B-A10B" in r_html.text
        assert "llm:kimi:5h" in r_html.text and "llm:kimi:monthly" in r_html.text
        assert "Claude Opus Metered" not in r_html.text  # owned billing default
        assert "host-a" in r_html.text and "host-b" in r_html.text
        assert "1 stale host(s)" in r_html.text
        assert "<script" not in r_html.text and "onclick=" not in r_html.text

        # Unprobed / free / metered rows also render aligned bars when billing=all
        r_all_bars = client.get("/load?billing=all")
        assert r_all_bars.text.count('class="hr-bar') == 4
        assert "hr-empty" in r_all_bars.text

        # Natural-language q, group, exclude_vendor, and billing filters
        r_coder = client.get("/load?q=need+coder")
        assert "Kimi K3.1 Pro" in r_coder.text
        assert "GPT-6.3 Astra" not in r_coder.text

        r_excl = client.get("/load?exclude_vendor=openai")
        assert "GPT-6.3 Astra" not in r_excl.text
        assert "Kimi K3.1 Pro" in r_excl.text

        r_all = client.get("/load?billing=all")
        assert "Claude Opus Metered" in r_all.text

        # The HTML switcher keeps the filters and gives both formats a way back.
        for mode in ("toon", "json"):
            link = re.search(rf"data-view='{mode}' href='([^']+)'", r_coder.text)
            assert link
            page = client.get(html.unescape(link[1]))
            assert page.status_code == 200 and "<pre " in page.text
            assert "Kimi K3.1 Pro" in page.text and "GPT-6.3 Astra" not in page.text
            assert f"format={mode}' aria-current='page'" in page.text
            back = re.search(r"data-view='table' href='([^']+)'", page.text)
            assert back and "q=need+coder" in back[1]
            assert "data-offering=" in client.get(html.unescape(back[1])).text
            raw = re.search(rf"href='(/load/{mode}[^']*)'", page.text)
            assert raw and "q=need+coder" in raw[1]
            assert html.escape(client.get(html.unescape(raw[1])).text) in page.text

        # TOON and JSON endpoints match filtered data
        r_toon = client.get("/load/toon?group=code")
        assert r_toon.status_code == 200
        assert "Kimi K3.1 Pro" in r_toon.text
        assert "GPT-6.3 Astra" not in r_toon.text

        r_json = client.get("/load/json?group=plan")
        assert r_json.status_code == 200
        parsed = json.loads(r_json.text)
        labels = [row["label"] for row in parsed["availability"]["rows"]]
        assert labels == ["GPT-6.3 Astra"]

        # Valid browser session cookie MUST still be rejected on /mcp
        r_mcp_cookie = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert r_mcp_cookie.status_code == 401

    assert store.writes == 0


def _link(page: str, label: str) -> str:
    match = re.search(rf"<a [^>]*href='([^']+)'[^>]*>{re.escape(label)}</a>", page)
    assert match, label
    return html.unescape(match[1])


def _search_fields(page: str) -> dict[str, str]:
    form = re.search(
        r"<form method='get' action='/load' class='ld-search'>(.*?)</form>", page
    )
    assert form and "aria-label='Search models'" in form[1]
    return {
        key: html.unescape(value)
        for key, value in re.findall(
            r"<input type='hidden' name='([^']+)' value='([^']*)'", form[1]
        )
    }


@pytest.mark.parametrize("mode", ["table", "toon", "json"])
def test_load_links_and_search_preserve_explicit_choices(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    store = _patch_load_sources(monkeypatch)
    auth = StaticBearerAuth({"token": Principal("reader", frozenset({LOAD_SCOPE}))})
    app = build_web_app(store=store, auth=auth, public_origin=_ORIGIN)
    display = {} if mode == "table" else {"format": mode}
    filters = {
        "billing": "all",
        "sort": "coding",
        "group": "plan,code",
        "exclude_vendor": "openai",
    }
    q = "Kimi + 50% & 'a' <b> / λ"
    with TestClient(app.asgi, base_url=_ORIGIN, headers=_bearer_hdr("token")) as client:
        page = client.get("/load", params=filters | {"q": q} | display).text
        assert html.escape(q) in page and q not in page
        assert "&amp;" in page and "<script" not in page
        assert (
            "aria-label='Include OpenAI'" in page
            and "aria-label='Exclude Google'" in page
        )
        for label, key, value in (
            ("Plan", "group", "plan"),
            ("Reasoning", "sort", "reasoning"),
            ("Metered", "billing", "metered"),
            ("Owned", "billing", ""),
            ("Google", "exclude_vendor", "openai,google"),
            ("OpenAI", "exclude_vendor", ""),
        ):
            target = urlsplit(_link(page, label))
            expected = filters | {"q": q, key: value} | display
            if not value:
                del expected[key]
            assert target.path == "/load"
            assert sorted(parse_qsl(target.query, keep_blank_values=True)) == sorted(
                expected.items()
            )
            changed = client.get(target.geturl()).text
            assert f"data-view='{mode}'" in changed
            assert ("<pre " in changed) == (mode != "table")
        assert _search_fields(page) == filters | display
        submitted = client.get(
            "/load", params=_search_fields(page) | {"q": "need executor"}
        )
        assert _search_fields(submitted.text) == filters | display
        reset = _link(page, "Reset")
        assert reset == (f"/load?format={mode}" if display else "/load")
        assert _search_fields(client.get(reset).text) == display
        if display:
            assert _link(page, f"Raw {mode.upper()}") == f"/load/{mode}?" + urlencode(
                filters | {"q": q}
            )
    assert store.writes == 0


def test_query_hints_stay_automatic_across_links_and_subsequent_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _patch_load_sources(monkeypatch)
    auth = StaticBearerAuth({"token": Principal("reader", frozenset({LOAD_SCOPE}))})
    app = build_web_app(store=store, auth=auth, public_origin=_ORIGIN)
    with TestClient(app.asgi, base_url=_ORIGIN, headers=_bearer_hdr("token")) as client:
        page = client.get(
            "/load?q=need+coder+reasoning&format=json&group=bad&sort=bad"
        ).text
        assert "<strong>Code</strong>" in page and "<strong>Reasoning</strong>" in page
        assert _search_fields(page) == {"format": "json"}
        assert _link(page, "Raw JSON") == "/load/json?q=need+coder+reasoning"
        assert _link(page, "Table") == "/load?q=need+coder+reasoning"
        assert _link(page, "TOON") == "/load?q=need+coder+reasoning&format=toon"
        billed = client.get(_link(page, "Metered")).text
        assert _search_fields(billed) == {"billing": "metered", "format": "json"}
        next_page = client.get(
            "/load", params=_search_fields(billed) | {"q": "need planner coding"}
        ).text
        assert (
            "<strong>Plan</strong>" in next_page
            and "<strong>Coding</strong>" in next_page
        )
        # Explicit defaults override the current query hints until reset.
        picked = client.get(_link(page, "Pick")).text
        assert _search_fields(picked) == {"sort": "pick", "format": "json"}
        all_groups = client.get(_link(picked, "All")).text
        assert _search_fields(all_groups) == {
            "group": "all",
            "sort": "pick",
            "format": "json",
        }
        assert "GPT-6.3 Astra" in all_groups and "Kimi K3.1 Pro" in all_groups

        literal = client.get("/load?q=Kimi&sort=coding&format=json").text
        assert "Kimi K3.1 Pro" in literal and "GPT-6.3 Astra" not in literal
        other = client.get(_link(literal, "Plan")).text
        assert "GPT-6.3 Astra" not in other and "Kimi K3.1 Pro" not in other
        assert "Raw JSON" in other


def test_scope_policy_enforces_http_and_mcp_parity_and_fail_closed_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP /load and /mcp enforce identical load:read scope and fail closed on other kinds."""
    store = _patch_load_sources(monkeypatch)
    bearer = StaticBearerAuth(
        {
            "load-tok": Principal("reader", frozenset({LOAD_SCOPE})),
            "other-tok": Principal("guest", frozenset({"other:read"})),
            "zero-tok": Principal("nobody", frozenset()),
        }
    )
    app = build_web_app(
        store=store,
        auth=bearer,
        policy=default_scope_policy(),
        public_origin=_ORIGIN,
    )
    load_hdr = {"Authorization": "Bearer load-tok"}
    other_hdr = {"Authorization": "Bearer other-tok"}
    zero_hdr = {"Authorization": "Bearer zero-tok"}

    with TestClient(app.asgi, base_url=_ORIGIN, client=("127.0.0.1", 50000)) as client:
        # Denied principals get 403 on all /load routes and cannot see Load on /
        for hdr in (other_hdr, zero_hdr):
            assert client.get("/load", headers=hdr).status_code == 403
            assert client.get("/load/toon", headers=hdr).status_code == 403
            assert client.get("/load/json", headers=hdr).status_code == 403
            assert "/load" not in client.get("/", headers=hdr).text
            res_no = _mcp_call(client, "get", {"path": "load/get"}, headers=hdr)
            assert "Kimi K3.1 Pro" not in str(res_no["result"])

        # Authorized load:read principal works identically on HTTP and /mcp
        assert client.get("/load", headers=load_hdr).status_code == 200
        assert "/load" in client.get("/", headers=load_hdr).text
        res_get = _mcp_call(client, "get", {"path": "load/get"}, headers=load_hdr)
        assert not res_get["result"].get("isError", False)
        assert "Kimi K3.1 Pro" in str(res_get["result"])
        res_search = _mcp_call(
            client, "search", {"t": "load", "q": "need coder"}, headers=load_hdr
        )
        assert "Kimi K3.1 Pro" in str(res_search["result"])
        assert "GPT-6.3 Astra" not in str(res_search["result"])

        # Fail-closed default_scopes rejects unmapped kinds for non-admin principals
        policy = default_scope_policy()
        assert not policy.allowed(Principal("nobody", frozenset()), "unmapped")
        assert not policy.allowed(Principal("reader", frozenset({LOAD_SCOPE})), None)
        assert policy.allowed(Principal("ops", frozenset({"admin"})), "unmapped")


def test_missing_overlay_falls_back_to_raw_pools_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing overlay renders an alert banner plus raw pool rows cleanly."""
    empty_ov = DisplayOverlay(
        version=1,
        source="config:model-availability",
        offerings=(),
        error="overlay missing (config:model-availability)",
    )
    store = _patch_load_sources(monkeypatch, overlay=empty_ov)
    auth = StaticBearerAuth({"tok": Principal("ops", frozenset({LOAD_SCOPE}))})
    app = build_web_app(store=store, auth=auth, public_origin=_ORIGIN, mount_mcp=False)
    with TestClient(app.asgi, base_url=_ORIGIN, client=("127.0.0.1", 50000)) as client:
        r = client.get("/load", headers={"Authorization": "Bearer tok"})
        assert r.status_code == 200
        assert "overlay missing" in r.text
        assert "llm:kimi:5h" in r.text
        assert "llm:codex:weekly" in r.text


def test_default_store_and_source_are_resolved_on_the_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without get_store the service opens the default store off the event loop."""
    store = _patch_load_sources(monkeypatch)
    opened: list[int] = []
    rendered: list[int] = []

    def _open(_dsn: str | None = None) -> _ReadOnlyStore:
        opened.append(threading.get_ident())
        return store

    def _render(request: Any, title: str, body: str) -> Any:
        rendered.append(threading.get_ident())
        return render_page(request, title, body)

    monkeypatch.setattr("precis.web.load._open_default_store", _open)
    app = WebApp(
        Dispatch(builtin_skills=False),
        (make_service(renderer=_render),),
        auth=StaticBearerAuth({"token": Principal("reader", frozenset({LOAD_SCOPE}))}),
        policy=default_scope_policy(),
        config=AppConfig(
            site_title="Load",
            public_origin=_ORIGIN,
            trusted_proxies=frozenset(),
            make_call=lambda _principal: nullcontext(SimpleNamespace(store=None)),
            mount_mcp=False,
        ),
    )
    with TestClient(app.asgi, base_url=_ORIGIN, headers=_bearer_hdr("token")) as client:
        page = client.get("/load")
        assert page.status_code == 200 and "GPT-6.3 Astra" in page.text
        assert "Kimi K3.1 Pro" in client.get("/load/json").text
    assert len(opened) == 2 and len(rendered) == 1
    assert rendered[0] not in opened
    assert store.writes == 0


def test_public_common_helpers_back_the_old_private_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """precis.web.common is the public home; precis.web.load keeps the old names."""
    assert web_common.LOAD_SCOPE == pure_web.LOAD_SCOPE == LOAD_SCOPE == "load:read"
    assert web_common.MIN_SECRET_BYTES == web_load.MIN_SECRET_BYTES == 32
    assert web_load.default_scope_policy is web_common.default_scope_policy
    assert web_load.render_load_html is pure_web.render_load_html
    assert web_load._read_secret is web_common.read_secret
    assert web_common.read_secret({"K": " v "}, "K", "K_FILE", required=True) == "v"
    assert web_common.read_secret({}, "K", "K_FILE", required=False) is None
    monkeypatch.setattr(
        web_common, "open_default_store", lambda dsn=None: ("store", dsn)
    )
    assert web_load._open_default_store("dsn") == ("store", "dsn")


_PURE_WEB_IMPORTS = (
    "precis_load.actions",
    "precis_load.availability",
    "precis_load.overlay",
    "precis_load.view",
    "precis_load.source",
    "precis_load.web",
)


def test_pure_web_package_imports_only_the_store_free_contract() -> None:
    """Only the optional local entry point may construct a standalone server."""
    files = sorted(Path(pure_web.__file__).parent.glob("*.py"))
    assert {"__init__.py", "render.py", "service.py"} <= {p.name for p in files}
    for path in files:
        third_party = {"anyio", "mcp_dispatch_web", "starlette"}
        permitted: tuple[str, ...] = _PURE_WEB_IMPORTS
        if path.name == "local.py":
            third_party.update({"mcp_dispatch", "uvicorn"})
            permitted = (*permitted, "precis_load.local")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module, path.name
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top == "precis_load":
                    ok = any(
                        name == allowed or name.startswith(f"{allowed}.")
                        for allowed in permitted
                    )
                else:
                    ok = top in third_party or top in sys.stdlib_module_names
                assert ok, f"{path.name} imports {name}"


def test_create_prod_app_fails_loud_and_serves_https_dual_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_prod_app refuses missing auth config and serves HTTPS PasswordAuth + Bearer /mcp."""
    with pytest.raises(ValueError, match="PRECIS_WEB_PUBLIC_ORIGIN"):
        create_prod_app({})

    _patch_load_sources(monkeypatch)
    monkeypatch.setattr(
        "precis.web.load._open_default_store", lambda _dsn=None: _ReadOnlyStore()
    )

    fake_pw = "-".join(("demo", "login", "val"))
    fake_secret = "s" * 36
    fake_tok = "-".join(("demo", "mcp", "tok"))
    env = {
        "PRECIS_WEB_PUBLIC_ORIGIN": _HTTPS_ORIGIN,
        "PRECIS_WEB_USER": "reto",
        "PRECIS_WEB_PASSWORD_HASH": hash_password(fake_pw),
        "PRECIS_WEB_SECRET": fake_secret,
        "PRECIS_WEB_BEARER_TOKEN": fake_tok,
        "PRECIS_WEB_TRUSTED_PROXIES": "127.0.0.1",
    }
    asgi = create_prod_app(env)
    with TestClient(
        asgi, base_url=_HTTPS_ORIGIN, client=("127.0.0.1", 50000)
    ) as client:
        r_login = client.get("/login")
        assert r_login.status_code == 200
        assert "max-age=" in r_login.headers.get("strict-transport-security", "")
        assert "secure" in r_login.headers.get("set-cookie", "").lower()

        _sign_in(client, "reto", fake_pw, _HTTPS_ORIGIN)
        assert "GPT-6.3 Astra" in client.get("/load").text

        # Browser cookie still rejected on /mcp; Bearer token works
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Accept": "application/json, text/event-stream"},
            ).status_code
            == 401
        )
        res = _mcp_call(
            client,
            "get",
            {"path": "load/get"},
            headers=_bearer_hdr(fake_tok),
        )
        assert "GPT-6.3 Astra" in str(res["result"])


def test_prod_origin_with_port_secret_files_min_length_and_cli_no_proxy_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port-bearing HTTPS origin, mode-600 *_FILE secrets, 32-byte floor, and proxy_headers=False."""
    _patch_load_sources(monkeypatch)
    monkeypatch.setattr(
        "precis.web.load._open_default_store", lambda _dsn=None: _ReadOnlyStore()
    )

    origin_8443 = "https://precis.example.ts.net:8443"
    file_pw = "-".join(("demo", "port", "val"))
    file_tok = "-".join(("demo", "file", "tok"))
    pw_file = tmp_path / "pw_hash"
    sec_file = tmp_path / "signing_secret"
    tok_file = tmp_path / "bearer_token"
    pw_file.write_text(hash_password(file_pw) + "\n", encoding="utf-8")
    sec_file.write_text("x" * 32 + "\n", encoding="utf-8")
    tok_file.write_text(f"{file_tok}\n", encoding="utf-8")
    for p in (pw_file, sec_file, tok_file):
        p.chmod(0o600)

    # Secret shorter than 32 bytes fails loud
    short_env = {
        "PRECIS_WEB_PUBLIC_ORIGIN": origin_8443,
        "PRECIS_WEB_USER": "reto",
        "PRECIS_WEB_PASSWORD_HASH_FILE": str(pw_file),
        "PRECIS_WEB_SECRET": "x" * 16,
    }
    with pytest.raises(ValueError, match="at least 32 bytes"):
        build_prod_web_app(short_env)

    # Setting both direct env and *_FILE fails loud (no silent ambiguity)
    both_env = {
        "PRECIS_WEB_PUBLIC_ORIGIN": origin_8443,
        "PRECIS_WEB_USER": "reto",
        "PRECIS_WEB_PASSWORD_HASH": "abc",
        "PRECIS_WEB_PASSWORD_HASH_FILE": str(pw_file),
        "PRECIS_WEB_SECRET_FILE": str(sec_file),
    }
    with pytest.raises(ValueError, match="not both"):
        build_prod_web_app(both_env)

    # Missing secret file fails loud
    missing_env = {
        "PRECIS_WEB_PUBLIC_ORIGIN": origin_8443,
        "PRECIS_WEB_USER": "reto",
        "PRECIS_WEB_PASSWORD_HASH_FILE": str(tmp_path / "missing"),
        "PRECIS_WEB_SECRET_FILE": str(sec_file),
    }
    with pytest.raises(ValueError, match="Cannot read"):
        build_prod_web_app(missing_env)

    # Valid *_FILE config with explicit :8443 port and Tailscale serve loopback trusted proxies
    file_env = {
        "PRECIS_WEB_PUBLIC_ORIGIN": origin_8443,
        "PRECIS_WEB_USER": "reto",
        "PRECIS_WEB_PASSWORD_HASH_FILE": str(pw_file),
        "PRECIS_WEB_SECRET_FILE": str(sec_file),
        "PRECIS_WEB_BEARER_TOKEN_FILE": str(tok_file),
        "PRECIS_WEB_TRUSTED_PROXIES": "127.0.0.1,::1",
    }
    asgi = create_prod_app(file_env)
    with TestClient(asgi, base_url=origin_8443, client=("127.0.0.1", 50000)) as client:
        # Host header without :8443 or wrong port is rejected with 400
        assert (
            client.get("/login", headers={"Host": "precis.example.ts.net"}).status_code
            == 400
        )
        assert (
            client.get(
                "/login", headers={"Host": "precis.example.ts.net:443"}
            ).status_code
            == 400
        )

        # Origin without :8443 is rejected on POST /login (403)
        r_login = client.get("/login", headers={"X-Forwarded-For": "203.0.113.10"})
        assert r_login.status_code == 200
        m = re.search(r"name='csrf_token' value='([^']+)'", r_login.text)
        assert m is not None
        assert (
            client.post(
                "/login",
                data={
                    "username": "reto",
                    "password": file_pw,
                    "csrf_token": m.group(1),
                },
                headers={"Origin": "https://precis.example.ts.net"},
                follow_redirects=False,
            ).status_code
            == 403
        )

        # Exact origin with :8443 succeeds for login and /load
        _sign_in(client, "reto", file_pw, origin_8443)
        assert "GPT-6.3 Astra" in client.get("/load").text

        # File-sourced Bearer token works on /mcp
        res = _mcp_call(
            client,
            "get",
            {"path": "load/get"},
            headers=_bearer_hdr(file_tok),
        )
        assert "GPT-6.3 Astra" in str(res["result"])

    # CLI entry point unconditionally runs uvicorn with proxy_headers=False
    captured: dict[str, Any] = {}

    def _fake_uvicorn_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured.update(kwargs)

    for k, v in file_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("uvicorn.run", _fake_uvicorn_run)
    assert load_web_main(["--host", "127.0.0.1", "--port", "8443"]) == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8443
    assert captured["proxy_headers"] is False
