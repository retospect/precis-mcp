"""SkillHandler state — client-held rev freshness, status surface, breadcrumbs and fleet utilisation (split out of test_skill.py, gr515135)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.skill import SkillHandler
from precis.runtime import PrecisRuntime
from tests._skill_corpus import _install_corpus, _md


@pytest.fixture
def skill() -> SkillHandler:
    """SkillHandler doesn't need a store; an empty hub is enough."""
    return SkillHandler(hub=Hub())


_NEEDS_SIGHUP = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: precis.install_watchdog reads signal.SIGHUP at import",
)


# ── client-held rev tag (gr477798) ──────────────────────────────────────


def _rev_of(body: str) -> str:
    last = body.rstrip().splitlines()[-1]
    assert last.startswith("skill rev "), last
    return last.removeprefix("skill rev ")


def test_first_read_is_full_with_trailing_rev(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="body")})
    first = skill.get(id="a")
    assert "body" in first.body
    rev = _rev_of(first.body)
    assert len(rev) == 8 and int(rev, 16) >= 0


def test_repeat_read_without_have_is_full(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr477798 regression: shared session, repeat read -> still full."""
    from precis import serve_ledger

    _install_corpus(monkeypatch, {"a": _md(body="body")})
    with serve_ledger.session_scope(object.__new__(type("S", (), {}))):
        skill.get(id="a")
        second = skill.get(id="a")
    assert "unchanged" not in second.body
    assert "body" in second.body
    assert second.body.rstrip().splitlines()[-1].startswith("skill rev ")


def test_have_current_rev_returns_stub(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="body")})
    rev = _rev_of(skill.get(id="a").body)
    out = skill.get(id="a", have=rev)
    assert f"you passed have={rev}: unchanged since you read it" in out.body
    assert 'get {"path": "skill/get", "id": "a", "extent": "verbatim"}' in out.body
    assert "Subagents share" not in out.body
    assert "body" not in out.body.replace("unchanged", "")


def test_have_stale_or_malformed_returns_full(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="body")})
    for have in ("deadbeef", "not-a-rev", "  "):
        out = skill.get(id="a", have=have)
        assert "unchanged" not in out.body
        assert "body" in out.body


def test_full_overrides_have(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="body")})
    rev = _rev_of(skill.get(id="a").body)
    out = skill.get(id="a", have=rev, full=True)
    assert "unchanged" not in out.body
    assert "body" in out.body


def test_content_change_changes_rev(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    import precis.handlers.skill as skill_mod
    import precis.utils.skill_common as skill_common

    _install_corpus(monkeypatch, {"a": _md(body="body v1")})
    rev1 = _rev_of(skill.get(id="a").body)
    monkeypatch.setattr(skill_common, "_SKILLS_MAP_CACHE", {"a": _md(body="body v2")})
    monkeypatch.setattr(skill_mod, "_SKILL_GRAPH_CACHE", None)
    out = skill.get(id="a", have=rev1)
    assert "body v2" in out.body
    assert _rev_of(out.body) != rev1


def test_serve_logs_have_outcome(
    skill: SkillHandler,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_corpus(monkeypatch, {"a": _md(body="body")})
    with caplog.at_level("INFO", logger="precis.handlers.skill"):
        rev = _rev_of(skill.get(id="a").body)
        skill.get(id="a", have="deadbeef")
        skill.get(id="a", have=rev)
    msgs = [r.getMessage() for r in caplog.records if "skill serve" in r.getMessage()]
    assert [m.rsplit("have=", 1)[1] for m in msgs] == ["absent", "stale", "matched"]


# ── precis-status: previous-exit breadcrumb (gr341515) ─────────────────


@_NEEDS_SIGHUP
def test_status_silent_when_no_prior_breadcrumb(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case: no previous server ended notably, so the status
    body carries no "previous server exited" line at all."""
    from precis import install_watchdog

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    out = skill.get(id="precis-status")
    assert "previous server exited" not in out.body


@_NEEDS_SIGHUP
def test_status_surfaces_install_swapped_breadcrumb(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watchdog's exit must read as one line naming both
    fingerprints — matching gr341515's worked example verbatim."""
    from precis import install_watchdog

    monkeypatch.setattr(
        install_watchdog,
        "consume_last_exit_breadcrumb",
        lambda: {
            "written_at": "2026-09-14T22:19:41Z",
            "reason": "install-swapped",
            "old_fingerprint": "0e3eac8b",
            "new_fingerprint": "0e15f509",
            "git_sha": "abc123",
        },
    )
    out = skill.get(id="precis-status")
    assert (
        "previous server exited 2026-09-14T22:19:41Z — "
        "install swapped 0e3eac8b→0e15f509" in out.body
    )


@_NEEDS_SIGHUP
def test_status_surfaces_crash_breadcrumb_with_detail(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine crash must read distinguishably from a watchdog exit —
    the exception detail carries through into the rendered line."""
    from precis import install_watchdog

    monkeypatch.setattr(
        install_watchdog,
        "consume_last_exit_breadcrumb",
        lambda: {
            "written_at": "2026-09-14T23:00:00Z",
            "reason": "crash",
            "detail": "ValueError: boom",
        },
    )
    out = skill.get(id="precis-status")
    assert "previous server exited 2026-09-14T23:00:00Z — crashed" in out.body
    assert "ValueError: boom" in out.body


@_NEEDS_SIGHUP
def test_status_surfaces_normal_exit_breadcrumb(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import install_watchdog

    monkeypatch.setattr(
        install_watchdog,
        "consume_last_exit_breadcrumb",
        lambda: {"written_at": "2026-09-14T23:00:00Z", "reason": "exit"},
    )
    out = skill.get(id="precis-status")
    assert "previous server exited 2026-09-14T23:00:00Z — exited normally" in out.body


@_NEEDS_SIGHUP
def test_status_breadcrumb_is_consumed_not_repeated(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The renderer must call through to the real consume-on-read
    contract (not cache its own copy) — a second ``precis-status`` call
    against the real breadcrumb store must not repeat the line. This
    exercises the actual
    :func:`install_watchdog.consume_last_exit_breadcrumb` (not a stub)
    against a tmp breadcrumb path."""
    import json

    from precis import install_watchdog

    target = tmp_path / "last-exit.json"
    target.write_text(
        json.dumps({"written_at": "2026-09-14T23:00:00Z", "reason": "exit"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(install_watchdog, "_breadcrumb_path", lambda: target)

    # The real consumer takes the breadcrumb off disk once per PROCESS and
    # then serves it once per session, so what this test sees depends on
    # what else already ran in this xdist worker: any earlier test that
    # reached the real consumer leaves ``_breadcrumb_taken`` True with a
    # cached None, and this one then reads an empty body. That is why it
    # passed in isolation and failed on whichever CI shard happened to pair
    # it with such a test. Reset on the way in, and again on the way out so
    # this test does not do to a later one what was being done to it.
    install_watchdog._reset_breadcrumb_state_for_tests()
    try:
        first = skill.get(id="precis-status")
        assert "previous server exited" in first.body

        second = skill.get(id="precis-status")
        assert "previous server exited" not in second.body
    finally:
        install_watchdog._reset_breadcrumb_state_for_tests()


# ── precis-status: dep-sync marker (gr529877) ───────────────────────────


@_NEEDS_SIGHUP
def test_status_surfaces_degraded_prepare_marker(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr529877: a failed runtime dep sync lived only in ``docker logs``
    while the status page read clean — the marker must render as a WARN
    beside a ``dep_sync: degraded`` row, and spoil the OK verdict."""
    from precis import install_watchdog
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    monkeypatch.setattr(
        install_watchdog,
        "read_prepare_status",
        lambda: {
            "written_at": "2026-10-29T10:15:00Z",
            "state": "degraded",
            "detail": "dependency sync FAILED (wanted: simpleeval==2.1.0)",
        },
    )
    rows = dict(skill_mod._collect_build_info())
    assert rows["dep_sync"] == "degraded"
    body = skill.get(id="precis-status").body
    assert "WARN dep sync degraded" in body
    assert "simpleeval==2.1.0" in body
    assert "Overall: OK" not in body


@_NEEDS_SIGHUP
def test_status_silent_when_prepare_marker_ok_or_absent(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``ok`` marker — like no marker at all — renders quiet: the flag
    only speaks when it has something to say."""
    from precis import install_watchdog

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    monkeypatch.setattr(
        install_watchdog, "read_prepare_status", lambda: {"state": "ok"}
    )
    assert "dep sync degraded" not in skill.get(id="precis-status").body
    monkeypatch.setattr(install_watchdog, "read_prepare_status", lambda: None)
    assert "dep sync degraded" not in skill.get(id="precis-status").body


@_NEEDS_SIGHUP
def test_read_prepare_status_reads_the_marker_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The reader takes the JSON the prepare step writes, and tolerates a
    missing or corrupt file — a status probe must never raise."""
    import json

    from precis import install_watchdog

    target = tmp_path / "prepare-status.json"
    monkeypatch.setattr(install_watchdog, "_prepare_status_path", lambda: target)
    assert install_watchdog.read_prepare_status() is None
    target.write_text("not json", encoding="utf-8")
    assert install_watchdog.read_prepare_status() is None
    target.write_text(
        json.dumps({"state": "degraded", "detail": "metadata reinstall FAILED"}),
        encoding="utf-8",
    )
    assert install_watchdog.read_prepare_status() == {
        "state": "degraded",
        "detail": "metadata reinstall FAILED",
    }


@_NEEDS_SIGHUP
def test_status_names_kinds_that_failed_their_gate(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plugin that would not import is absent from the registered list,
    and the CLI path never shows the MCP banner — so status must name it
    with its reason, or an operator cannot tell a kind went dark
    (2026-10-02: pathway vanished from a local status without a word)."""
    from precis import install_watchdog
    from precis.kind_gate import Loadability

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    hub = Hub()
    # Plant the hub manually since we bypassed Handler._register_with.
    skill.hub = hub
    assert "Kinds unavailable" not in skill.get(id="precis-status").body
    hub.loadabilities["pathway"] = Loadability(
        kind="pathway", loaded=False, reason="plugin failed to import: autocatpath"
    )
    hub.loadabilities["route"] = Loadability(kind="route", loaded=True)
    body = skill.get(id="precis-status").body
    assert (
        "**Kinds unavailable: pathway (plugin failed to import: autocatpath).**" in body
    )
    assert "route (" not in body


@_NEEDS_SIGHUP
def test_status_renders_dark_switches_table(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr477799: precis-status names each dark service's lit/dark state."""
    from unittest.mock import MagicMock

    from precis import install_watchdog
    from precis.handlers import skill as skill_mod
    from precis.workers import service_config

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    monkeypatch.setattr(
        service_config,
        "dark_switch_states",
        lambda store: [
            {"service": "conflict_search", "state": "dark", "setting": "no row"}
        ],
    )
    out = "\n".join(skill_mod._render_dark_switches(MagicMock()))
    assert "conflict_search" in out and "dark" in out
    assert skill_mod._render_dark_switches(None) == [
        "_stateless build — no service_config to read_"
    ]
    assert "**Dark switches**" in skill.get(id="precis-status").body


# ── precis-status: per-section TTL cache (gr541005) ─────────────────────


def test_status_slow_sections_run_once_per_ttl(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two renders inside the TTL run each cold-cost probe at most once —
    the 82 s first-get had every section paying serially per call."""
    from precis import install_watchdog
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    calls: dict[str, int] = {}
    for name in (
        "_staleness",
        "_collect_database_info",
        "_render_dark_switches",
        "_render_fleet_utilisation",
        "_render_tool_latency",
        "_render_ann_indexes",
        "_collect_embedder_info",
        "_optional_dep_rows",
    ):
        orig = getattr(skill_mod, name)

        def counted(*a, _o=orig, _n=name, **kw):
            calls[_n] = calls.get(_n, 0) + 1
            return _o(*a, **kw)

        monkeypatch.setattr(skill_mod, name, counted)
    skill.get(id="precis-status")
    skill.get(id="precis-status")
    # Embedder rows only compute when a hub embedder exists.
    called = {k: v for k, v in calls.items() if k != "_collect_embedder_info"}
    assert called and all(n == 1 for n in called.values()), calls
    assert calls.get("_collect_embedder_info", 1) <= 1


def test_status_cache_expires_after_ttl(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TTL=0 disables caching: every section recomputes per render."""
    from precis import install_watchdog
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    monkeypatch.setattr(skill_mod, "_status_cache_ttl_s", lambda: 0.0)
    calls = {"n": 0}
    orig = skill_mod._staleness

    def counted():
        calls["n"] += 1
        return orig()

    monkeypatch.setattr(skill_mod, "_staleness", counted)
    skill.get(id="precis-status")
    skill.get(id="precis-status")
    assert calls["n"] == 2


def test_status_cache_drops_a_failed_probe(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe signalling failure via ``_ProbeUnavailable`` renders its
    fallback but is never cached — the boot warm that ran before the DB
    was up must not pin "unreachable" for the whole TTL past recovery
    (gr541005)."""
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(skill_mod, "_status_cache_ttl_s", lambda: 60.0)
    calls = {"n": 0}

    def compute() -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise skill_mod._ProbeUnavailable("unreachable: DB down")
        return "up"

    assert skill._status_cached("db_info", compute) == "unreachable: DB down"
    # Inside the TTL the recovered probe re-runs rather than serving stale.
    assert skill._status_cached("db_info", compute) == "up"
    assert calls["n"] == 2
    # The recovered value then caches like any success.
    assert skill._status_cached("db_info", compute) == "up"
    assert calls["n"] == 2


def test_status_db_section_recovers_inside_the_ttl(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end (gr541005): a render during a DB outage shows the
    unreachable line; the next render inside the TTL shows the
    recovered rows — before this fix the outage was cached for a
    minute past recovery."""
    from precis import install_watchdog
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(install_watchdog, "consume_last_exit_breadcrumb", lambda: None)
    monkeypatch.setattr(skill_mod, "_status_cache_ttl_s", lambda: 60.0)
    state = {"down": True}

    def probe(store: object) -> object:
        if state["down"]:
            raise skill_mod._ProbeUnavailable("unreachable: OperationalError: down")
        return [("name", "recovered-db")]

    monkeypatch.setattr(skill_mod, "_collect_database_info", probe)
    assert "unreachable: OperationalError: down" in skill.get(id="precis-status").body
    state["down"] = False
    body = skill.get(id="precis-status").body
    assert "unreachable: OperationalError: down" not in body
    assert "recovered-db" in body


def test_status_cache_raised_probe_is_not_cached(skill: SkillHandler) -> None:
    """A compute that raises propagates and leaves nothing cached."""
    calls = {"n": 0}

    def compute() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return "ok"

    with pytest.raises(RuntimeError, match="boom"):
        skill._status_cached("k", compute)
    assert skill._status_cached("k", compute) == "ok"
    assert calls["n"] == 2


def test_status_cache_expires_on_the_injected_clock(
    skill: SkillHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expiry is measured against ``_status_clock``: a warm entry serves
    until the clock passes the TTL, then recomputes."""
    from precis.handlers import skill as skill_mod

    monkeypatch.setattr(skill_mod, "_status_cache_ttl_s", lambda: 60.0)
    now = {"t": 1_000.0}
    skill._status_clock = lambda: now["t"]
    calls = {"n": 0}

    def compute() -> str:
        calls["n"] += 1
        return f"v{calls['n']}"

    assert skill._status_cached("k", compute) == "v1"
    now["t"] += 59.0
    assert skill._status_cached("k", compute) == "v1"
    now["t"] += 2.0
    assert skill._status_cached("k", compute) == "v2"
    assert calls["n"] == 2


def test_status_cold_section_never_blocks_a_warm_one(skill: SkillHandler) -> None:
    """A handler-wide lock made one slow cold probe stall every section,
    warm ones included. Computes single-flight per key now: while a cold
    section is parked mid-probe, a warm read and a second cold section
    both answer without waiting on it."""
    import threading

    assert skill._status_cached("warm", lambda: "w") == "w"
    entered = threading.Event()
    release = threading.Event()

    def slow_cold() -> str:
        entered.set()
        release.wait(timeout=5)
        return "cold-value"

    cold = threading.Thread(
        target=skill._status_cached, args=("cold", slow_cold), daemon=True
    )
    cold.start()
    try:
        assert entered.wait(timeout=5)
        assert skill._status_cached("warm", lambda: "recomputed") == "w"
        assert skill._status_cached("other", lambda: "o") == "o"
    finally:
        release.set()
        cold.join(timeout=5)
    assert skill._status_cache["cold"][1] == "cold-value"


def test_warm_status_starts_background_fill(skill: SkillHandler) -> None:
    skill.warm_status()
    assert skill._status_warm_started
    skill.warm_status()  # second call is a no-op, no extra thread


def test_fleet_utilisation_renders_seeded_pass_durations(store) -> None:
    """precis-status shows busy/polling shares from worker_logs duration_ms."""
    import json

    from precis.handlers import skill as skill_mod

    with store.pool.connection() as conn:
        for claimed, ms in ((3, 360_000), (0, 36_000)):
            conn.execute(
                "INSERT INTO worker_logs "
                "(ts, host, process, pass, level, message, payload) "
                "VALUES (now(), 'fu-host', 'fu-proc', 'runner', 'INFO', 'm', "
                "%s::jsonb)",
                (json.dumps({"handler": "x", "claimed": claimed, "duration_ms": ms}),),
            )
        conn.commit()
    out = "\n".join(skill_mod._render_fleet_utilisation(store))
    row = next(line for line in out.splitlines() if "fu-host" in line)
    assert "fu-proc" in row and "10%" in row and "1%" in row and "2" in row
    assert "Lanes idle beside queued work:" in out
    assert "busy = time in passes that claimed work" in out
    assert skill_mod._render_fleet_utilisation(None) == [
        "_stateless build — no worker_logs to read_"
    ]


# ── synthesised skills read with an extent (gr8887570) ──────────────────

_SYNTH_MARKERS = {
    "precis-status": "# precis-status",
    "precis-help": "precis-help",
    "precis-toc": "precis-toc",
}


@pytest.mark.parametrize("slug", sorted(_SYNTH_MARKERS))
def test_synthesised_skill_reads_with_an_extent(skill: SkillHandler, slug: str) -> None:
    """``skill.eye`` serves a synthesised slug instead of raising "no live
    skill": the extent path used to look only for a skill file."""
    plain = skill.get(id=slug).body
    assert _SYNTH_MARKERS[slug] in plain
    out = skill.eye(id=slug, extent="verbatim")
    assert _SYNTH_MARKERS[slug] in out.body
    assert "no live skill" not in out.body


@pytest.mark.parametrize("slug", sorted(_SYNTH_MARKERS))
def test_runtime_serves_a_synthesised_skill_with_an_extent(
    runtime_with_store: PrecisRuntime, slug: str
) -> None:
    body = runtime_with_store.dispatch(
        "get", {"kind": "skill", "id": slug, "extent": "verbatim"}
    )
    assert "no live skill" not in body
    assert _SYNTH_MARKERS[slug] in body


@pytest.mark.parametrize("slug", sorted(_SYNTH_MARKERS))
def test_synthesised_skill_eye_refuses_a_bad_extent(
    skill: SkillHandler, slug: str
) -> None:
    """The synthesised short-circuit validates like any skill (gr8887571)."""
    with pytest.raises(BadInput):
        skill.eye(id=slug, extent="bogus")


@pytest.mark.parametrize("slug", sorted(_SYNTH_MARKERS))
def test_synthesised_skill_eye_refuses_a_bad_ring(
    skill: SkillHandler, slug: str
) -> None:
    with pytest.raises(BadInput):
        skill.eye(id=slug, extent="fisheye", ring="bogus")


@pytest.mark.parametrize("slug", sorted(_SYNTH_MARKERS))
def test_synthesised_skill_eye_refuses_q_off_the_verbatim_rung(
    skill: SkillHandler, slug: str
) -> None:
    with pytest.raises(BadInput):
        skill.eye(id=slug, extent="fisheye", q="embedder")


def test_synthesised_skill_eye_strips_a_claimed_worktree_prefix(
    skill: SkillHandler,
) -> None:
    out = skill.eye(id="wt-anything/precis-status", extent="verbatim")
    assert "# precis-status" in out.body
