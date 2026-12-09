"""Tests for the ``alert`` kind — producer module + read handler.

The producer (:mod:`precis.alerts`) is the write side any worker uses;
:class:`precis.handlers.alert.AlertHandler` is the agent-facing read /
triage side. Nursery's end-to-end alert behaviour is covered in
``test_nursery.py``; these tests pin the producer's dedup / resolve /
severity semantics and the handler's list views directly.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from precis import alerts as alerts_mod
from precis.alerts import (
    STATE_OPEN,
    STATE_RESOLVED,
    list_open_alerts,
    open_alert_severity,
    raise_alert,
    resolve_stale_alerts,
)
from precis.dispatch import Hub
from precis.errors import Unsupported
from precis.handlers.alert import AlertHandler
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.store.types import Tag
from precis.testing.alerts import raise_alert_row
from tests.conftest import id_of


def _tags(store: Store, ref_id: int) -> set[str]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t USING(tag_id) "
            "WHERE rt.ref_id = %s AND t.namespace = 'OPEN'",
            (ref_id,),
        ).fetchall()
    return {r[0] for r in rows}


# ── producer: raise / dedup ────────────────────────────────────────


def test_raise_alert_inserts_open_with_tags(store: Store) -> None:
    aid, _ = raise_alert_row(
        store,
        source="nursery:spin-loop",
        fingerprint="spin-loop:42",
        title="[spin-loop] chase on #42",
        detail="1872 chase events in 24h",
        severity="warn",
        subject_ref_id=42,
    )
    tags = _tags(store, aid)
    assert alerts_mod.STATE_OPEN in tags
    assert "alert-source:nursery:spin-loop" in tags
    assert "severity:warn" in tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta, alert_source, fingerprint, resolved_at "
            "FROM refs WHERE ref_id = %s",
            (aid,),
        ).fetchone()
    assert row is not None
    meta = row[0]
    assert meta["fingerprint"] == "spin-loop:42"
    assert meta["subject_ref_id"] == 42
    assert meta["seen_count"] == 1
    # Migration 0099: dedup identity is a real column, not just a meta key.
    assert row[1] == "nursery:spin-loop"
    assert row[2] == "spin-loop:42"
    assert row[3] is None


def test_raise_alert_dedups_on_fingerprint(store: Store) -> None:
    a1, _ = raise_alert_row(
        store, source="s", fingerprint="fp:1", title="first", severity="info"
    )
    a2, _ = raise_alert_row(
        store, source="s", fingerprint="fp:1", title="second", severity="info"
    )
    assert a1 == a2  # same row
    assert len([a for a in list_open_alerts(store) if a["source"] == "s"]) == 1
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title, meta->>'seen_count' FROM refs WHERE ref_id = %s", (a1,)
        ).fetchone()
    assert row is not None
    assert row[0] == "second"  # title refreshed
    assert int(row[1]) == 2  # seen bumped


def test_raise_alert_distinct_fingerprints_are_distinct_rows(store: Store) -> None:
    a1, _ = raise_alert_row(store, source="s", fingerprint="fp:1", title="a")
    a2, _ = raise_alert_row(store, source="s", fingerprint="fp:2", title="b")
    assert a1 != a2


def test_open_alert_severity_reads_the_current_open_row(store: Store) -> None:
    assert (
        open_alert_severity(store, source="s", fingerprint="fp:sev") is None
    )  # nothing open yet

    raise_alert(store, source="s", fingerprint="fp:sev", title="a", severity="warn")
    assert open_alert_severity(store, source="s", fingerprint="fp:sev") == "warn"

    # A repeat raise at a higher severity bumps the SAME open row (dedup on
    # fingerprint) — this is the case disk_check's warn->crit escalation
    # relies on: open_alert_severity must read the PRIOR value, so a caller
    # can tell "bumped from warn" apart from "already critical".
    raise_alert(store, source="s", fingerprint="fp:sev", title="a", severity="critical")
    assert open_alert_severity(store, source="s", fingerprint="fp:sev") == "critical"

    # Scoped to (source, fingerprint) — an unrelated fingerprint is untouched.
    assert open_alert_severity(store, source="s", fingerprint="fp:other") is None


def test_open_alert_severity_none_after_resolve(store: Store) -> None:
    raise_alert(
        store, source="s", fingerprint="fp:resolved", title="a", severity="warn"
    )
    resolve_stale_alerts(store, source="s", live_fingerprints=set())
    assert open_alert_severity(store, source="s", fingerprint="fp:resolved") is None


def test_open_alert_unique_index_blocks_duplicate(store: Store) -> None:
    """The partial unique index (migration 0030, rebuilt off the
    alert_source/fingerprint columns by 0099) is the DB backstop for the
    cross-node raise_alert race: a *second* open row for the same
    (source, fingerprint) is rejected. raise_alert's own advisory lock
    keeps real callers off this path; here we INSERT + dual-write the
    columns directly (mirroring raise_alert's own insert path), exactly
    as a raced second nursery instance that skipped the lock would."""
    raise_alert(store, source="s", fingerprint="fp:dup", title="first")
    with pytest.raises(psycopg.errors.UniqueViolation):
        with store.tx() as conn:
            ref = store.insert_ref(
                kind="alert",
                slug=None,
                title="raced duplicate",
                meta={"alert_source": "s", "fingerprint": "fp:dup"},
                conn=conn,
            )
            conn.execute(
                "UPDATE refs SET alert_source = %s, fingerprint = %s WHERE ref_id = %s",
                ("s", "fp:dup", ref.id),
            )


def test_resolved_then_reraise_does_not_conflict(store: Store) -> None:
    """A resolved alert (meta.resolved_at set) is outside the partial
    index predicate, so when the condition recurs the fresh open row
    doesn't collide with the historical resolved one."""
    raise_alert(store, source="s", fingerprint="fp:re", title="a")
    resolve_stale_alerts(store, source="s", live_fingerprints=[])  # resolve it
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:re", title="b")
    open_s = [a for a in list_open_alerts(store) if a["source"] == "s"]
    assert len(open_s) == 1
    assert open_s[0]["ref_id"] == aid


def test_raise_alert_severity_change_keeps_single_tag(store: Store) -> None:
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:1", title="a", severity="info"
    )
    raise_alert(store, source="s", fingerprint="fp:1", title="a", severity="critical")
    sev_tags = {t for t in _tags(store, aid) if t.startswith("severity:")}
    assert sev_tags == {"severity:critical"}


def test_raise_alert_coerces_unknown_severity(store: Store) -> None:
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:1", title="a", severity="oops"
    )
    assert "severity:warn" in _tags(store, aid)


def test_raise_alert_extra_meta_merges_on_insert(store: Store) -> None:
    """``extra_meta`` (e.g. a backlog detector's true ``total``) is merged
    into the stored ``meta`` on the first INSERT."""
    aid, is_new = raise_alert_row(
        store,
        source="nursery:orphan",
        fingerprint="orphan:1",
        title="a",
        severity="info",
        extra_meta={"total": 297},
    )
    assert is_new
    with store.pool.connection() as conn:
        row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (aid,)).fetchone()
    assert row is not None
    assert row[0]["total"] == 297


