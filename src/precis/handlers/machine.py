"""MachineHandler — ``kind='machine'``, one ref per host in the fleet.

gr549585 (Reto ruling 2026-11-02): agents and pages needed a first-class
thing to point at for a host — "ran on <host>" links to a machine ref.

Slice 1 shape (the ruling's spec):

* One slug-addressed ref per host, public id ``ma_<host>``. The ref's
  ``meta`` holds **stable facts only** — ``host``, ``platform``,
  ``release``, ``role``, ``gpu`` — mirrored into a ``card_combined``
  chunk (ord=-1) so the ref embeds and searches.
* ``get`` overlays **live state read at request time** from
  ``host_heartbeat`` (migration 0017, written by
  :mod:`precis.workers.heartbeat`): load average, CPU temperature and
  last-seen UTC. Those fields are **never** written into the ref body,
  chunks or embeddings — the graph doesn't churn on a one-minute
  collector. A host with no heartbeat row shows ``no heartbeat``,
  **never** "down" (a daemon-free host is a real state, not a failure).
* ``get`` also joins the beat's memory sample (gr813107): per-service
  cgroup and per-container **reserve** (``MemoryMax`` / container
  limit), **use now** and **at peak** (``MemoryCurrent`` /
  ``MemoryPeak``, docker stats), and the host-level
  used/peak/admitted/headroom line — the "where does this host's RAM
  go" read. Live like the rest of the overlay, never stored on the ref.
* ``search`` filters by ``platform`` / ``role`` (case-insensitive
  substring on the meta fact) and ``status`` (``live`` / ``stale`` /
  ``no heartbeat``, derived from heartbeat age against the same 600 s
  horizon the web Status tab uses). Unfiltered lists every ref.
* ``get(view='thermal')`` reads host heartbeats directly so hosts
  without machine refs still appear, as they do on the web Status page.
* ``view='daemons'`` (gr627361) — the read-only release daemon cohort:
  every live host that attests for a deploy (the shared
  :mod:`precis.daemon_fleet` read ``release_confirm`` counts), with
  each host's heartbeat ``code_sha`` — the last-beating process's boot
  version — and beat time beside the installed ``worker_units``
  snapshot, so installed metadata is never read as the running version.
  The ``processes`` column carries the per-process evidence
  (``meta.code_sha_by_process``: each named process's own sha and beat
  age); persistent ``activity``/``boot_ids`` merge keys are marked as
  such, never listed as live processes (td649547). A published
  ``deploy.fleet`` ``covered`` list gates membership — an uncovered
  host's worker evidence does not admit it; ephemeral, container-id
  and stale (>60 min) beats are excluded; live non-attestors show as
  a note, never counted (gr623769).
  The same ``code_sha`` / units facts overlay the single-host ``get``.
* ``put(kind='machine', mode='sync')`` upserts one ref per host in
  ``host_heartbeat`` (plus any extra ``hosts=[...]`` named in args — a
  daemon-free host that never beats still gets a ref). There is no
  deploy-inventory reader in the tree to source more hosts from, so
  heartbeat plus ``hosts=`` is the whole census. **Run by hand only** —
  nothing wires it to a cadence, hook or worker pass.
* ``put(kind='machine', id='<host|ma_<host>>', args={platform, role,
  gpu})`` is the manual upsert for one ref — the door for facts the
  collector can't see (GPU model, role).

Linkable like every other slug kind: ``link(kind='job', id=…,
target='machine:ma_<host>')`` resolves through the normal link-target
path — no new relation. Capability sourcing (deploy config,
service_config, worker lanes) is slice 2 — see
`gr692107`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, ClassVar

from precis import daemon_fleet
from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound
from precis.format import render_agent_table
from precis.handlers._eye import is_eye_view
from precis.handlers._links_render import render_links_section, render_links_view
from precis.handlers._slug_ref_shared import search_hits_slug_refs
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.store._heartbeat_ops import HostHeartbeat
from precis.store.types import ChunkInsert, Ref
from precis.utils import handle_registry
from precis.utils.link_tag_ops import (
    apply_link_ops,
    apply_tag_ops,
    check_relation_constraints,
    format_link_tag_ack,
    require_link_target,
    require_tag_ops,
    validate_link_mode,
    validate_relation,
)
from precis.utils.link_target import canonical_python_target, parse_link_target
from precis.utils.slug_ref import resolve_live_slug_ref

#: A host is ``live`` while its heartbeat is this fresh — the same 600 s
#: horizon the web Status tab flags quiet hosts with
#: (``precis_web/routes/status.py::_STALE_AFTER_S``) and nursery's
#: ``HOST_DARK_SILENCE_MIN`` dark detector uses. Past it the machine is
#: ``stale``; with no row at all it is ``no heartbeat``.
_LIVE_AFTER_S = 600

_SLUG_BAD = re.compile(r"[^a-z0-9._-]+")
_SLUG_PREFIX = "ma_"

#: meta keys a manual put / sync may carry — the stable facts the ref
#: body is allowed to hold (gr549585 ruling: platform, role, GPU; host
#: is identity; release rides with platform as collector-reported).
_FACT_KEYS = ("platform", "release", "role", "gpu")


def slug_for(host: str) -> str:
    """``<host>`` → ``ma_<host>`` — the machine ref's public id.

    Lowercase, one sanitising pass over anything outside
    ``[a-z0-9._-]`` so a heartbeat-reported hostname lands a clean slug.
    Returns ``""`` for an empty/unsalvageable host — callers treat that
    as a bad input, never mint.
    """
    norm = _SLUG_BAD.sub("-", host.strip().lower()).strip("-.")
    return f"{_SLUG_PREFIX}{norm}" if norm else ""


def host_for(id: str) -> str:
    """``ma_<host>`` or a bare ``<host>`` → the bare host name."""
    s = id.strip()
    return s[len(_SLUG_PREFIX) :] if s.startswith(_SLUG_PREFIX) else s


def status_of(hb: HostHeartbeat | None, *, now: datetime) -> str:
    """The request-time status derivation — ``live`` / ``stale`` /
    ``no heartbeat`` — from one ``host_heartbeat`` row's age."""
    if hb is None:
        return "no heartbeat"
    age = (now - hb.ts).total_seconds()
    return "live" if age <= _LIVE_AFTER_S else "stale"