def test_raise_alert_extra_meta_merges_on_update(store: Store) -> None:
    """A repeat sighting with a changed ``extra_meta`` value merges the new
    value onto the already-open alert."""
    aid, _ = raise_alert_row(
        store,
        source="nursery:orphan",
        fingerprint="orphan:1",
        title="a",
        severity="info",
        extra_meta={"total": 55},
    )
    aid2, is_new = raise_alert_row(
        store,
        source="nursery:orphan",
        fingerprint="orphan:1",
        title="a — changed",
        severity="info",
        extra_meta={"total": 62},
    )
    assert aid2 == aid
    assert not is_new
    with store.pool.connection() as conn:
        row = conn.execute("SELECT meta FROM refs WHERE ref_id = %s", (aid,)).fetchone()
    assert row is not None
    assert row[0]["total"] == 62


def test_raise_alert_links_subject_ref(store: Store) -> None:
    """gr514321: an alert raised with ``subject_ref_id`` carries a real
    ``related-to`` edge to its subject, so a bare get's links section
    names the flagged ref instead of leaving the reader to grep."""
    todo = store.insert_ref(kind="todo", slug=None, title="the waiting todo")
    aid, _ = raise_alert_row(
        store,
        source="nursery:long-wait",
        fingerprint="long-wait:1",
        title="[long-wait] the waiting todo",
        detail="waiting 9d on quota-window",
        severity="info",
        subject_ref_id=todo.id,
    )
    edges = [(l.dst_ref_id, l.relation) for l in store.links_for(aid, direction="out")]
    assert edges == [(todo.id, "related-to")]
    # The edge is visible from the subject side too.
    inbound = store.links_for(todo.id, direction="in")
    assert [(l.src_ref_id, l.relation) for l in inbound] == [(aid, "related-to")]


def test_raise_alert_repeat_sighting_does_not_duplicate_subject_link(
    store: Store,
) -> None:
    """Nursery re-raises every still-open finding each pass — the edge
    must stay singular across sightings."""
    todo = store.insert_ref(kind="todo", slug=None, title="t")
    aid, _ = raise_alert_row(
        store,
        source="s",
        fingerprint="fp:dup-edge",
        title="a",
        subject_ref_id=todo.id,
    )
    for _ in range(3):
        raise_alert(
            store,
            source="s",
            fingerprint="fp:dup-edge",
            title="a",
            subject_ref_id=todo.id,
        )
    assert len(store.links_for(aid, direction="out")) == 1


def test_raise_alert_backfills_subject_link_on_existing_open_alert(
    store: Store,
) -> None:
    """An alert minted before subject links existed (or without one)
    picks the edge up on a later sighting, not just on fresh INSERTs."""
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:backfill", title="a")
    todo = store.insert_ref(kind="todo", slug=None, title="t")
    aid2, is_new = raise_alert_row(
        store,
        source="s",
        fingerprint="fp:backfill",
        title="a",
        subject_ref_id=todo.id,
    )
    assert aid2 == aid and not is_new
    edges = [l.dst_ref_id for l in store.links_for(aid, direction="out")]
    assert edges == [todo.id]


def test_raise_alert_missing_subject_still_raises(store: Store) -> None:
    """A subject id that names no live ref must not sink the raise — the
    alert lands without the edge rather than failing the nursery pass."""
    aid, is_new = raise_alert_row(
        store,
        source="s",
        fingerprint="fp:gone",
        title="t",
        subject_ref_id=999_999_999,
    )
    assert is_new
    assert store.links_for(aid, direction="out") == []


# ── producer: dedup-write throttle (fix #2) ────────────────────────


def _counting_update_ref(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Wrap ``store.update_ref`` to record every call, mirroring the
    no-op-write assertion pattern in
    ``test_llm_serving.py::test_advertise_skips_noop_write_but_writes_on_change``.
    ``raise_alert``'s dedup path routes its write through
    ``store.update_ref``, so a throttled (skipped) sighting leaves this
    list empty."""
    calls: list[Any] = []
    orig_update_ref = store.update_ref

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return orig_update_ref(*args, **kwargs)

    monkeypatch.setattr(store, "update_ref", counting)
    return calls


def _seen_count(store: Store, ref_id: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'seen_count' FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_raise_alert_first_repeat_always_writes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The *first* repeat sighting always bumps seen_count to 2 — even
    with byte-identical content and well inside the throttle window — so
    the `seen_count > 1` display invariant holds from the second sighting
    on."""
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:first-repeat", title="a", severity="warn"
    )
    calls = _counting_update_ref(store, monkeypatch)
    raise_alert(
        store, source="s", fingerprint="fp:first-repeat", title="a", severity="warn"
    )
    assert len(calls) == 1
    assert _seen_count(store, aid) == 2


def test_raise_alert_throttles_unchanged_repeat_within_window(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A *second* repeat sighting (so the first-repeat guarantee no
    longer applies) with unchanged title/severity/detail, still inside
    the default 900s throttle window, issues NO write at all."""
    aid, _ = raise_alert_row(
        store,
        source="s",
        fingerprint="fp:throttled",
        title="a",
        severity="warn",
        detail="d",
    )
    raise_alert(  # first repeat — always writes, bumps to 2
        store,
        source="s",
        fingerprint="fp:throttled",
        title="a",
        severity="warn",
        detail="d",
    )
    assert _seen_count(store, aid) == 2

    calls = _counting_update_ref(store, monkeypatch)
    raise_alert(  # second repeat, unchanged — must be throttled (no write)
        store,
        source="s",
        fingerprint="fp:throttled",
        title="a",
        severity="warn",
        detail="d",
    )
    assert calls == []
    assert _seen_count(store, aid) == 2  # unchanged — not bumped again


def test_raise_alert_changed_content_always_writes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeat sighting with changed title/severity/detail writes even
    inside the throttle window — content changes are never throttled."""
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:changed", title="a", severity="warn"
    )
    raise_alert(  # first repeat — always writes, bumps to 2
        store, source="s", fingerprint="fp:changed", title="a", severity="warn"
    )
    assert _seen_count(store, aid) == 2

    calls = _counting_update_ref(store, monkeypatch)
    raise_alert(  # second repeat, title changed — must write
        store, source="s", fingerprint="fp:changed", title="b", severity="warn"
    )
    assert len(calls) == 1
    assert _seen_count(store, aid) == 3


def test_raise_alert_throttle_env_var_forces_stale_refresh(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PRECIS_ALERT_RERAISE_THROTTLE_SECONDS=0`` makes every repeat
    sighting stale immediately, so even unchanged content writes."""
    monkeypatch.setenv(alerts_mod.ALERT_RERAISE_THROTTLE_ENV, "0")
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:zero", title="a")
    raise_alert(store, source="s", fingerprint="fp:zero", title="a")  # first repeat
    assert _seen_count(store, aid) == 2

    calls = _counting_update_ref(store, monkeypatch)
    raise_alert(store, source="s", fingerprint="fp:zero", title="a")
    assert len(calls) == 1
    assert _seen_count(store, aid) == 3


# ── producer: resolve ──────────────────────────────────────────────


def test_resolve_stale_only_resolves_absent_fingerprints(store: Store) -> None:
    raise_alert(store, source="s", fingerprint="keep", title="keep")
    raise_alert(store, source="s", fingerprint="drop", title="drop")
    n = resolve_stale_alerts(store, source="s", live_fingerprints=["keep"])
    assert n == 1
    open_fps = {a["title"] for a in list_open_alerts(store) if a["source"] == "s"}
    assert open_fps == {"keep"}


def test_resolve_stale_scoped_to_source(store: Store) -> None:
    raise_alert(store, source="a", fingerprint="x", title="ax")
    raise_alert(store, source="b", fingerprint="x", title="bx")
    # Resolving source 'a' with an empty live set must not touch 'b'.
    resolve_stale_alerts(store, source="a", live_fingerprints=[])
    sources = {al["source"] for al in list_open_alerts(store)}
    assert "b" in sources
    assert "a" not in sources


def test_resolved_alert_carries_resolved_tag_and_timestamp(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp", title="t")
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    tags = _tags(store, aid)
    assert STATE_RESOLVED in tags
    assert alerts_mod.STATE_OPEN not in tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta, resolved_at FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    assert "resolved_at" in row[0]  # dual-write into meta kept
    assert row[1] is not None  # migration 0099: real column set too


def test_resolve_stale_alerts_column_and_tag_flip_together(store: Store) -> None:
    """The `resolved_at` column (0099) and the alert-state:resolved tag
    flip in the same transaction — and once resolved, the (source,
    fingerprint) pair is free again (the unique index only covers
    resolved_at IS NULL rows) so a recurrence can re-raise cleanly."""
    aid1, _ = raise_alert_row(store, source="s", fingerprint="fp:re2", title="a")
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT resolved_at FROM refs WHERE ref_id = %s", (aid1,)
        ).fetchone()
    assert row is not None
    assert row[0] is not None

    # Re-raise the same (source, fingerprint) — the index must not block it.
    aid2, is_new = raise_alert_row(store, source="s", fingerprint="fp:re2", title="b")
    assert is_new is True
    assert aid2 != aid1
    open_s = [a for a in list_open_alerts(store) if a["source"] == "s"]
    assert [a["ref_id"] for a in open_s] == [aid2]


def test_resolve_alert_dismisses_single_open_alert(store: Store) -> None:
    """Manual dismiss (the /alerts button): one ref flips tag +
    resolved_at together, records resolved_by, leaves siblings open,
    and frees the (source, fingerprint) unique-index slot for a
    re-raise if the condition persists."""
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:dis", title="dis")
    other, _ = raise_alert_row(store, source="s", fingerprint="fp:keep", title="keep")

    assert alerts_mod.resolve_alert(store, aid, resolved_by="operator") is True

    tags = _tags(store, aid)
    assert STATE_RESOLVED in tags
    assert alerts_mod.STATE_OPEN not in tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta, resolved_at FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    assert row[1] is not None  # column and tag flipped together
    assert row[0].get("resolved_by") == "operator"
    assert "resolved_at" in row[0]  # meta dual-write kept

    open_ids = {a["ref_id"] for a in list_open_alerts(store) if a["source"] == "s"}
    assert open_ids == {other}

    # Still-live condition re-raises cleanly as a fresh row.
    aid2, is_new = raise_alert_row(store, source="s", fingerprint="fp:dis", title="dis")
    assert is_new is True
    assert aid2 != aid


def test_resolve_alert_noop_on_non_open(store: Store) -> None:
    """False (no write) for an unknown id and for an already-resolved
    alert — the benign dismiss-vs-auto-resolve race."""
    assert alerts_mod.resolve_alert(store, 999999999) is False
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:done", title="t")
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    assert alerts_mod.resolve_alert(store, aid) is False


# ── producer: rolling-deploy transition shim (NULL columns, meta-only) ──


def _insert_old_code_open_alert(
    store: Store, *, source: str, fingerprint: str, title: str
) -> int:
    """Mint an OPEN alert row shaped like an *old-code* node would leave
    it mid-rollout: migration 0099's ``alert_source``/``fingerprint``
    columns are left NULL, and the dedup identity lives only in
    ``meta`` (the pre-0099 write path)."""
    meta = {
        "alert_source": source,
        "fingerprint": fingerprint,
        "severity": "warn",
        "detail": "",
        "seen_count": 1,
    }
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="alert", slug=None, title=title, meta=meta, conn=conn
        )
        for tag in (
            Tag.open(STATE_OPEN),
            Tag.open(f"alert-source:{source}"),
            Tag.open("severity:warn"),
        ):
            store.add_tag(ref.id, tag, set_by="system", conn=conn)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT alert_source, fingerprint FROM refs WHERE ref_id = %s", (ref.id,)
        ).fetchone()
    assert row == (None, None)  # sanity: this is the NULL-column shape
    return int(ref.id)


def test_raise_alert_dedups_onto_null_column_row_during_rollout(
    store: Store,
) -> None:
    """A new-code node's ``raise_alert`` must still find and dedup onto
    an open alert row an old-code node left with NULL alert_source /
    fingerprint columns (meta-only), rather than missing it and
    inserting a duplicate that then never dedups or resolves."""
    old_id = _insert_old_code_open_alert(
        store, source="s", fingerprint="fp:rollout", title="old"
    )
    new_id, is_new = raise_alert_row(
        store, source="s", fingerprint="fp:rollout", title="new", severity="warn"
    )
    assert is_new is False
    assert new_id == old_id
    # No duplicate row was inserted for this (source, fingerprint) — count
    # via COALESCE since the pre-existing row's own columns are still
    # NULL (raise_alert's dedup-write path only patches meta/title, not
    # the columns; the column dual-write only happens on first INSERT).
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT count(*) FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'alert'
               AND r.retired_at IS NULL
               AND COALESCE(r.alert_source, r.meta->>'alert_source') = 's'
               AND COALESCE(r.fingerprint, r.meta->>'fingerprint') = 'fp:rollout'
               AND t.namespace = 'OPEN'
               AND t.value = %s
            """,
            (STATE_OPEN,),
        ).fetchone()
    assert row is not None
    assert row[0] == 1


def test_resolve_stale_alerts_resolves_null_column_row_during_rollout(
    store: Store,
) -> None:
    """``resolve_stale_alerts`` must also see and resolve a NULL-column
    (meta-only) row left by an old-code node."""
    old_id = _insert_old_code_open_alert(
        store, source="s", fingerprint="fp:rollout-resolve", title="old"
    )
    n = resolve_stale_alerts(store, source="s", live_fingerprints=[])
    assert n == 1
    tags = _tags(store, old_id)
    assert STATE_RESOLVED in tags
    assert alerts_mod.STATE_OPEN not in tags
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT resolved_at FROM refs WHERE ref_id = %s", (old_id,)
        ).fetchone()
    assert row is not None
    assert row[0] is not None