def _age_label(hb: HostHeartbeat | None, *, now: datetime) -> str:
    if hb is None:
        return "never"
    return _beat_age(hb.ts, now=now)


def _beat_age(ts: datetime, *, now: datetime) -> str:
    age = max(0.0, (now - ts).total_seconds())
    if age < 90:
        return f"{int(age)}s ago"
    if age < 90 * 60:
        return f"{age / 60:.0f}m ago"
    if age < 48 * 3600:
        return f"{age / 3600:.0f}h ago"
    return f"{age / 86400:.0f}d ago"


def _processes_label(b: daemon_fleet.DaemonBeat, *, now: datetime) -> str:
    """The per-process evidence column (td649547).

    Entries from ``meta.code_sha_by_process`` — each named process's own
    advertised ``{sha, at}`` — render as ``<proc>@<sha12> (<beat age>)``:
    that is per-process boot version AND freshness (a stopped process's
    entry keeps its old ``at``, visibly stale). Keys that only exist in
    the persistent ``activity``/``boot_ids`` merge maps — a stopped
    process's key survives forever, so key presence is never liveness —
    are named but marked as having no per-process evidence.
    """
    parts: list[str] = []
    for proc, ent in sorted(b.process_shas.items()):
        sha = ent.get("sha")
        label = f"{proc}@{str(sha)[:12]}" if sha else f"{proc}@?"
        at = ent.get("at")
        if isinstance(at, datetime):
            label += f" ({_beat_age(at, now=now)})"
        else:
            label += " (no stamp)"
        parts.append(label)
    keys = sorted((set(b.activity) | set(b.boot_ids)) - set(b.process_shas))
    if keys:
        parts.append(", ".join(keys) + " — persistent keys, no per-process evidence")
    return "; ".join(parts) or "—"


def _units_label(worker_units: dict[str, Any] | None) -> str:
    """The installed-metadata column: the ``worker_units`` systemctl
    snapshot — installed unit files and their states, never the running
    version (that is ``code_sha``)."""
    if worker_units is None:
        return "no snapshot"
    units = worker_units.get("units")
    if not isinstance(units, dict):
        return "—"
    if not units:
        return "none installed"
    return ", ".join(
        f"{name}:{(state or {}).get('active_state') or '?'}"
        for name, state in units.items()
    )


#: Window the host-level memory peak reads back over (gr813107) — the
#: default ``host_heartbeat_log`` retention.
_MEM_PEAK_HOURS = 14 * 24.0