# ── producer: list ordering ────────────────────────────────────────


def test_list_open_alerts_orders_critical_first(store: Store) -> None:
    raise_alert(store, source="s", fingerprint="i", title="info one", severity="info")
    raise_alert(store, source="s", fingerprint="c", title="crit", severity="critical")
    raise_alert(store, source="s", fingerprint="w", title="warn", severity="warn")
    order = [a["severity"] for a in list_open_alerts(store)]
    assert order[0] == "critical"
    assert order.index("critical") < order.index("warn") < order.index("info")


# ── handler: read / triage surface ─────────────────────────────────


def test_handler_open_view_lists_open_alerts(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    raise_alert(
        store, source="s", fingerprint="fp:1", title="open alert", severity="warn"
    )
    resp = handler.get(id="/open")
    assert "open alert" in resp.body
    assert "1 open alert" in resp.body


def test_handler_open_view_empty_is_all_clear(hub: Hub) -> None:
    handler = AlertHandler(hub=hub)
    resp = handler.get(id="/open")
    assert "no open alerts" in resp.body.lower()


def _backdate(
    store: Store, ref_id: int, *, created_hours: int, updated_minutes: int
) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - make_interval(hours => %s), "
            "updated_at = now() - make_interval(mins => %s) WHERE ref_id = %s",
            (created_hours, updated_minutes, ref_id),
        )


def test_handler_open_rows_carry_first_raised_and_last_reported(
    hub: Hub, store: Store
) -> None:
    """gr648197: whole-day age read every same-day alert as ``0``, so a
    live alert was indistinguishable from a stale one. The listing rows
    now carry the /alerts web tab's two stamps (minute precision) plus a
    scaled age."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:ages", title="aged alert"
    )
    _backdate(store, aid, created_hours=72, updated_minutes=43)
    body = handler.get(id="/open").body
    assert "first_raised" in body
    assert "last_reported" in body
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT created_at, updated_at FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    created, updated = row
    assert created.strftime("%Y-%m-%d %H:%MZ") in body
    assert updated.strftime("%Y-%m-%d %H:%MZ") in body
    # scaled age since the last report — 43 minutes back reads "43m",
    # not the whole-day "0" that made same-day alerts unreadable.
    assert "43m" in body


def test_handler_search_rows_carry_first_raised_and_last_reported(
    hub: Hub, store: Store
) -> None:
    """search(kind='alert') rows flow through the same hits table — the
    two stamps ride them too, not just the /open listing."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:search-ages", title="credit outage live"
    )
    _backdate(store, aid, created_hours=26, updated_minutes=10)
    body = handler.search(q="credit").body
    assert "first_raised" in body
    assert "last_reported" in body
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT created_at, updated_at FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    created, updated = row
    assert created.strftime("%Y-%m-%d %H:%MZ") in body
    assert updated.strftime("%Y-%m-%d %H:%MZ") in body
    assert "10m" in body


def test_handler_recent_rows_carry_first_raised_and_last_reported(
    hub: Hub, store: Store
) -> None:
    """gr648197: the skill doc promises ``/recent`` rows the same two
    stamps — but the view used to fall through to the base preview
    table (id|preview|tags) and carried neither an age nor a stamp.
    It now routes through the hits table like ``/open`` and search."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:recent-ages", title="recent aged alert"
    )
    _backdate(store, aid, created_hours=5, updated_minutes=12)
    body = handler.get(id="/recent").body
    assert "first_raised" in body
    assert "last_reported" in body
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT created_at, updated_at FROM refs WHERE ref_id = %s", (aid,)
        ).fetchone()
    assert row is not None
    created, updated = row
    assert created.strftime("%Y-%m-%d %H:%MZ") in body
    assert updated.strftime("%Y-%m-%d %H:%MZ") in body
    assert "12m" in body


@pytest.mark.parametrize(
    ("seconds", "label"),
    [
        (-5, "0s"),  # clock skew clamps, never a negative label
        (45, "45s"),
        (89, "89s"),
        (90, "1m"),
        (3600, "60m"),
        (5399, "89m"),
        (5400, "1h"),
        (171999, "47h"),
        (172800, "2d"),
        (10 * 86400, "10d"),
    ],
)
def test_scaled_age_buckets(seconds: int, label: str) -> None:
    from datetime import timedelta

    from precis.handlers._numeric_ref import scaled_age

    assert scaled_age(timedelta(seconds=seconds)) == label


def test_handler_get_by_id_reads_one_alert(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:1", title="readable alert"
    )
    resp = handler.get(id=aid)
    assert "readable alert" in resp.body


def test_handler_bare_get_shows_detail_and_subject_link(hub: Hub, store: Store) -> None:
    """gr514321: a bare get used to render title + tags only — the
    waiting-for reason and the subject link were invisible without
    ``view='detail'``. Both ride the default view now."""
    handler = AlertHandler(hub=hub)
    todo = store.insert_ref(kind="todo", slug=None, title="Set prod override")
    aid, _ = raise_alert_row(
        store,
        source="nursery:long-wait",
        fingerprint="long-wait:5",
        title="[long-wait] Set prod override",
        detail="waiting 9d on quota-window; check whether the dependency is still alive",
        severity="info",
        subject_ref_id=todo.id,
    )
    body = handler.get(id=aid).body
    assert "waiting 9d on quota-window" in body
    assert "Links:" in body
    assert "Set prod override" in body


# ── handler: view='detail' / 'full' (gr259632) ─────────────────────


def test_handler_view_detail_renders_body_lifecycle_and_fingerprint(
    hub: Hub, store: Store
) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store,
        source="nursery:spin-loop",
        fingerprint="spin-loop:99",
        title="[spin-loop] chase on #99",
        detail="1872 chase events in 24h",
        severity="critical",
    )
    resp = handler.get(id=aid, view="detail")
    body = resp.body
    assert "[spin-loop] chase on #99" in body
    assert "1872 chase events in 24h" in body
    assert "[open]" in body
    assert "severity: critical" in body
    assert "source: nursery:spin-loop" in body
    assert "fingerprint: spin-loop:99" in body
    assert "seen_count: 1" in body
    assert "created_at:" in body
    assert "updated_at:" in body
    assert "resolved_at:" not in body  # still open — no resolved timestamp


def test_handler_view_detail_reuses_shared_links_rendering(
    hub: Hub, store: Store
) -> None:
    """view='detail' surfaces the ref's link graph via the same shared
    renderer as view='links' / view='raw' — not a duplicated formatter."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:linked", title="cond")
    other, _ = raise_alert_row(
        store, source="s", fingerprint="fp:target", title="target"
    )
    handler.link(id=aid, target=f"alert:{other}")
    body = handler.get(id=aid, view="detail").body
    assert "Links:" in body
    assert "target" in body  # the linked alert's title, via the shared renderer


def test_handler_view_full_is_alias_of_detail(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:alias", title="cond", severity="warn"
    )
    detail_resp = handler.get(id=aid, view="detail")
    full_resp = handler.get(id=aid, view="full")
    assert detail_resp.body == full_resp.body


def test_handler_view_detail_shows_resolved_state_and_timestamp(
    hub: Hub, store: Store
) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store, source="s", fingerprint="fp:resolved-detail", title="t"
    )
    alerts_mod.resolve_alert(store, aid, resolved_by="operator")
    body = handler.get(id=aid, view="detail").body
    assert "[resolved]" in body
    assert "resolved_at:" in body


def test_handler_unknown_view_lists_detail_and_full_as_options(
    hub: Hub, store: Store
) -> None:
    from precis.errors import Unsupported

    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:bogus", title="t")
    with pytest.raises(Unsupported) as exc:
        handler.get(id=aid, view="bogus")
    assert exc.value.options is not None
    assert "detail" in exc.value.options
    assert "full" in exc.value.options
    assert "links" in exc.value.options
    assert "raw" in exc.value.options


def test_other_numeric_ref_kind_does_not_gain_detail_view(hub: Hub) -> None:
    """The 'detail'/'full' alias lives on AlertHandler only — a sibling
    numeric-ref kind (memory) must not pick it up as a side effect of the
    shared base class."""
    from precis.errors import Unsupported
    from precis.handlers.memory import MemoryHandler

    handler = MemoryHandler(hub=hub)
    mid = id_of(handler.put(text="a memory").body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=mid, view="detail")
    assert exc.value.options is not None
    assert "detail" not in exc.value.options


# ── handler: tag-verb lifecycle sync (resolved_at ↔ alert-state) ───


def _lifecycle_row(store: Store, ref_id: int) -> tuple[Any, dict[str, Any]]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT resolved_at, meta FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None
    return row[0], row[1]


def test_tag_verb_resolve_stamps_resolved_at(hub: Hub, store: Store) -> None:
    """The documented ack path — a bare tag swap — now moves the column
    too, so the 0099 unique-index slot frees and the condition can
    re-raise cleanly instead of hitting a violation."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:tag", title="cond")
    handler.tag(id=aid, add=["alert-state:resolved"], remove=["alert-state:open"])
    resolved_at, meta = _lifecycle_row(store, aid)
    assert resolved_at is not None
    assert meta["resolved_at"]
    assert meta["resolved_by"] == "agent"
    tags = _tags(store, aid)
    assert STATE_RESOLVED in tags and STATE_OPEN not in tags
    # The slot is free: the still-live condition re-raises as a new row.
    nid, is_new = raise_alert_row(store, source="s", fingerprint="fp:tag", title="cond")
    assert is_new is True and nid != aid


def test_tag_verb_remove_open_only_still_stamps(hub: Hub, store: Store) -> None:
    """Sync reconciles by final state: dropping the open tag without
    adding the resolved one must still free the unique-index slot."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:half", title="cond")
    handler.tag(id=aid, remove=["alert-state:open"])
    resolved_at, _meta = _lifecycle_row(store, aid)
    assert resolved_at is not None
    _, is_new = raise_alert(store, source="s", fingerprint="fp:half", title="cond")
    assert is_new is True