def _num(value: Any) -> float | None:
    """A numeric meta value as float; anything else (incl. bool) → None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _gib(mb: float | None) -> str:
    """MiB → one-decimal GiB for the memory view; ``None`` → '—'."""
    return "—" if mb is None else f"{mb / 1024:.1f}"


def _ts_z(ts: datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _card_text(host: str, meta: dict[str, Any]) -> str:
    """The embedded card — stable facts ONLY.

    Live fields (load, temp_c, last-seen) must never reach this text:
    it lands in ``chunks`` and ``chunk_embeddings``, where a one-minute
    collector would churn the graph. Facts come from ``meta`` alone.
    """
    lines = [f"machine {host}"]
    for k in _FACT_KEYS:
        v = meta.get(k)
        if v not in (None, ""):
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def _mh(ref_id: int) -> str:
    return handle_registry.format_handle("machine", ref_id)


class MachineHandler(Handler):
    """Slug-addressed host ref; live state overlaid from host_heartbeat."""

    #: heartbeat-reported facts written by sync, not agent prose: the
    #: agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True

    spec: ClassVar[KindSpec] = KindSpec(
        kind="machine",
        title="Machine",
        description=(
            "A host in the fleet — one ref per machine, id 'ma_<host>'. "
            "The ref body holds stable facts only (platform, role, GPU); "
            'get {"path": "machine/get", "id": "ma_<host>"} overlays live load, CPU '
            "temperature and last-seen read at request time from "
            "host_heartbeat — 'no heartbeat' (never 'down') when the host "
            "has no row — plus the beat's memory sample: per-service/"
            "container reserve, use now, peak and live headroom "
            '(gr813107). search {"t": "machine"} filters by platform=, '
            "role= and status= ('live'|'stale'|'no heartbeat'); "
            "unfiltered lists all. Refs are created/refreshed by "
            'create {"path": "machine/put", "mode": "sync"}, run by hand, or '
            'create {"path": "machine/put", "id": "<host>", "platform": "<platform>", "role": "<role>", "gpu": "<gpu>"}'
            " for one. "
            'get {"path": "machine/get", "view": "thermal"} shows every reporting host\'s '
            "last temperature and heartbeat freshness. "
            'get {"path": "machine/get", "view": "daemons"} reads the release daemon '
            "cohort — each attestor's heartbeat code_sha (last-beating "
            "process's boot version) plus per-process sha/beat evidence "
            "where advertised, the same cohort release_confirm "
            "attests. Linkable — "
            'create {"path": "<kind>/link", "target": "machine:ma_<host>"}. See precis-machine-help.'
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=False,
        id_required=False,
        modes=("sync",),
        views=("daemons", "links", "thermal"),
    )

    kind: ClassVar[str] = "machine"

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("machine: store required")
        self.store = hub.store
        self.hub = hub

    # ── get ──────────────────────────────────────────────────────────

    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        q: str | None = None,
        rel: str | None = None,
        of_kind: str | None = None,
        limit: Any = None,
        cursor: str | None = None,
        **_kw: Any,
    ) -> Response:
        if view == "thermal":
            if any(value is not None for value in (id, q, rel, of_kind, limit, cursor)):
                raise BadInput(
                    "view='thermal' takes no id or filters",
                    next='get {"path": "machine/get", "view": "thermal"}',
                )
            return self._thermal_view()
        if id is None:
            if view == "daemons":
                if q is not None:
                    raise BadInput(
                        "view='daemons' takes no q= — it is the whole "
                        "release daemon cohort",
                        next='get {"path": "machine/get", "view": "daemons"}',
                    )
                return self._daemons_view()
            if view is not None and not is_eye_view(view):
                raise BadInput(
                    f"the machine kind has no view {view!r} without id=",
                    next='get {"path": "machine/get", "view": "daemons"} reads the '
                    'release daemon cohort; search {"t": "machine"} lists '
                    'all; get {"path": "machine/get", "id": "ma_<host>"} reads one',
                )
            return self.search(q=q)
        if isinstance(id, list):
            raise BadInput(
                'get {"path": "machine/get"} takes one id',
                next='get {"path": "machine/get", "id": "ma_<host>"}',
            )
        if view is not None:
            if is_eye_view(view):
                return self.eye(id=id, extent=view)
            if view == "daemons":
                raise BadInput(
                    "machine view='daemons' takes no id= — it reads the whole cohort",
                    next='get {"path": "machine/get", "view": "daemons"}; '
                    'get {"path": "machine/get", "id": "ma_<host>"} shows one host\'s '
                    "code_sha",
                )
            if view != "links":
                raise BadInput(
                    f"the machine kind has no view {view!r}",
                    next='get {"path": "machine/get", "id": "ma_<host>", "view": "links"}',
                )
            return render_links_view(
                self.store,
                self._resolve_ref(id),
                sense="machine",
                rel=rel,
                of_kind=of_kind,
                limit=limit,
                cursor=cursor,
            )
        ref = self._resolve_ref(id)
        hb = self._heartbeat_map().get((ref.meta or {}).get("host", ""))
        return Response(body=self._render_one(ref, hb))

    # ── search ───────────────────────────────────────────────────────

    def search(
        self,
        *,
        q: str | None = None,
        platform: str | None = None,
        role: str | None = None,
        status: str | None = None,
        view: str | None = None,
        page_size: int = 50,
        **_kw: Any,
    ) -> Response:
        if view is not None:
            if view != "daemons":
                raise BadInput(
                    f"the machine kind has no search view {view!r}",
                    next='search {"t": "machine"} lists all; '
                    "view='daemons' reads the release daemon cohort",
                )
            if any(f is not None for f in (q, platform, role, status)):
                raise BadInput(
                    "view='daemons' takes no filters — it is the whole "
                    "release daemon cohort, already freshness- and "
                    "membership-gated",
                    next='get {"path": "machine/get", "view": "daemons"} — or drop '
                    "view= to filter refs",
                )
            return self._daemons_view()
        want_status = self._parse_status(status)
        if q is not None and q.strip():
            pairs = self.store.search_refs_lexical(
                q=q.strip(), kind=self.kind, limit=max(page_size, 500)
            )
            refs = [r for r, _rank in pairs]
        else:
            refs = self.store.list_refs(kind=self.kind, limit=5000)

        hbs = self._heartbeat_map()
        now = datetime.now(UTC)
        rows: list[dict[str, Any]] = []
        for ref in refs:
            meta = ref.meta or {}
            if platform is not None and not self._fact_match(
                meta.get("platform"), platform
            ):
                continue
            if role is not None and not self._fact_match(meta.get("role"), role):
                continue
            hb = hbs.get(str(meta.get("host") or ""))
            st = status_of(hb, now=now)
            if want_status is not None and st != want_status:
                continue
            rows.append(
                {
                    "handle": _mh(ref.id),
                    "id": ref.slug or "?",
                    "status": st,
                    "last_seen": (
                        f"{_ts_z(hb.ts)} ({_age_label(hb, now=now)})"
                        if hb is not None
                        else "—"
                    ),
                    "load1": f"{hb.load1:.2f}" if hb and hb.load1 is not None else "—",
                    "temp_c": f"{hb.temp_c:.0f}"
                    if hb and hb.temp_c is not None
                    else "—",
                    "platform": str(meta.get("platform") or "—"),
                    "role": str(meta.get("role") or "—"),
                }
            )

        head_bits = []
        if q is not None and q.strip():
            head_bits.append(f"q={q.strip()!r}")
        if platform is not None:
            head_bits.append(f"platform={platform!r}")
        if role is not None:
            head_bits.append(f"role={role!r}")
        if want_status is not None:
            head_bits.append(f"status={want_status!r}")
        head = " ".join(head_bits) or "all machines"
        lines = [f"# {len(rows)} machine(s) — {head}"]
        if not rows:
            lines.append(
                'none — create {"path": "machine/put", "mode": "sync"} refreshes the '
                "refs from host_heartbeat; "
                'create {"path": "machine/put", "id": "<host>"} adds one'
            )
            return Response(body="\n".join(lines))
        rows = rows[:page_size]
        lines.append(
            render_agent_table(
                rows,
                schema=[
                    "handle",
                    "id",
                    "status",
                    "last_seen",
                    "load1",
                    "temp_c",
                    "platform",
                    "role",
                ],
            )
        )
        return Response(body="\n".join(lines))

    def search_hits(
        self,
        *,
        q: str | None = None,
        page_size: int = 10,
        **_kw: Any,
    ):
        """Cross-kind merge entry point — title/slug lexical leg."""
        return search_hits_slug_refs(
            self.store, kind=self.kind, q=q, page_size=page_size
        )

    def accepted_views(self, *, id: Any = None) -> list[str]:
        return ["daemons", "links", "thermal"]

    def _thermal_view(self) -> Response:
        beats = self.store.recent_heartbeats()
        if not beats:
            return Response(body="# Host temperatures\n\nNo host heartbeats recorded.")
        now = datetime.now(UTC)
        rows = [
            {
                "host": hb.host,
                "temp_c": f"{hb.temp_c:.1f}" if hb.temp_c is not None else "—",
                "status": status_of(hb, now=now),
                "last_seen": f"{_ts_z(hb.ts)} ({_age_label(hb, now=now)})",
            }
            for hb in beats
        ]
        table = render_agent_table(
            rows, schema=["host", "temp_c", "status", "last_seen"]
        )
        return Response(body=f"# Host temperatures\n\n{table}")

    # ── view='daemons' — the release daemon cohort (gr627361) ────────

    def _daemons_view(self) -> Response:
        """Read-only release-attestation evidence: the same live-fleet
        read :mod:`precis.workers.job_types.release_confirm` counts —
        every configured daemon host's heartbeat ``code_sha`` (the
        host row's last-beating process's boot version) and beat time
        beside the installed ``worker_units`` snapshot, so installed
        metadata is never read as the running version. The processes
        column shows per-process sha/freshness
        (``meta.code_sha_by_process``); surviving ``activity``/
        ``boot_ids`` keys are marked persistent, never read as live
        processes (td649547). Ephemeral, container-id and >60-min-stale
        beats are out; live non-attestors (worker-less, or uncovered by
        a published deploy.fleet) show as a note, never counted
        (gr623769)."""
        beats, noncohort = daemon_fleet.live_fleet(self.store)
        ledger = daemon_fleet.deploy_ledger(self.store)
        now = datetime.now(UTC)
        deployed = ledger.get("sha")
        deploying = ledger.get("deploying")
        head = f"# release daemon cohort — {len(beats)} live host(s)"
        if isinstance(deployed, str) and deployed:
            head += f" — deployed {deployed[:12]}"
        elif not ledger:
            head += " — no deploy.fleet ledger"
        if (
            isinstance(deploying, dict)
            and isinstance(deploying.get("sha"), str)
            and deploying["sha"]
        ):
            head += f" (deploying {deploying['sha'][:12]})"
        lines = [head]
        if beats:
            rows = [
                {
                    "machine": slug_for(b.host),
                    "host": b.host,
                    "code_sha": b.code_sha[:12] if b.code_sha else "—",
                    "last_beat": (
                        f"{_ts_z(b.ts)} ({_beat_age(b.ts, now=now)})"
                        if b.ts is not None
                        else "—"
                    ),
                    "installed_units": _units_label(b.worker_units),
                    "processes": _processes_label(b, now=now),
                }
                for b in beats
            ]
            lines.append(
                render_agent_table(
                    rows,
                    schema=[
                        "machine",
                        "host",
                        "code_sha",
                        "last_beat",
                        "installed_units",
                        "processes",
                    ],
                )
            )
            lines.append(
                "code_sha / last_beat are the host row's last-beating "
                "process — per-process boot versions and beat ages are in "
                "the processes column (meta.code_sha_by_process); names "
                "marked 'persistent keys' have no per-process evidence"
            )
        else:
            lines.append(
                "none — no live daemon heartbeat in the last "
                f"{daemon_fleet.FLEET_FRESH_MIN} min from a non-ephemeral, "
                "non-container host running workers or on the "
                "deploy.fleet ledger"
            )
        if noncohort:
            lines.append(
                "note: "
                + ", ".join(f"{h} ({why})" for h, why in noncohort)
                + " — live but not counted (gr623769, td649547)"
            )
        return Response(body="\n".join(lines))

    # ── put ──────────────────────────────────────────────────────────

    def put(
        self,
        *,
        id: str | int | None = None,
        mode: str | None = None,
        hosts: list[str] | str | None = None,
        platform: str | None = None,
        role: str | None = None,
        gpu: str | None = None,
        tags: list[str] | None = None,
        link: str | None = None,
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        if mode == "sync":
            if id is not None:
                raise BadInput(
                    'create {"path": "machine/put", "mode": "sync"} takes no id= — it '
                    "upserts every host in host_heartbeat",
                    next='create {"path": "machine/put", "mode": "sync"} or '
                    'create {"path": "machine/put", "id": "<host>"} for one',
                )
            return self._sync(hosts=hosts)
        if mode is not None:
            raise BadInput(
                f'create {{"path": "machine/put"}} has no mode {mode!r}',
                next="mode='sync' refreshes refs from host_heartbeat; "
                "no mode with id= upserts one ref",
            )
        if id is None:
            raise BadInput(
                'create {"path": "machine/put"} requires id= (a host name) or mode=\'sync\'',
                next='create {"path": "machine/put", "mode": "sync"} — or '
                'create {"path": "machine/put", "id": "<host>", "platform": "<platform>", "role": "<role>", "gpu": "<gpu>"}',
            )
        facts = {"platform": platform, "role": role, "gpu": gpu}
        if link is not None:
            # The endpoint check inside apply_link_ops runs only after
            # the upsert and tags have written — run the create-time
            # half up front so a refused 'represents' leaves nothing
            # behind (gr742966). Every other relation still validates
            # in apply_link_ops against the live ref.
            relation = validate_relation(rel, store=self.store)
            if relation in {"represents", "represented-by"}:
                check_relation_constraints(
                    self.store,
                    relation,
                    None,
                    parse_link_target(
                        canonical_python_target(link, hub=self.hub),
                        store=self.store,
                    ),
                    src_kind=self.kind,
                )
        ref, created = self._upsert_one(host_for(str(id)), facts=facts)
        n_tags = n_links = 0
        proposals: list = []
        if tags:
            n_tags, _ = apply_tag_ops(
                self.store, self.kind, ref.id, tags=tags, untags=None
            )
        if link:
            n_links, _, proposals = apply_link_ops(
                self.store,
                ref.id,
                link=link,
                unlink=None,
                rel=rel,
                hub=getattr(self, "hub", None),
            )
        tail = ""
        if n_tags or n_links:
            tail = f" (+{n_tags} tag(s), +{n_links} link(s))"
        if proposals:
            tail += f" ({len(proposals)} link proposal(s) filed for judge review)"
        return Response(
            body=(
                f"{'created' if created else 'updated'} machine {ref.slug} "
                f"({_mh(ref.id)}){tail} — live state overlays at get time; "
                "mode='sync' refreshes the whole census"
            )
        )

    # ── tag / link ───────────────────────────────────────────────────

    def tag(
        self,
        *,
        id: str | int | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **_kw: Any,
    ) -> Response:
        require_tag_ops(self.kind, add, remove)
        ref = self._resolve_ref(id)
        n_add, n_rem = apply_tag_ops(
            self.store, self.kind, ref.id, tags=add, untags=remove
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.kind,
                ref_label=_mh(ref.id),
                n_links_added=0,
                n_links_removed=0,
                n_tags_added=n_add,
                n_tags_removed=n_rem,
            )
        )

    def link(
        self,
        *,
        id: str | int | None = None,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        **_kw: Any,
    ) -> Response:
        target = require_link_target(self.kind, target)
        validate_link_mode(mode)
        ref = self._resolve_ref(id)
        n_add, n_rem, proposals = apply_link_ops(
            self.store,
            ref.id,
            link=target if mode == "add" else None,
            unlink=target if mode == "remove" else None,
            rel=rel,
            hub=getattr(self, "hub", None),
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.kind,
                ref_label=_mh(ref.id),
                n_links_added=n_add,
                n_links_removed=n_rem,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # ── sync / upsert internals ──────────────────────────────────────

    def _sync(self, *, hosts: list[str] | str | None) -> Response:
        """Upsert one ref per host in ``host_heartbeat`` (+ ``hosts=``)."""
        created = updated = 0
        seen: list[str] = []
        for hb in self.store.recent_heartbeats():
            # A host marked retired (``precis heartbeat --retire`` stamps
            # meta.retired) keeps any existing ref but gains no new one —
            # the fleet census sync should not resurrect a decommissioned
            # machine. Its last-seen state still reads 'stale'.
            if hb.meta.get("retired"):
                continue
            _, was_created = self._upsert_one(
                hb.host,
                facts={
                    "platform": hb.meta.get("platform"),
                    "release": hb.meta.get("release"),
                },
            )
            seen.append(hb.host)
            created += was_created
            updated += not was_created
        extra = [hosts] if isinstance(hosts, str) else list(hosts or [])
        for host in extra:
            host = str(host).strip()
            if not host or host in seen:
                continue
            _, was_created = self._upsert_one(host, facts={})
            created += was_created
            updated += not was_created
        return Response(
            body=(
                f"machine sync: {created} created, {updated} updated "
                f"({len(seen)} host_heartbeat row(s)"
                + (f", +{len(extra)} extra host(s)" if extra else "")
                + ") — live state overlays at get time, never stored"
            )
        )

    def _upsert_one(
        self, host: str, *, facts: dict[str, Any] | None
    ) -> tuple[Ref, bool]:
        """Insert or refresh the ``ma_<host>`` ref + its card chunk.

        ``meta || patch`` merge semantics: keys absent from ``facts``
        keep their stored values, so a sync never clobbers a
        hand-entered ``role``/``gpu``. Returns ``(ref, created)``.
        """
        host = host.strip()
        slug = slug_for(host)
        if not slug:
            raise BadInput(
                f"machine host {host!r} yields no usable slug",
                next='create {"path": "machine/put", "id": "<host>"} — '
                "letters, digits, '.', '_', '-' only",
            )
        meta_patch: dict[str, Any] = {"host": host}
        for k, v in (facts or {}).items():
            if k not in _FACT_KEYS:
                raise BadInput(
                    f"machine meta has no fact {k!r}",
                    next=f"facts are {list(_FACT_KEYS)} — stable facts "
                    "only; load/temperature live in host_heartbeat",
                )
            # ``meta || patch`` can't delete a key — skip Nones so a
            # factless sync never erases a hand-set value.
            if v not in (None, ""):
                meta_patch[k] = v
        existing = self.store.get_ref(kind=self.kind, id=slug)
        base_meta = (existing.meta or {}) if existing is not None else {}
        card = _card_text(host, {**base_meta, **meta_patch})
        # embedding stays NULL — the embed worker's fill_embeddings pass
        # claims it; ingest paths never embed inline (invariants).
        card_block = ChunkInsert(
            ord=-1,
            text=card,
            meta={"chunk_kind": "card_combined"},
        )
        with self.store.tx() as conn:
            if existing is None:
                ref = self.store.insert_ref(
                    kind=self.kind,
                    slug=slug,
                    title=host,
                    meta=meta_patch,
                    conn=conn,
                )
            else:
                ref = self.store.update_ref(
                    existing.id, title=host, meta_patch=meta_patch, conn=conn
                )
            self.store.chunks.insert_chunks(
                ref.id, [card_block], replace=True, conn=conn
            )
        return ref, existing is None

    # ── resolution / render internals ────────────────────────────────

    def _resolve_ref(self, id: str | int | None) -> Ref:
        if id is None:
            raise BadInput(
                "machine id required",
                next='search {"t": "machine"} lists refs; '
                'get {"path": "machine/get", "id": "ma_<host>"} reads one',
            )
        if isinstance(id, int):
            ref = self.store.get_ref(kind=self.kind, id=id)
            if ref is None:
                raise NotFound(
                    f"no machine ref_id {id}",
                    next='search {"t": "machine"} lists refs',
                )
            return ref
        raw = str(id).strip()
        if "~" in raw:
            raise BadInput(
                "machine ops operate at ref level — drop the '~' selector from id=",
                next='get {"path": "machine/get", "id": "ma_<host>"}',
            )
        if raw.startswith("machine:"):
            raw = raw[len("machine:") :]
        parsed = handle_registry.parse(raw)
        if parsed is not None and parsed[0] == self.kind and not parsed[1]:
            return self._resolve_ref(parsed[2])
        if raw.isdigit():
            return self._resolve_ref(int(raw))
        slug = raw if raw.startswith(_SLUG_PREFIX) else slug_for(host_for(raw))
        return resolve_live_slug_ref(
            self.store,
            kind=self.kind,
            id=slug,
            next_hint='search {"t": "machine"} lists refs; '
            'create {"path": "machine/put", "mode": "sync"} creates them',
        )

    def _heartbeat_map(self) -> dict[str, HostHeartbeat]:
        return {hb.host: hb for hb in self.store.recent_heartbeats()}

    def _render_one(self, ref: Ref, hb: HostHeartbeat | None) -> str:
        meta = ref.meta or {}
        host = str(meta.get("host") or host_for(ref.slug or ""))
        now = datetime.now(UTC)
        lines = [f"# {ref.slug} — {host}  ({_mh(ref.id)})"]
        for k in _FACT_KEYS:
            v = meta.get(k)
            if v not in (None, ""):
                lines.append(f"{k}: {v}")
        lines.append("")
        if hb is None:
            lines.append(
                "status: no heartbeat — this host has no host_heartbeat "
                "row; its live state is unknown"
            )
        else:
            lines.append(
                f"status: {status_of(hb, now=now)} — last heartbeat "
                f"{_ts_z(hb.ts)} ({_age_label(hb, now=now)})"
            )
            if hb.load1 is not None or hb.load5 is not None or hb.load15 is not None:
                loads = " / ".join(
                    "—" if v is None else f"{v:.2f}"
                    for v in (hb.load1, hb.load5, hb.load15)
                )
                lines.append(f"load (1/5/15m): {loads}")
            lines.append(
                f"temp_c: {f'{hb.temp_c:.1f}' if hb.temp_c is not None else 'n/a (no sensor)'}"
            )
            # Boot-version evidence (gr627361): code_sha is the serving
            # process's actual boot version; worker_units is installed
            # metadata — never read one as the other.
            code_sha = hb.meta.get("code_sha")
            if code_sha not in (None, ""):
                lines.append(f"code_sha: {code_sha} — the serving boot version")
            wu = hb.meta.get("worker_units")
            units = wu.get("units") if isinstance(wu, dict) else None
            if isinstance(units, dict) and units:
                lines.append(f"worker units (installed): {_units_label(wu)}")
            lines.extend(self._memory_lines(host, hb))
        section = render_links_section(self.store, ref, limit=12)
        if section:
            lines.append(section)
        return "\n".join(lines)

    # ── memory view (gr813107) ───────────────────────────────────────

    def _memory_lines(self, host: str, hb: HostHeartbeat) -> list[str]:
        """Reserve / use-now / peak / live headroom per lane and standing
        service, joined from the beat's ``unit_mem`` + ``container_mem``
        samples and the host-level used/admitted/headroom stamps.

        Every figure is the host's own measurement overlaid at request
        time; a missing sample renders '—', never 0. ``reserve`` is the
        deployed cap (cgroup ``MemoryMax`` / container limit) — the
        memory budget's per-lane reserve as actually applied — and
        headroom is reserve − use; an uncapped row shows no headroom
        rather than a fictional one.
        """
        meta = hb.meta or {}
        raw_units = meta.get("unit_mem")
        raw_containers = meta.get("container_mem")
        unit_mem = raw_units if isinstance(raw_units, dict) else {}
        container_mem = raw_containers if isinstance(raw_containers, list) else []
        total = _num(meta.get("mem_total_mb"))
        used = _num(meta.get("used_mem_mb"))
        pct = _num(meta.get("mem_used_pct"))
        free = _num(meta.get("mem_free_mb"))
        os_reserve = _num(meta.get("mem_reserve_mb"))
        admitted = _num(meta.get("admitted_mem_mb"))
        if (
            total is None
            and used is None
            and pct is None
            and free is None
            and not unit_mem
            and not container_mem
        ):
            return []  # a beat from before the memory sample carries nothing
        head: list[str] = []
        if used is not None and total:
            line = f"{_gib(used)} / {_gib(total)} GiB used"
            if pct is not None:
                line += f" ({pct:.0f}%)"
            head.append(line)
        elif pct is not None:
            head.append(f"{pct:.0f}% used")
        peak_pct = self.store.heartbeat_mem_peak_pct(host, hours=_MEM_PEAK_HOURS)
        if peak_pct is not None:
            if total:
                head.append(f"peak {_gib(total * peak_pct / 100.0)} GiB (14d log)")
            else:
                head.append(f"peak {peak_pct:.0f}% (14d log)")
        if admitted is not None:
            head.append(f"admitted {_gib(admitted)} GiB")
        if free is not None:
            headroom = f"headroom {_gib(free)} GiB"
            if os_reserve is not None:
                headroom += f" (after {_gib(os_reserve)} GiB OS reserve)"
            head.append(headroom)
        lines: list[str] = []
        if head:
            lines.append("memory: " + " — ".join(head))
        rows: list[tuple[float, dict[str, str]]] = []

        def _row(
            name: str,
            kind: str,
            cap: float | None,
            use: float | None,
            peak: float | None,
        ) -> None:
            headroom = cap - use if cap is not None and use is not None else None
            rows.append(
                (
                    use or 0.0,
                    {
                        "name": name,
                        "kind": kind,
                        "reserve_gib": _gib(cap),
                        "used_gib": _gib(use),
                        "peak_gib": _gib(peak),
                        "headroom_gib": _gib(headroom),
                    },
                )
            )

        for unit, entry in unit_mem.items():
            if not isinstance(entry, dict):
                continue
            _row(
                str(unit),
                "unit",
                _num(entry.get("max_mb")),
                _num(entry.get("used_mb")),
                _num(entry.get("peak_mb")),
            )
        for c in container_mem:
            if not isinstance(c, dict):
                continue
            _row(
                str(c.get("name") or "?"),
                "container",
                _num(c.get("limit_mb")),
                _num(c.get("used_mb")),
                None,
            )
        if rows:
            rows.sort(key=lambda r: -r[0])
            lines.append(
                render_agent_table(
                    [row for _, row in rows],
                    schema=[
                        "name",
                        "kind",
                        "reserve_gib",
                        "used_gib",
                        "peak_gib",
                        "headroom_gib",
                    ],
                )
            )
            lines.append(
                "reserve = deployed cap (cgroup MemoryMax / container limit; "
                "'—' = uncapped); used/peak = MemoryCurrent / MemoryPeak since "
                "unit start (docker stats for containers); headroom = reserve − used"
            )
        return lines

    @staticmethod
    def _fact_match(stored: Any, want: str) -> bool:
        """Case-insensitive substring match on a meta fact value."""
        return want.strip().lower() in str(stored or "").lower()

    @staticmethod
    def _parse_status(status: str | None) -> str | None:
        if status is None:
            return None
        norm = status.strip().lower().replace("-", " ").replace("_", " ")
        if norm in ("*", "all", "any"):
            return None
        if norm not in ("live", "stale", "no heartbeat"):
            raise BadInput(
                f"machine status must be live, stale or 'no heartbeat', got {status!r}",
                next='search {"t": "machine", "status": "live"}',
            )
        return norm


__all__ = ["MachineHandler", "host_for", "slug_for", "status_of"]