def test_tag_verb_reopen_clears_resolved_at(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:re", title="cond")
    assert alerts_mod.resolve_alert(store, aid, resolved_by="operator") is True
    handler.tag(id=aid, add=["alert-state:open"], remove=["alert-state:resolved"])
    resolved_at, meta = _lifecycle_row(store, aid)
    assert resolved_at is None
    assert "resolved_at" not in meta and "resolved_by" not in meta
    # Back in the open set: the next sighting dedups onto it.
    rid, is_new = raise_alert_row(store, source="s", fingerprint="fp:re", title="cond")
    assert is_new is False and rid == aid


def test_tag_verb_reopen_rejected_when_condition_re_raised(
    hub: Hub, store: Store
) -> None:
    """Reopening history whose (source, fingerprint) slot a fresh open
    alert now holds would violate the unique index — rejected atomically
    (tags roll back with the column)."""
    from precis.errors import BadInput

    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:live", title="cond")
    assert alerts_mod.resolve_alert(store, aid) is True
    nid, is_new = raise_alert_row(
        store, source="s", fingerprint="fp:live", title="cond"
    )
    assert is_new is True
    with pytest.raises(BadInput, match=str(nid)):
        handler.tag(id=aid, add=["alert-state:open"], remove=["alert-state:resolved"])
    resolved_at, _meta = _lifecycle_row(store, aid)
    assert resolved_at is not None
    tags = _tags(store, aid)
    assert STATE_RESOLVED in tags and STATE_OPEN not in tags


def test_tag_verb_unrelated_edit_leaves_resolved_at(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:ack", title="cond")
    handler.tag(id=aid, add=["ack-seen"])
    resolved_at, _meta = _lifecycle_row(store, aid)
    assert resolved_at is None
    assert alerts_mod.STATE_OPEN in _tags(store, aid)


# ── critical push (asa_bot message path) ───────────────────────────


def test_notify_critical_alert_queues_message_when_target_set(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With PRECIS_OPS_ALERT_TARGET set, a critical push queues a
    `kind='message'` to that channel (asa_bot then posts it)."""
    from precis.alerts import notify_critical_alert

    monkeypatch.setenv("PRECIS_OPS_ALERT_TARGET", "discord/1/2/3")
    ok = notify_critical_alert(
        store, "dead-worker: agent on maple", "silent 12h", fingerprint="dw:m:agent"
    )
    assert ok is True
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title, meta->>'target', meta->>'status', meta->>'proactive' "
            "FROM refs WHERE kind='message' AND meta->>'target'='discord/1/2/3' "
            "ORDER BY ref_id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    assert "dead-worker" in row[0]
    assert row[1] == "discord/1/2/3"
    assert row[2] == "queued"
    assert row[3] == "true"


def test_ops_post_body_stamps_divider_and_timestamp() -> None:
    """The posted payload opens with a rule line and a ``<t:epoch:f>``
    timestamp so successive posts read as separate reports (gr491339)."""
    from datetime import UTC, datetime

    stamped = datetime(2026, 10, 16, 9, 30, tzinfo=UTC)
    out = alerts_mod._ops_post_body("the report body", now=stamped)
    head, sep, rest = out.partition("\n\n")
    assert sep == "\n\n" and rest == "the report body"
    rule, ts = head.split("\n")
    assert rule == alerts_mod.OPS_POST_DIVIDER
    assert ts == f"<t:{int(stamped.timestamp())}:f>"


def test_queue_ops_message_stores_wrapped_body(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queued message_body chunk itself carries divider + timestamp —
    asa_bot posts the chunk verbatim, so the wrap must land here."""
    monkeypatch.setenv("PRECIS_OPS_ALERT_TARGET", "discord/1/2/3")
    assert alerts_mod.queue_ops_message(store, "t", "payload text") is True
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT c.text FROM chunks c JOIN refs r USING(ref_id) "
            "WHERE r.kind='message' AND c.chunk_kind='message_body' "
            "ORDER BY c.chunk_id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    text = row[0]
    assert text.startswith(alerts_mod.OPS_POST_DIVIDER + "\n<t:")
    assert text.endswith(":f>\n\npayload text")


def test_notify_critical_alert_is_dark_without_target(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No target configured → no push, no message row (default)."""
    from precis.alerts import notify_critical_alert

    monkeypatch.delenv("PRECIS_OPS_ALERT_TARGET", raising=False)
    assert notify_critical_alert(store, "x", "y") is False


# ── failure ids: validation, rule_id, history, composite get ───────────


def test_raise_alert_rejects_slash_in_source_and_empty_fingerprint(
    store: Store,
) -> None:
    """D1: sources never contain ``/`` (the composite id splits on the
    first one); an empty fingerprint has no identity to dedup on."""
    with pytest.raises(ValueError, match="may not contain '/'"):
        raise_alert(store, source="bad/source", fingerprint="x", title="t")
    with pytest.raises(ValueError, match="non-empty"):
        raise_alert(store, source="nursery:spin-loop", fingerprint="", title="t")


def test_raise_alert_stamps_registered_rule_id(store: Store) -> None:
    aid, _ = raise_alert_row(
        store,
        source="nursery:dead-worker",
        fingerprint="dead-worker:maple:precis-worker",
        title="dead",
        severity="critical",
    )
    ref = store.get_ref(kind="alert", id=aid)
    assert ref is not None
    assert ref.meta["rule_id"] == "nursery:dead-worker/dead-worker:{host}:{process}"
    # a repeat sighting keeps it (the refresh patch carries it too)
    raise_alert(
        store,
        source="nursery:dead-worker",
        fingerprint="dead-worker:maple:precis-worker",
        title="dead (still)",
        severity="critical",
    )
    ref = store.get_ref(kind="alert", id=aid)
    assert ref is not None and ref.meta["rule_id"].startswith("nursery:dead-worker/")


def test_raise_alert_unregistered_id_still_raises_without_rule_id(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    """A catalogue gap is a test failure (tests/test_alert_ids.py), never a
    production raise failure."""
    with caplog.at_level("WARNING", logger="precis.alerts"):
        aid, is_new = raise_alert_row(store, source="s", fingerprint="fp:1", title="t")
    assert is_new
    ref = store.get_ref(kind="alert", id=aid)
    assert ref is not None and "rule_id" not in ref.meta
    assert any("unregistered failure id s/fp:1" in r.message for r in caplog.records)


def test_alert_history_never_open_resolved_and_recurrence(store: Store) -> None:
    src, fp = "watchdog:discovery", "embed"
    h = alerts_mod.alert_history(store, source=src, fingerprint=fp)
    assert h["state"] == "never" and h["recurrence"] == 0 and h["open"] is None

    aid, _ = raise_alert_row(store, source=src, fingerprint=fp, title="embed stale")
    raise_alert(store, source=src, fingerprint=fp, title="embed stale")
    h = alerts_mod.alert_history(store, source=src, fingerprint=fp)
    assert h["state"] == "open"
    assert h["recurrence"] == 1
    assert h["open"]["ref_id"] == aid and h["open"]["seen_count"] == 2

    resolve_stale_alerts(store, source=src, live_fingerprints=[])
    h = alerts_mod.alert_history(store, source=src, fingerprint=fp)
    assert h["state"] == "resolved" and h["open"] is None
    assert h["last_resolved_at"] is not None

    # resolve → re-raise mints a NEW row: recurrence is what tells flaky from fixed
    aid2, is_new = raise_alert_row(
        store, source=src, fingerprint=fp, title="embed stale again"
    )
    assert is_new and aid2 != aid
    h = alerts_mod.alert_history(store, source=src, fingerprint=fp)
    assert h["state"] == "open" and h["recurrence"] == 2


def test_handler_composite_id_not_open_is_well_formed(hub: Hub) -> None:
    """AC3: on a healthy system the id read answers "not open" — never
    NotFound — and carries the rule's meaning, budget and triage."""
    handler = AlertHandler(hub=hub)
    body = handler.get(id="watchdog:discovery/embed").body
    assert body.startswith("# watchdog:discovery/embed [not open]")
    assert "rule: watchdog:discovery/embed" in body
    assert "budget 2h" in body
    assert "service: embedder" in body
    assert "triage:" in body and "idle-unloads" in body
    assert "state: never · recurrence: 0 row(s)" in body
    assert "check: not in the last health_digest snapshot" in body


def test_handler_composite_id_open_shows_live_row_and_recurrence(
    hub: Hub, store: Store
) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(
        store,
        source="nursery:host-dark",
        fingerprint="host-dark:birch",
        title="[host-dark] birch",
        detail="no heartbeat 40min",
        severity="critical",
    )
    body = handler.get(id="nursery:host-dark/host-dark:birch").body
    assert body.startswith("# nursery:host-dark/host-dark:birch [open]")
    assert f"open: alert {aid} · severity critical · seen_count 1" in body
    assert "no heartbeat 40min" in body
    assert "recurrence: 1 row(s)" in body
    assert f"{render_verb('get', 'alert', id=aid, view='detail')}" in body


def test_handler_composite_id_splits_on_first_slash(hub: Hub, store: Store) -> None:
    """Fingerprints may contain ``/`` (prod convention — llm-degraded,
    pass-dead, ``birch:/``); only the first slash separates source."""
    handler = AlertHandler(hub=hub)
    raise_alert(
        store,
        source="watchdog:condition",
        fingerprint="llm-degraded:z-ai/glm-4.7-flash/openai_compat/cloud",
        title="llm degraded",
    )
    body = handler.get(
        id="watchdog:condition/llm-degraded:z-ai/glm-4.7-flash/openai_compat/cloud"
    ).body
    assert "[open]" in body
    assert "rule: watchdog:condition/llm-degraded:{model}/{transport}/{tier}" in body
    body = handler.get(id="disk_check/birch:/").body
    assert body.startswith("# disk_check/birch:/ [not open]")


def test_handler_composite_id_unregistered_says_so(hub: Hub) -> None:
    body = handler_body = AlertHandler(hub=hub).get(id="s/fp:1").body
    assert "[not open]" in handler_body
    assert "UNREGISTERED" in body


def test_handler_rules_view_lists_the_catalogue(hub: Hub) -> None:
    from precis.alert_ids import ALERT_RULES

    body = AlertHandler(hub=hub).get(id="/rules").body
    assert f"{len(ALERT_RULES)} registered failure ids" in body
    assert "## watchdog:discovery" in body
    assert "- embed [warn, budget 2h]" in body
    assert "## nursery:dead-worker" in body
    assert "triage:" in body
    # every rule's subject appears
    for r in ALERT_RULES:
        assert r.subject in body, r.id


def test_handler_list_id_refuses_view_kwarg(hub: Hub) -> None:
    """gr572708: ``get(kind='alert', id='/rules', view='attention')``
    silently rendered the whole catalogue — a ``/``-id takes no
    ``view=``; the refusal names the list selectors it does take."""
    handler = AlertHandler(hub=hub)
    with pytest.raises(Unsupported, match="takes no view=") as exc:
        handler.get(id="/rules", view="attention")
    assert exc.value.options == ["recent", "open", "rules", "health"]
    assert "'attention'" in str(exc.value)
    # A *valid* concrete-id view is refused too — it would no-op.
    with pytest.raises(Unsupported, match="takes no view="):
        handler.get(id="/open", view="detail")
    # The plain-listing spellings still fold to the listing (gr492994).
    assert "registered failure ids" in handler.get(id="/rules", view="index").body


def test_handler_health_view_without_snapshot(hub: Hub) -> None:
    body = AlertHandler(hub=hub).get(id="/health").body
    assert body.startswith("# health panel — no health_digest eval yet")
    assert "open alerts: none" in body
    # live freshness probes still render (they need no snapshot)
    assert "watchdog:ingest/papers_ingested" in body


def test_handler_health_view_terse_ok_rows(hub: Hub, monkeypatch: Any) -> None:
    """Render diet: stale/unknown rows keep their detail (the actionable
    text); ok rows render id + severity + age only — the check's detail
    is one ``get(kind='alert', id='<id>')`` away."""
    from datetime import UTC, datetime

    from precis.workers import health_digest

    panel: dict[str, Any] = {
        "computed_at": datetime(2026, 10, 14, 8, 0, tzinfo=UTC),
        "snapshot_age_hours": 0.5,
        "open_alerts": {"warn": 1, "critical": 2},
        "open_critical": [{"ref_id": 489172, "title": "cedar host-dark"}],
        "checks": [
            {
                "id": "watchdog:discovery/embed",
                "status": "ok",
                "detail": "chunks embedded: 0 pending (caught up)",
                "severity": "warn",
                "age_hours": 0.4,
                "live": True,
            },
            {
                "id": "watchdog:reading/card_forge",
                "status": "ok",
                "detail": "card-forge: 82.1h ago (budget 170h, card_forge schedule)",
                "severity": "warn",
                "age_hours": 82.1,
                "live": False,
            },
            {
                "id": "watchdog:ingest/news",
                "status": "stale",
                "detail": "a news ref landing: last seen 30.0h ago",
                "severity": "warn",
                "age_hours": 30.0,
                "live": False,
            },
        ],
    }
    monkeypatch.setattr(
        health_digest, "health_panel", lambda store, conn=None: dict(panel)
    )
    body = AlertHandler(hub=hub).get(id="/health").body
    assert "a news ref landing: last seen 30.0h ago" in body
    assert "0 pending (caught up)" not in body
    assert "- watchdog:discovery/embed [warn, 0.4h] (live)" in body
    assert "## ok (2)" in body
    # gr489193: an ok row's age carries its resolved budget
    assert "- watchdog:reading/card_forge [warn, 82.1h of 170h]" in body
    # gr489194: the critical count names its alerts; the cap overflow points on
    assert "## open critical (2)\n- al489172 cedar host-dark" in body
    assert '- more: get {"path": "alert/get", "id": "/open"}' in body


def test_tag_verb_add_resolved_replaces_open(hub: Hub, store: Store) -> None:
    """gr479086: ``alert-state:`` is mutually exclusive — adding
    ``resolved`` alone drops ``open`` and stamps ``resolved_at`` so the
    unique-index slot frees (the alert leaves the open list)."""
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:excl", title="cond")
    handler.tag(id=aid, add=["alert-state:resolved"])
    assert _tags(store, aid) & {STATE_OPEN, STATE_RESOLVED} == {STATE_RESOLVED}
    resolved_at, _meta = _lifecycle_row(store, aid)
    assert resolved_at is not None
    assert aid not in {a["ref_id"] for a in list_open_alerts(store)}
    _, is_new = raise_alert(store, source="s", fingerprint="fp:excl", title="cond")
    assert is_new is True


def test_tag_verb_add_open_replaces_resolved(hub: Hub, store: Store) -> None:
    handler = AlertHandler(hub=hub)
    aid, _ = raise_alert_row(store, source="s", fingerprint="fp:excl2", title="cond")
    assert alerts_mod.resolve_alert(store, aid, resolved_by="operator") is True
    handler.tag(id=aid, add=["alert-state:open"])
    assert _tags(store, aid) & {STATE_OPEN, STATE_RESOLVED} == {STATE_OPEN}
    resolved_at, _meta = _lifecycle_row(store, aid)
    assert resolved_at is None


# ── acknowledgement: a TTL on a still-open row ─────────────────────


def _ack_in(store: Store, ref_id: int, **delta: float) -> None:
    from datetime import UTC, datetime, timedelta

    assert alerts_mod.ack_alert(
        store, ref_id, until=datetime.now(UTC) + timedelta(**delta), acked_by="t"
    )


def _row(store: Store, ref_id: int) -> tuple[Any, ...]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT resolved_at, (meta->>'seen_count')::int, meta->>'acked_by' "
            "FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    assert row is not None
    return tuple(row)


def test_ack_silences_readers_without_resolving(store: Store) -> None:
    from precis_web.nav import _alerts_count

    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    before = _alerts_count(store)
    _ack_in(store, aid, days=1)

    assert aid not in [a["ref_id"] for a in list_open_alerts(store)]
    shown = {a["ref_id"]: a for a in list_open_alerts(store, include_acked=True)}
    assert shown[aid]["acked_until"] is not None
    assert _alerts_count(store) == before - 1
    resolved_at, _, by = _row(store, aid)
    assert resolved_at is None
    assert by == "t"
    assert alerts_mod.STATE_OPEN in _tags(store, aid)
    assert "alert-state:acknowledged" not in _tags(store, aid)


def test_ack_does_not_stop_dedup_or_repage(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    _ack_in(store, aid, days=1)
    aid2, is_new = raise_alert_row(store, source="s", fingerprint="a", title="t")
    assert (aid2, is_new) == (aid, False)
    assert _row(store, aid)[1] == 2


def test_expired_ack_is_live_again(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    _ack_in(store, aid, seconds=-60)
    assert aid in [a["ref_id"] for a in list_open_alerts(store)]


def test_unack_restores_visibility(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    _ack_in(store, aid, days=1)
    assert alerts_mod.unack_alert(store, aid)
    assert aid in [a["ref_id"] for a in list_open_alerts(store)]


def test_ack_still_auto_resolves_when_condition_clears(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    _ack_in(store, aid, days=1)
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    assert _row(store, aid)[0] is not None
    assert STATE_RESOLVED in _tags(store, aid)


def test_ack_does_not_carry_over_a_resolve_reraise(store: Store) -> None:
    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    _ack_in(store, aid, days=1)
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    aid2, is_new = raise_alert_row(store, source="s", fingerprint="a", title="t")
    assert is_new and aid2 != aid
    assert aid2 in [a["ref_id"] for a in list_open_alerts(store)]


def test_ack_refuses_a_non_open_alert_and_naive_datetimes(store: Store) -> None:
    from datetime import UTC, datetime, timedelta

    aid, _ = raise_alert_row(store, source="s", fingerprint="a", title="t")
    with pytest.raises(ValueError):
        alerts_mod.ack_alert(store, aid, until=datetime(2030, 1, 1))
    resolve_stale_alerts(store, source="s", live_fingerprints=[])
    assert not alerts_mod.ack_alert(
        store, aid, until=datetime.now(UTC) + timedelta(days=1)
    )


# ── quiet-window auto-resolve (gr500373) ───────────────────────────


def _age(store: Store, ref_id: int, seconds: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET updated_at = now() - make_interval(secs => %s) "
            "WHERE ref_id = %s",
            (seconds, ref_id),
        )


def _resolved(store: Store, ref_id: int) -> tuple[Any, Any]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT resolved_at, meta->>'resolved_by' FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
    assert row is not None
    return row[0], row[1]


@pytest.mark.parametrize(
    ("source", "fingerprint", "quiet_s"),
    [
        ("budget", "cap-hourly", alerts_mod.QUIET_RESOLVE_BUDGET_S),
        ("sweeper", "off-lane-pin:cedar/dft", alerts_mod.QUIET_RESOLVE_OFF_LANE_S),
    ],
)
def test_resolve_quiet_alerts_closes_only_past_window(
    store: Store, source: str, fingerprint: str, quiet_s: int
) -> None:
    aid, _ = raise_alert_row(
        store, source=source, fingerprint=fingerprint, title="t", severity="warn"
    )
    _age(store, aid, quiet_s - 600)  # still inside the window: firing recently
    assert alerts_mod.resolve_quiet_alerts(store) == 0
    assert _resolved(store, aid)[0] is None
    assert alerts_mod.STATE_OPEN in _tags(store, aid)

    _age(store, aid, quiet_s + 600)
    assert alerts_mod.resolve_quiet_alerts(store) == 1
    resolved_at, by = _resolved(store, aid)
    assert resolved_at is not None
    assert by == alerts_mod.QUIET_RESOLVED_BY
    assert alerts_mod.STATE_OPEN not in _tags(store, aid)
    # Idempotent, and a re-fire mints a fresh open row.
    assert alerts_mod.resolve_quiet_alerts(store) == 0
    aid2, is_new = raise_alert_row(
        store, source=source, fingerprint=fingerprint, title="t", severity="warn"
    )
    assert is_new and aid2 != aid


@pytest.mark.parametrize("fingerprint", ["quota-5h", "cap-daily"])
def test_resolve_quiet_alerts_ignores_other_families(
    store: Store, fingerprint: str
) -> None:
    """cap-daily can stand overnight with no paid call to refresh it, so
    quiet does not mean cleared; it is never auto-resolved."""
    aid, _ = raise_alert_row(
        store, source="budget", fingerprint=fingerprint, title="t", severity="warn"
    )
    _age(store, aid, 10 * 24 * 3600)
    assert alerts_mod.resolve_quiet_alerts(store) == 0
    assert _resolved(store, aid)[0] is None


# ── breaker ↔ quiet-resolve end-to-end (gr500373) ────────────────────


def _latest_alert_id(store: Store, fingerprint: str) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'alert' AND fingerprint = %s "
            "ORDER BY ref_id DESC LIMIT 1",
            (fingerprint,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _fake_breaker_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Pin the breaker's refresh clock at a just-booted host's uptime (monotonic
    time counts from boot); advance it by bumping ``clock[0]``."""
    from precis.budget import breaker as breaker_mod

    clock = [120.0]
    monkeypatch.setattr(breaker_mod, "_clock", lambda: clock[0])
    return clock


def test_budget_cap_alert_survives_quiet_window_while_tripped(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A standing cap trip keeps the alert open: the breaker's periodic
    refresh (``_ALERT_REFRESH_S``) bumps ``updated_at``, so the quiet sweep
    never sees a live breach as stale (gr500373)."""
    from precis.budget import breaker as breaker_mod
    from precis.budget.meter import BudgetStatus

    clock = _fake_breaker_clock(monkeypatch)
    breaker_mod._reset_alert_state()
    try:
        tripped = BudgetStatus(
            hourly_spent=22.4, daily_spent=22.4, hourly_cap=20.0, daily_cap=50.0
        )
        breaker_mod._sync_alert(store, "hourly", tripped)
        aid = _latest_alert_id(store, "cap-hourly")
        assert alerts_mod.STATE_OPEN in _tags(store, aid)

        # Age the row past the quiet window, then run the refresh tick.
        _age(store, aid, alerts_mod.QUIET_RESOLVE_BUDGET_S + 600)
        clock[0] += breaker_mod._ALERT_REFRESH_S + 1
        breaker_mod._sync_alert(store, "hourly", tripped)
        assert alerts_mod.resolve_quiet_alerts(store) == 0
        assert _resolved(store, aid)[0] is None
        assert alerts_mod.STATE_OPEN in _tags(store, aid)
    finally:
        breaker_mod._reset_alert_state()


def test_budget_cap_alert_resolves_when_window_rolls_under_cap(
    store: Store,
) -> None:
    """Breach raises cap-hourly; once the rolling hour is back under the cap
    the next gate sync resolves it (gr500373)."""
    from precis.budget import breaker as breaker_mod
    from precis.budget.meter import BudgetStatus

    breaker_mod._reset_alert_state()
    try:
        tripped = BudgetStatus(
            hourly_spent=22.4, daily_spent=22.4, hourly_cap=20.0, daily_cap=50.0
        )
        breaker_mod._sync_alert(store, "hourly", tripped)
        aid = _latest_alert_id(store, "cap-hourly")
        assert alerts_mod.STATE_OPEN in _tags(store, aid)

        breaker_mod._sync_alert(store, None, None)
        assert _resolved(store, aid)[0] is not None
        assert alerts_mod.STATE_OPEN not in _tags(store, aid)
    finally:
        breaker_mod._reset_alert_state()


def test_budget_cap_alert_reraises_after_quiet_resolve(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quiet-resolved cap alert whose trip is still standing re-opens as a
    fresh alert on the next refresh tick — a new breach is never swallowed by
    the closed row (gr500373)."""
    from precis.budget import breaker as breaker_mod
    from precis.budget.meter import BudgetStatus

    clock = _fake_breaker_clock(monkeypatch)
    breaker_mod._reset_alert_state()
    try:
        tripped = BudgetStatus(
            hourly_spent=22.4, daily_spent=22.4, hourly_cap=20.0, daily_cap=50.0
        )
        breaker_mod._sync_alert(store, "hourly", tripped)
        aid = _latest_alert_id(store, "cap-hourly")

        # The quiet sweep closes it (e.g. a lull where no paid call reached
        # the gate), then the still-tripped breaker's refresh re-raises.
        _age(store, aid, alerts_mod.QUIET_RESOLVE_BUDGET_S + 600)
        assert alerts_mod.resolve_quiet_alerts(store) == 1
        clock[0] += breaker_mod._ALERT_REFRESH_S + 1
        breaker_mod._sync_alert(store, "hourly", tripped)

        aid2 = _latest_alert_id(store, "cap-hourly")
        assert aid2 != aid
        assert alerts_mod.STATE_OPEN in _tags(store, aid2)
        assert _resolved(store, aid2)[0] is None
    finally:
        breaker_mod._reset_alert_state()
