"""Barrier trust-gate replay over a pathway's stored trust records.

Read-only diagnostic (gr515871): every input the barrier gate uses is
already stored on the ``pathway`` ref — ``results.trust`` records,
``results.route_steps``, ``results.trust_summary.barrier`` — so the gate
can be *replayed* without new compute and rendered as one row per check
(``view='trust'`` on the pathway kind).

Three seams:

* :func:`route_scope` derives the route's node set from ``route_steps``
  (each step is ``"a->b"``) — the engine never persists ``route_nodes``.
* :func:`replay_barrier_gate` re-derives ``blocked_by`` by
  ``autocatpath.pipeline._trust_summary``'s rule (a ``fail`` at
  ``severity: fatal`` whose ``step`` is a route step or whose ``state`` is
  a route node). Comparing it to the stored set catches a stale or
  hand-edited summary.
* :func:`gate_rows` renders one row per gating check: verdict, an input
  digest, the threshold it was judged against, and how many of its
  records block. A check that emitted no records renders ``not-run``
  with a reason — never ``pass`` (a silent check is not a passing one).

The engine itself is imported lazily and only for ``ENDPOINT_TOL_EV``
(the assumed tolerance when a record predates the ``tol_eV`` stamp,
gr508948): the module imports and tests run on a venv without the
``catalyst`` extra. ``struct_neb_runs.trust`` rows
(``neb-structure-builder.md``) share the record shape, so that item's
``view='neb'`` can render through :func:`gate_rows` too.

Gate parameters are ruling-gated (gr593140, Reto 2026-11-12): the
agent must never change its own gate. The numbers the gate judges
against — the endpoint tolerance, the minimum independent-seed count,
the absurd-magnitude bound, the twin tolerance — resolve from
``trust.gate.*`` :mod:`precis.settings` keys, which carry no env var
and are not agent-settable, so the only write door is the audited CLI
settings path (``precis settings set`` with ``--reason`` and
``--motivating-ref`` naming the human method ruling — the CLI refuses a
ruling-gated write without them, and the web editor refuses the keys
outright). A ruling value must also be a valid limit — finite and
non-negative (:func:`valid_gate_limit`): the write door refuses
NaN/±∞/negative values and a stored one reads as no override, so a
corrupt row can never turn the comparisons into silent passes. A DB row
is a ruling: the trust view renders it labelled ``(ruling)`` against
the stamped/assumed alternatives. An agent that wants the gate changed
files a request through :func:`gate_change_request` — it lands as a
gripe on the human method-ruling route; nothing in the quest tool set
can move a threshold directly.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from psycopg import Connection

#: Gating checks in display order — autocatpath.trust.CHECKS minus
#: ``endpoint_identity`` (an input measurement, not a verdict gate).
#: Copied, not imported: the module must work on a venv without the
#: ``catalyst`` extra, and the check vocabulary is schema-pinned (a new
#: check the engine mints still renders — it appends after this list).
GATE_ORDER: tuple[str, ...] = (
    "endpoint_agreement",
    "detachment",
    "neb_convergence",
    "saddle_verified",
    "multistart",
    "relax_convergence",
    "wrong_binder",
    "clash",
    "reconstruction",
    "layer_intact",
    "fragment_merge",
    "hidden_intermediate",
)


def barrier_assurance(
    rows: Iterable[Mapping[str, Any]],
    *,
    trusted: bool,
    reasons: Iterable[str] = (),
    records: list[dict[str, Any]] | None = None,
    scope: tuple[set[str] | None, set[str]] | None = None,
    engine: str | None = None,
) -> tuple[str, list[str]]:
    """Grade barrier evidence under gr593137's approved assurance policy.

    PASS retains the strict gate. WARN needs affirmative convergence and
    saddle verification; only seed independence, engine age and BEP estimates
    may weaken it. Missing evidence and every other blocking failure fail
    closed. Endpoint splits cannot be waived by lower-basin credit.
    """
    table = list(rows)
    warnings = list(dict.fromkeys(reasons))
    soft = {"seed independence (precis)", "engine staleness (precis)", "bep_estimated"}
    for row in table:
        if row.get("verdict") == "not-run" and row.get("blocking") == 1:
            return "FAIL", [str(row.get("gate")) + ":unverified"]
        if row.get("verdict") == "fail" and row.get("blocking") != "—":
            gate = str(row.get("gate"))
            if gate == "seed independence (precis)" and not str(
                row.get("input")
            ).startswith("1 independent"):
                return "FAIL", [gate + ":unverified"]
            if gate not in soft:
                return "FAIL", [gate]
            warnings.append(gate)
    if warnings:
        for gate in ("neb_convergence", "saddle_verified"):
            if (
                records is not None
                and scope is not None
                and scope[0]
                and any(
                    not any(
                        r.get("step") == step
                        and r.get("check") == gate
                        and r.get("verdict") == "pass"
                        and not is_stale(r, engine)
                        for r in records
                    )
                    for step in scope[0]
                )
            ):
                return "FAIL", [f"{gate}:unverified"]
            if not any(
                r.get("gate") == gate and r.get("verdict") == "pass" for r in table
            ):
                return "FAIL", [f"{gate}:unverified"]
        return "WARN", list(dict.fromkeys(warnings))
    return ("PASS", []) if trusted else ("FAIL", ["strict gate refused"])


#: Fallback when ``autocatpath.trust`` is not importable and no record
#: carries a stamped ``tol_eV`` — the engine constant's long-standing
#: value, rendered labelled ``assumed`` so a reader knows it isn't
#: measured provenance.
_DEFAULT_ENDPOINT_TOL_EV = 0.05

#: The ruling-gated settings keys (gr593140) — the gate parameters an
#: agent must never change itself. Registered in
#: :data:`precis.settings.REGISTRY` without an env var and without
#: ``agent_settable``, so the MCP ``/settings`` door refuses them and
#: the only write path is the audited CLI settings write with a reason
#: naming the human method ruling. A present DB row is a ruling.
_GATE_SETTING_ENDPOINT_TOL = "trust.gate.endpoint_tol_ev"
_GATE_SETTING_MIN_SEEDS = "trust.gate.min_independent_seeds"
_GATE_SETTING_ABSURD_EV = "trust.gate.absurd_barrier_ev"
_GATE_SETTING_TWIN_TOL = "trust.gate.twin_tol_ev"

#: Keys already warned about in :func:`_ruling_float` — one log line per
#: bad ruling, not one per gate read (mirrors ``precis.settings._warned``).
_ruling_warned: set[str] = set()


def valid_gate_limit(value: float) -> bool:
    """Whether ``value`` is a coherent gate limit: finite and non-negative.

    A ``NaN`` tolerance silently passes every record (``delta > NaN`` is
    always false), and ±∞ / a negative limit are never a meaningful ruling
    either — so the write door refuses them and the read side treats a
    stored one as no override. Shared by the CLI write door, the ruling
    read, and the runner's explicit-ruling path (gr593140 review)."""
    return math.isfinite(value) and value >= 0.0


def _ruling_float(key: str) -> float | None:
    """The ruling override stored for ``key``, or ``None`` when no DB row
    exists. Only the ``db`` layer counts — env/compiled defaults are not
    rulings. Best-effort: an unbound store or an unreadable table reads
    as no override, so the compiled gate constants stay authoritative
    offline; an unparsable DB value likewise reads as no override (the
    bad write stands in the audit history for a human to fix). A stored
    value that is not a :func:`valid_gate_limit` (NaN, ±∞, negative —
    the settings resolver coerces ``"nan"``/``"inf"`` strings to floats)
    reads as no override too, with one warning per key: a NaN tolerance
    would turn every comparison into a pass."""
    try:
        from precis import settings as _settings

        value, layer = _settings.resolve(key)
    except Exception:
        return None
    if layer != "db" or not isinstance(value, int | float) or isinstance(value, bool):
        return None
    result = float(value)
    if not valid_gate_limit(result):
        if key not in _ruling_warned:
            _ruling_warned.add(key)
            log.warning(
                "trust gate: ignoring %s ruling %r — a gate limit must be "
                "finite and non-negative; the compiled/stamped value stays "
                "authoritative until a valid ruling replaces it",
                key,
                result,
            )
        return None
    return result


@dataclasses.dataclass(frozen=True)
class GateSettings:
    """The ruling-gated gate parameters and whether each carries an
    active ruling (gr593140) — what the seed gate is judged against and
    what the trust view prints as the threshold's source."""

    min_seeds: int = 2
    min_seeds_ruling: bool = False


def gate_settings(*, store: Any = None) -> GateSettings:
    """Resolve the ruling-gated gate parameters. A
    ``trust.gate.min_independent_seeds`` DB row is honored only at ≥ 2:
    a sub-2 value would vacate the seed gate and is a typo, not a
    ruling — a genuine relaxation comes as a ruling plus a code change.
    ``store`` names the store to read rulings from (the default resolves
    the bound store)."""
    min_seeds = 2
    ruling = False
    try:
        from precis import settings as _settings

        value, layer = _settings.resolve(_GATE_SETTING_MIN_SEEDS, store=store)
    except Exception:
        value, layer = None, "default"
    if (
        layer == "db"
        and isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 2
    ):
        min_seeds, ruling = value, True
    return GateSettings(min_seeds=min_seeds, min_seeds_ruling=ruling)


#: The gate parameters a change request may name (gr593140) — the
#: ``trust.gate.*`` settings keys plus the engine pin, which the
#: pin-bump path moves.
_GATE_CHANGE_PARAMETERS: dict[str, str] = {
    "endpoint_tol_ev": _GATE_SETTING_ENDPOINT_TOL,
    "min_independent_seeds": _GATE_SETTING_MIN_SEEDS,
    "absurd_barrier_ev": _GATE_SETTING_ABSURD_EV,
    "twin_tol_ev": _GATE_SETTING_TWIN_TOL,
    "engine_pin": "deploy/group_vars/all.yml autocatpath_min_version",
}


def gate_change_request(
    parameter: str,
    proposed_value: str,
    *,
    why: str,
    requester: str,
) -> dict[str, Any]:
    """Build the gripe payload that routes a trust-gate change request to
    the human method-ruling path (gr593140 ruling, Reto 2026-11-12: the
    agent must never change its own gate — it MAY file a request, and
    only a human ruling changes the gate).

    The caller files the returned payload with
    ``put(kind='gripe', text=payload['text'], tags=payload['tags'])`` —
    nothing here writes; the request lands on a human's queue with the
    parameter, the proposed value and the evidence. ``parameter`` must
    name one of :data:`_GATE_CHANGE_PARAMETERS`; anything else is a
    ``ValueError`` — a request about a knob that isn't the gate belongs
    in an ordinary gripe.
    """
    param = str(parameter).strip()
    if param not in _GATE_CHANGE_PARAMETERS:
        raise ValueError(
            f"unknown gate parameter {parameter!r} — known: "
            + ", ".join(sorted(_GATE_CHANGE_PARAMETERS))
        )
    reason = str(why).strip()
    if not reason:
        raise ValueError("a gate-change request needs why= — the evidence")
    who = str(requester).strip() or "unknown"
    knob = _GATE_CHANGE_PARAMETERS[param]
    text = (
        f"trust-gate change request: {param} → {proposed_value}\n\n"
        f"Requested by: {who}\n"
        f"Knob it moves: {knob}\n"
        f"Evidence: {reason}\n\n"
        "Per the gr593140 ruling only a human method ruling changes the "
        "gate — the agent cannot move this threshold itself. If approved, "
        "the change lands through the audited settings path "
        "(CLI `precis settings set` with --reason/--motivating-ref naming "
        "this ruling — the CLI refuses a ruling-gated write without them) "
        "or the pin-bump path for engine_pin, and the trust "
        "view will render the new value labelled `(ruling)`."
    )
    return {
        "title": f"trust-gate change request: {param} → {proposed_value}",
        "text": text,
        "tags": ["trust-gate", "gate-change-request"],
    }


#: Strict-engine ruling (Reto 2026-10-25): only records minted under the
#: pathway's own ``autocatpath_version`` count toward the gate — the
#: endpoint basin comparison across engine versions is apples-to-oranges
#: (a bump can shift absolute energies), and cross-version pooling is out
#: everywhere. A record's engine is read from ``engine`` /
#: ``autocatpath_version`` when the writer stamped one; an unstamped
#: record counts as current (its provenance is unprovable — never
#: fabricate staleness). Stale records never gate; they render
#: ``stale, rerun on current`` instead.
#:
#: Seed independence (gr517804, R6/R7 ruling 2026-10-25): a neb-tier
#: barrier needs ≥2 DISTINCT same-version seeds in the UNION pooled
#: across the run and its ready siblings — one seed leaves
#: ``endpoint_agreement`` silent and the stored summary reads available
#: anyway (the pw336193 vacuous pass). Siblings share ``candidate_ref``
#: + engine + tier + the IS-geometry stamp + the same route/config
#: (:func:`sibling_key`); a sibling that never completed
#: (``meta.status`` other than ``ready``) contributes nothing, and a
#: reused seed counts once — ordering and overlap no longer matter, so
#: pw512178/pw513347 both running seeds 0,1 pool to a 2-seed union.
#: An unknowable seed set — no record ``seed`` fields and no declared
#: ``results.seeds`` — is NOT trusted: the gate emits ``seeds:unknown``,
#: or ``seeds:<n>-independent`` on a shortfall, alongside the record ids.
#:
#: Union agreement (round-2 review R1): counting pooled seeds is not
#: enough — endpoint agreement must be REPLAYED over the union, or a
#: 1-seed run plus a 1-seed sibling passes two vacuous checks and
#: harvests trusted with no comparison ever run.
#: :func:`sibling_evidence` returns the ready siblings' pooled seeds AND
#: their current-engine ``endpoint_identity`` records, and
#: :func:`endpoint_union_blocker` replays the per-state energy spread
#: across the merged seed set against the recorded ``tol_eV`` — fail
#: closed as ``endpoint:union-not-run`` when the union reached ≥2 only
#: via pooling and no cross-seed pair exists, ``endpoint:union-disagree``
#: when it disagrees. Harvest, ``view='trust'`` and the drylist share
#: the one helper.
#:
#: Per-minimum judging (gr593139, Reto 2026-11-11): seeds whose relaxed
#: endpoints differ in GEOMETRY — a different fingerprint — are SEPARATE
#: minima, not a disagreement: each is its own basin entry (``m0`` =
#: the lowest-energy minimum — energy is the tie-break only), a barrier
#: rides the basin minimum, and agreement is judged only among seeds
#: sharing one. :func:`endpoint_minima` clusters ``endpoint_identity``
#: records per seed's lowest-energy landing; :func:`distinct_minimum`
#: names a record whose seed provably sits in a non-basin minimum, and
#: :func:`distinct_minimum_demotes` adds the agreement half — the seed's
#: own minimum must also AGREE within ``tol_eV``, judged against that
#: minimum's own reference (:func:`minimum_landing`). A non-basin minimum
#: whose seeds span more than tol is a real disagreement, not a basin
#: split: it keeps gating. ``replay_barrier_gate`` demotes only the
#: agreeing distinct minima out of the blocked set,
#: ``endpoint_union_blocker`` spreads energies only within a shared
#: minimum, and the endpoint table reports "N minima found" where the
#: old view reported "split". An unfingerprinted record can't prove a
#: distinct minimum and fails closed exactly as before.


def record_engine(rec: dict[str, Any]) -> str | None:
    """The engine version a record was minted under — ``engine_version``,
    ``engine`` or ``autocatpath_version``, whichever the writer stamped; ``None`` when
    unstamped (every record predating a stamp)."""
    for key in ("engine_version", "engine", "autocatpath_version"):
        v = rec.get(key)
        if isinstance(v, str) and v:
            return v
    return None


def kinetics_engine_version(meta: Mapping[str, Any]) -> str | None:
    """The kinetics solve's engine, falling back to the original run stamp.

    Recomputing kinetics does not refresh barrier/seed/network evidence;
    those readers must keep using the pathway's ``autocatpath_version``.
    """
    results = meta.get("results")
    v2 = results.get("kinetics_v2") if isinstance(results, Mapping) else None
    version = v2.get("engine_version") if isinstance(v2, Mapping) else None
    if isinstance(version, str) and version:
        return version
    version = meta.get("autocatpath_version")
    return version if isinstance(version, str) and version else None


def engine_version_stale(reported: Any, floor: Any) -> bool:
    """Whether evidence minted on ``reported`` reads stale against the
    fleet's current ``floor`` (the env override or dist pin — gr518351
    ruling, 2026-10-26):

    * Both parse as versions (``packaging.version``) → ordering decides:
      ``reported < floor`` is stale, **newer is not** — a fleet running
      ahead of the pin keeps its verdicts.
    * Either is unparseable (an env override used as a re-key token, not
      a version — or a missing stamp) → exact equality, the pre-ruling
      behaviour, so a re-key still re-mints.

    This is the one comparison restale ranking
    (:func:`precis.quest.frontier.apply_network_demotion`), the harvest
    seed gate and ``view='trust'`` share — they must answer
    ``engine:stale`` identically."""
    from packaging.version import InvalidVersion, Version

    try:
        return Version(str(reported)) < Version(str(floor))
    except InvalidVersion:
        return str(reported) != str(floor)


def is_stale(rec: dict[str, Any], current_engine: str | None) -> bool:
    """``True`` when the record carries an engine stamp that differs from
    the pathway's current engine — it does not count toward the gate."""
    if not current_engine:
        return False
    engine = record_engine(rec)
    return engine is not None and engine != current_engine


def run_seeds(
    records: list[dict[str, Any]],
    *,
    engine: str | None = None,
    declared: Any = None,
) -> set[int] | None:
    """The distinct seed ints the run actually sampled at ``engine``:
    non-stale record seeds (a seed is only as real as its records). The
    declared ``results.seeds`` list counts only when NO record carries a
    seed field at all (pre-stamp / record-poor runs) — seeded records that
    are all stale mean the run sampled nothing at this engine, so the set
    is empty rather than the stale-claimed list (gr517804 R6). ``None``
    when neither source exists — unknowable, never guess."""
    seeded = [
        r
        for r in records
        if isinstance(r.get("seed"), int) and not isinstance(r.get("seed"), bool)
    ]
    if not seeded:
        if isinstance(declared, list):
            return {
                int(s)
                for s in declared
                if isinstance(s, int) and not isinstance(s, bool)
            }
        return None
    return {int(r["seed"]) for r in seeded if not is_stale(r, engine)}


def seed_execution_note(meta: dict[str, Any] | None) -> str:
    """Render launch provenance without treating it as independence evidence.

    Missing historical fields remain unknown: result/trust seeds describe
    usable evidence, not every child that started (including failed ones).
    Compare sets because launch order and repeated models do not change
    which requested seeds ran.
    """
    meta = meta or {}

    def seeds(key: str) -> list[int] | None:
        value = meta.get(key)
        if isinstance(value, list) and all(type(s) is int for s in value):
            return value
        return None

    requested = seeds("requested_seeds")
    executed = seeds("executed_seeds")

    def show(value: list[int] | None) -> str:
        return "unknown" if value is None else json.dumps(value, separators=(",", ":"))

    note = f"(requested {show(requested)}, executed {show(executed)})"
    if (
        requested is not None
        and executed is not None
        and set(requested) != set(executed)
    ):
        note += "; dispatch dropped or substituted seeds"
    return note


def seed_blocker(
    records: list[dict[str, Any]],
    *,
    engine: str | None = None,
    declared: Any = None,
    pooled: Iterable[int] = (),
    tier: str = "neb",
    settings: GateSettings | None = None,
) -> str | None:
    """The synthetic blocker id for the seed-independence gate
    (gr517804 R6/R7): ``None`` when ≥ ``settings.min_seeds`` (default 2)
    distinct same-version seeds ran across the run plus its ready
    siblings (``pooled`` — union semantics, a reused seed counts once)
    or when the rule doesn't apply (it is neb-tier only);
    ``"seeds:unknown"`` when the run's own seed set is unknowable (no
    record ``seed`` fields and no declared list — unprovable is
    untrusted); otherwise ``"seeds:<n>-independent"`` with ``n`` the
    union size."""
    if tier != "neb":
        return None
    min_seeds = 2 if settings is None else settings.min_seeds
    run = run_seeds(records, engine=engine, declared=declared)
    if run is None:
        return "seeds:unknown"
    n = len(run | {int(s) for s in pooled})
    if n >= min_seeds:
        return None
    return f"seeds:{n}-independent"


def seed_row(
    records: list[dict[str, Any]],
    *,
    engine: str | None = None,
    declared: Any = None,
    pooled: Iterable[int] = (),
    tier: str = "neb",
    lookup_failed: bool = False,
    settings: GateSettings | None = None,
) -> dict[str, Any]:
    """The gate-table row for the seed-independence rule — a precis-side
    gate like the absurd/twin rows: it renders for every pathway, counts
    ``blocking`` when it fails, and fails closed on an unknowable seed
    set (R7) — ``not-run`` only for a non-neb tier or a sibling-lookup
    failure, which must never read as a pass."""
    pooled_set = {int(s) for s in pooled}
    run = run_seeds(records, engine=engine, declared=declared)
    extra = pooled_set - (run or set())
    note = (
        f"; s{', s'.join(str(s) for s in sorted(extra))} pooled from ready sibling runs"
        if extra
        else ""
    )
    gate_settings = settings or GateSettings()
    min_seeds = gate_settings.min_seeds
    n = len((run or set()) | pooled_set)
    if tier != "neb":
        verdict, input_ = "not-run", f"rule is neb-tier only (tier={tier})"
        blocking: int | str = 0
    elif lookup_failed:
        verdict, input_, blocking = (
            "not-run",
            "sibling lookup failed — pooled seeds unprovable; retry the view",
            1,
        )
    elif run is None:
        verdict, input_, blocking = (
            "fail",
            "seed set unknowable (no record seed fields, no declared seeds)",
            1,
        )
    elif n >= min_seeds:
        verdict, input_, blocking = "pass", f"{n} independent seeds{note}", 0
    else:
        verdict, input_, blocking = (
            "fail",
            f"{n} independent (needs ≥ {min_seeds}){note}",
            1,
        )
    ruling = " (ruling)" if gate_settings.min_seeds_ruling else ""
    return {
        "gate": "seed independence (precis)",
        "verdict": verdict,
        "input": input_,
        "threshold": (
            f"≥ {min_seeds} distinct seeds, same engine (sibling union){ruling}"
        ),
        "blocking": blocking,
    }


def _geometry_id(meta: dict[str, Any]) -> str | None:
    """The same-geometry half of the sibling key: the exported slab's sha
    (``validation_manifest.inputs.slab_extxyz_sha256`` — the injected
    initial-structure geometry) when the manifest carried it; else the
    ``structure_refs`` value set, which is geometry-content-addressed
    (the whole-map compare is stricter than IS-only but is the only
    stored identity older pathways carry). ``None`` → the pathway can't
    prove its geometry and pools with itself only."""
    vm = meta.get("validation_manifest")
    inputs = vm.get("inputs") if isinstance(vm, dict) else None
    sha = inputs.get("slab_extxyz_sha256") if isinstance(inputs, dict) else None
    if isinstance(sha, str) and sha:
        return f"slab:{sha}"
    refs = meta.get("structure_refs")
    if isinstance(refs, dict):
        ids = sorted({str(v) for v in refs.values() if v is not None})
        if ids:
            return "refs:" + ",".join(ids)
    return None


def _reaction_id(meta: dict[str, Any]) -> str | None:
    """The same-route/config half of the sibling key: ``meta.reaction_key``
    (the dispatch stamp of the canonical spec — see
    ``compute._autocatpath_reaction_key``) wins; a pre-stamp pathway falls
    back to a hash of its stored normalized ``meta.config``. ``None`` → no
    provable route identity."""
    rk = meta.get("reaction_key")
    if isinstance(rk, str) and rk:
        return f"rk:{rk}"
    config = meta.get("config")
    if isinstance(config, dict) and config:
        return (
            "cfg:"
            + hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        )
    return None


def sibling_key(meta: dict[str, Any]) -> tuple[str, str, str, str, str] | None:
    """``(candidate_ref, engine, tier, geometry, reaction)`` — what two
    pathways must share to pool seeds into the union (gr517804 R6). One
    function shared by the harvest, the view and the drylist. ``None``
    when any half can't be proven from stored meta — empty
    ``candidate_ref``/engine, no geometry stamp, no route identity — so
    the pathway pools with itself only rather than misgrouping."""
    cand = meta.get("candidate_ref")
    engine = meta.get("autocatpath_version")
    if cand in (None, "") or not isinstance(engine, str) or not engine:
        return None
    geom = _geometry_id(meta)
    rxn = _reaction_id(meta)
    if geom is None or rxn is None:
        return None
    from precis.quest.compute import _pathway_tier

    return (str(cand), engine, _pathway_tier(meta), geom, rxn)


def _sibling_metas(
    store: Any,
    *,
    meta: dict[str, Any],
    exclude_ref_id: int | None = None,
    conn: Connection | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """``(engine, ready same-key sibling metas)`` — the one store scan
    behind :func:`sibling_seeds` and :func:`sibling_evidence`. The query
    narrows by ``candidate_ref`` + engine and the full
    :func:`sibling_key` is re-checked per fetched meta (tier, geometry,
    route); a sibling that never completed is dropped here.
    ``("", [])`` when this pathway's own key can't be formed."""
    key = sibling_key(meta)
    if key is None:
        return "", []
    cand, engine = key[0], key[1]
    with nullcontext(conn) if conn is not None else store.pool.connection() as c:
        rows = c.execute(
            "SELECT ref_id FROM refs WHERE kind = 'pathway' "
            "AND retired_at IS NULL AND meta->>'candidate_ref' = %s "
            "AND meta->>'autocatpath_version' = %s",
            (cand, engine),
        ).fetchall()
    ids = {int(r[0]) for r in rows}
    if exclude_ref_id is not None:
        ids.discard(int(exclude_ref_id))
    if not ids:
        return engine, []
    metas: list[dict[str, Any]] = []
    refs = (
        store.fetch_refs_by_ids(ids)
        if conn is None
        else store.fetch_refs_by_ids(ids, conn=conn)
    )
    for ref in refs.values():
        smeta = ref.meta if isinstance(ref.meta, dict) else {}
        if smeta.get("status") != "ready" or sibling_key(smeta) != key:
            continue
        metas.append(smeta)
    return engine, metas


def _pool_evidence(
    engine: str, metas: Iterable[dict[str, Any]]
) -> tuple[set[int], list[dict[str, Any]]]:
    """The union material a list of ready same-key sibling metas
    contributes — the per-sibling loop shared by :func:`sibling_evidence`
    and :func:`sibling_evidence_batch`."""
    seeds: set[int] = set()
    identity: list[dict[str, Any]] = []
    for smeta in metas:
        sresults = smeta.get("results")
        sresults = sresults if isinstance(sresults, dict) else {}
        srecs = [r for r in sresults.get("trust") or [] if isinstance(r, dict)]
        run = run_seeds(srecs, engine=engine, declared=sresults.get("seeds"))
        if not run:
            continue
        seeds |= run
        identity += [
            r
            for r in srecs
            if r.get("check") == "endpoint_identity"
            and r.get("seed") in run
            and not is_stale(r, engine)
        ]
    return seeds, identity


def sibling_evidence(
    store: Any,
    *,
    meta: dict[str, Any],
    exclude_ref_id: int | None = None,
    conn: Connection | None = None,
) -> tuple[set[int], list[dict[str, Any]]]:
    """The union material this pathway's READY same-key siblings
    contribute (gr517804 R6 + round-2 R1): ``(pooled seeds, pooled
    endpoint_identity records)``. Each returned record carries a ``seed``
    the sibling actually ran (:func:`run_seeds` rules apply per sibling)
    and is non-stale at the shared engine — the material
    :func:`endpoint_union_blocker` replays agreement over. ``(set(),
    [])`` when this pathway's key can't be formed."""
    engine, metas = _sibling_metas(
        store, meta=meta, exclude_ref_id=exclude_ref_id, conn=conn
    )
    return _pool_evidence(engine, metas)


def sibling_evidence_batch(
    store: Any,
    *,
    metas: Mapping[int, dict[str, Any]],
) -> dict[int, tuple[set[int], list[dict[str, Any]]]]:
    """Batched :func:`sibling_evidence` over many pathways — ONE store scan
    for the whole caller, where the per-pathway function would scan once
    per pathway (gr592278: ``view='compare'`` replays the seed gate for
    every compared row). ``metas`` maps pathway ref_id → its meta; the
    result carries every input ref_id — a pathway whose
    :func:`sibling_key` can't be formed pools with itself only, the batch
    equivalent of :func:`sibling_evidence`'s ``(set(), [])``. Sibling
    semantics are unchanged: ready, full key match, non-stale records."""
    keyed: dict[tuple[str, str, str, str, str], list[int]] = {}
    for ref_id, meta in metas.items():
        key = sibling_key(meta)
        if key is not None:
            keyed.setdefault(key, []).append(int(ref_id))
    empty: tuple[set[int], list[dict[str, Any]]] = (set(), [])
    out: dict[int, tuple[set[int], list[dict[str, Any]]]] = {
        int(r): empty for r in metas
    }
    if not keyed:
        return out
    cand_refs = sorted({key[0] for key in keyed})
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'pathway' "
            "AND retired_at IS NULL "
            "AND meta->>'candidate_ref' = ANY(%s)",
            (cand_refs,),
        ).fetchall()
    buckets: dict[tuple[str, str, str, str, str], dict[int, dict[str, Any]]] = {}
    for row in rows:
        smeta = row[1] if isinstance(row[1], dict) else {}
        key = sibling_key(smeta)
        if key is None or key not in keyed:
            continue
        buckets.setdefault(key, {})[int(row[0])] = smeta
    for key, ref_ids in keyed.items():
        members = buckets.get(key, {})
        for ref_id in ref_ids:
            sibs = [
                smeta
                for sid, smeta in members.items()
                if sid != ref_id and smeta.get("status") == "ready"
            ]
            out[ref_id] = _pool_evidence(key[1], sibs)
    return out


def sibling_seeds(
    store: Any,
    *,
    meta: dict[str, Any],
    exclude_ref_id: int | None = None,
) -> set[int]:
    """The distinct same-engine seeds this pathway's READY siblings
    already ran — the pool the seed-independence gate unions with the
    run's own seeds (gr517804 R6). Siblings share :func:`sibling_key`; a
    sibling that never completed (``meta.status`` other than ``ready``)
    contributes nothing, as does one whose seed evidence is unknowable or
    stale (:func:`run_seeds` rules apply per sibling). Union semantics
    make ordering irrelevant — the earlier/later ``ref_id`` claim model
    is gone. ``set()`` when this pathway's own key can't be formed."""
    return sibling_evidence(store, meta=meta, exclude_ref_id=exclude_ref_id)[0]


def _landing_seed(key: Any) -> int:
    return key[0] if isinstance(key, tuple) else key


def _landing_key(rec: Mapping[str, Any]) -> Any:
    seed = rec.get("seed")
    return (seed, rec["step"]) if rec.get("step") else seed


def endpoint_minima(
    records: Iterable[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    engine: str | None = None,
    union: Iterable[int] | None = None,
    model: Any = None,
) -> dict[Any, dict[Any, dict[Any, float]]]:
    """Cluster each route state's endpoint minima by geometry fingerprint
    (gr593139 ruling): ``{state: {fingerprint: {(seed, step): e_eV}}}``.
    Legacy records without a step retain their integer seed key.

    Each (seed, step) retains its own endpoint landing; only duplicate
    records for that same landing use the lowest energy. Fingerprints decide minima;
    energy only picks the reference basin. ``union`` restricts to pooled
    seed ints (the sibling-union replay); ``model`` restricts to one
    model's records — the engine groups ``(model, state)``, so the
    demotion in :func:`replay_barrier_gate` and the mint pass cluster
    per model, while ``None`` pools every model for the union replay
    and the display table. Unfingerprinted evidence shares one ``None``
    bucket — no geometry difference is provable there.
    """
    allowed = None if union is None else {int(s) for s in union}
    picks: dict[Any, dict[Any, tuple[Any, float]]] = {}
    for r in records:
        if r.get("check") != "endpoint_identity" or not _on_route(r, scope):
            continue
        if model is not None and r.get("model") != model:
            continue
        state = r.get("state")
        if not state or is_stale(r, engine):
            continue
        seed = r.get("seed")
        if not isinstance(seed, int) or isinstance(seed, bool):
            continue
        if allowed is not None and seed not in allowed:
            continue
        ev = r.get("evidence")
        if not isinstance(ev, dict):
            continue
        e = ev.get("e_eV")
        if not isinstance(e, int | float) or isinstance(e, bool):
            continue
        fp = ev.get("fingerprint")
        landing = (seed, r["step"]) if r.get("step") else seed
        cur = picks.setdefault(state, {}).get(landing)
        if cur is None or float(e) < cur[1]:
            picks[state][landing] = (fp, float(e))
    out: dict[Any, dict[Any, dict[Any, float]]] = {}
    for state, per_seed in picks.items():
        for seed, (fp, e) in per_seed.items():
            out.setdefault(state, {}).setdefault(fp, {})[seed] = e
    return out


def minimum_basin_fp(groups: dict[Any, dict[Any, float]]) -> Any:
    """The fingerprint holding a state's lowest-energy minimum — the
    reference basin; energy is the tie-break only (gr593139)."""
    return min(groups, key=lambda fp: min(groups[fp].values()), default=None)


def distinct_minimum(
    rec: dict[str, Any], minima: dict[Any, dict[Any, dict[Any, float]]]
) -> bool:
    """Whether the record's ``(state, seed)`` provably lands in a
    NON-basin minimum: the seed's own minimum's fingerprint differs from
    the state's lowest basin's. Both must resolve to real fingerprints —
    an unprovable geometry difference fails closed.

    Geometry only. The DEMOTION half additionally requires the minimum's
    own members to agree within tol — :func:`distinct_minimum_demotes`."""
    groups = minima.get(rec.get("state"))
    if not groups or len(groups) < 2:
        return False
    basin = minimum_basin_fp(groups)
    landing = minimum_landing(rec, minima)
    fp = landing[0] if landing is not None else None
    return fp is not None and basin is not None and fp != basin


def minimum_landing(
    rec: dict[str, Any], minima: dict[Any, dict[Any, dict[Any, float]]]
) -> tuple[Any, float] | None:
    """``(fingerprint, within-minimum delta in eV)`` for the record's
    ``(state, seed)`` — the seed's landing energy minus its OWN minimum's
    lowest landing, the reference per-minimum agreement is judged against
    (gr593139). ``None`` when no fingerprinted group holds the seed —
    unfingerprinted members share one unprovable bucket and name no
    minimum."""
    groups = minima.get(rec.get("state"))
    if not groups:
        return None
    candidates = [
        (energy, fp, min(members.values()))
        for fp, members in groups.items()
        for key, energy in members.items()
        if fp is not None
        and (
            key == _landing_key(rec)
            if rec.get("step")
            else _landing_seed(key) == rec.get("seed")
        )
    ]
    if not candidates:
        return None
    energy, fp, baseline = min(candidates, key=lambda item: item[0])
    return fp, energy - baseline


def distinct_minimum_demotes(
    rec: dict[str, Any],
    minima: dict[Any, dict[Any, dict[Any, float]]],
    tol_eV: float,
) -> bool:
    """Whether an ``endpoint_agreement`` fail demotes under gr593139:
    the seed provably sits in a non-basin minimum (:func:`distinct_minimum`)
    whose own members agree — the seed's within-minimum delta is at most
    ``tol_eV``. A non-basin minimum whose seeds span more than tol is a
    real within-minimum disagreement (seeds at −9.0 and −8.8 eV sharing
    one fingerprint hide a 200 meV failure when a −10 eV basin exists):
    it keeps gating. An unprovable landing fails closed."""
    if not distinct_minimum(rec, minima):
        return False
    landing = minimum_landing(rec, minima)
    return landing is not None and landing[1] <= tol_eV


def minimum_ordinals(records: Iterable[dict[str, Any]]) -> dict[Any, str]:
    """fingerprint → ``m<k>`` labels for ONE state's identity records:
    each fingerprint's lowest seen energy orders the minima, so ``m0``
    is the basin (energy is the tie-break only, gr593139)."""
    e: dict[Any, float] = {}
    for r in records:
        ev = r.get("evidence")
        if not isinstance(ev, dict):
            continue
        v = ev.get("e_eV")
        if not isinstance(v, int | float) or isinstance(v, bool):
            continue
        fp = ev.get("fingerprint")
        e[fp] = min(e.get(fp, float("inf")), float(v))
    return {fp: f"m{i}" for i, fp in enumerate(sorted(e, key=lambda fp: e[fp]))}


def _minima_note(minima: dict[Any, dict[Any, dict[Any, float]]]) -> str:
    """``"; N minima found on <states>"`` for states where seeds landed
    in more than one fingerprint — the ruling's reporting phrase."""
    multi = {str(st): len(gs) for st, gs in minima.items() if len(gs) > 1}
    if not multi:
        return ""
    return f"; {sum(multi.values())} minima found on {', '.join(sorted(multi))}"


def endpoint_union_blocker(
    records: list[dict[str, Any]],
    sibling_identity: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    run: set[int] | None,
    union: set[int],
    engine: str | None = None,
    tol_eV: float,
) -> tuple[str | None, str]:
    """Replay endpoint agreement over the sibling union (gr517804
    round-2 R1): counting pooled seeds is not enough — the merged
    ``endpoint_identity`` evidence must show the union's seeds agreeing
    on each route state.

    Reads the pathway's own trust ``records`` plus ``sibling_identity``
    (:func:`sibling_evidence`'s second half, or the drylist's equivalent
    column), clusters the on-route ``endpoint_identity`` records into
    minima by fingerprint (:func:`endpoint_minima`, gr593139), and
    spreads ``e_eV`` only among seeds sharing ONE minimum — a seed in a
    distinct minimum is landscape information, not a disagreement.
    Returns ``(blocker, input-text)``:

    * ``endpoint:union-disagree`` — seeds sharing a minimum span wider
      than ``tol_eV`` (names the worst state and its delta);
    * ``endpoint:union-not-run`` — the union reached ≥2 only via pooling
      (``run`` shorter than 2) and some route state has no minimum
      holding a cross-seed pair, so agreement is unprovable — the
      vacuous-pass shape one level up;
    * ``None`` — every shared minimum agrees (or the run stands on ≥2
      own seeds, where the engine's own agreement governs); multi-minima
      states append "N minima found".
    """
    minima = endpoint_minima(
        [*records, *sibling_identity], scope, engine=engine, union=union
    )
    worst: tuple[float, Any] | None = None
    thin: list[str] = []
    for state, groups in minima.items():
        covered = False
        for per_seed in groups.values():
            if len({_landing_seed(k) for k in per_seed}) < 2:
                continue
            covered = True
            es = list(per_seed.values())
            delta = max(es) - min(es)
            if delta > tol_eV and (worst is None or delta > worst[0]):
                worst = (delta, state)
        if not covered:
            thin.append(str(state))
    thin.sort()
    if worst is not None:
        delta, state = worst
        return (
            "endpoint:union-disagree",
            f"union replay: {state} endpoints {delta * 1000:g} meV apart "
            f"across seeds in one minimum (tol {tol_eV:g} eV){_minima_note(minima)}",
        )
    if (run is None or len(run) < 2) and (thin or not minima):
        missing = (
            f"no cross-seed pair on {', '.join(thin)}"
            if thin
            else "no endpoint_identity records"
        )
        return (
            "endpoint:union-not-run",
            f"union replay: {missing} — pooled-seed agreement "
            f"unprovable{_minima_note(minima)}",
        )
    n_states = sum(
        1
        for groups in minima.values()
        if any(
            len({_landing_seed(k) for k in per_seed}) >= 2
            for per_seed in groups.values()
        )
    )
    return (
        None,
        f"union replay: {n_states} route states agree across "
        f"{len(union)} pooled seeds (tol {tol_eV:g} eV){_minima_note(minima)}",
    )


@dataclasses.dataclass(frozen=True)
class Thresholds:
    """The numbers each gate was judged against."""

    endpoint_tol_ev: float
    endpoint_tol_stamped: bool
    absurd_ev: float
    twin_tol_ev: float
    energy_thresh_ev: float | None
    #: Which tolerance the endpoint number came from — ``stamped`` (a
    #: record's ``tol_eV``), ``ruling`` (a ``trust.gate.*`` DB row) or
    #: ``assumed`` (the engine constant / baked 0.05 default, no stamp).
    #: Empty only for a hand-built Thresholds; readers fall back to
    #: ``endpoint_tol_stamped``.
    endpoint_tol_source: str = ""
    #: Names of the parameters carrying an active ruling override
    #: (``endpoint_tol_ev``, ``min_seeds``, ``absurd_ev``,
    #: ``twin_tol_ev``) — the trust view prints ``(ruling)`` on those
    #: rows (gr593140).
    ruling_params: tuple[str, ...] = ()


def ruled_endpoint_tol_ev() -> float | None:
    """Return the approved endpoint tolerance, if a valid ruling exists."""
    return _ruling_float(_GATE_SETTING_ENDPOINT_TOL)


def endpoint_tol_ev() -> float:
    """The endpoint-agreement tolerance, lazily; a ruling override wins
    over the engine constant, which wins over the baked-in default when
    autocatpath is absent."""
    ruling = ruled_endpoint_tol_ev()
    if ruling is not None:
        return ruling
    try:
        from autocatpath.trust import ENDPOINT_TOL_EV
    except Exception:  # no catalyst extra, or an engine too old to carry it
        return _DEFAULT_ENDPOINT_TOL_EV
    return float(ENDPOINT_TOL_EV)


def _endpoint_tol_ev(records: Iterable[dict[str, Any]]) -> float:
    """The tolerance endpoint agreement was judged against: the first
    stamped ``tol_eV`` on an ``endpoint_agreement`` record (it is what
    the run was actually judged against), else the engine constant —
    the value the per-minimum replays share with ``thresholds_from``."""
    for r in records:
        if r.get("check") != "endpoint_agreement":
            continue
        ev = r.get("evidence")
        tol = ev.get("tol_eV") if isinstance(ev, dict) else None
        if isinstance(tol, int | float) and not isinstance(tol, bool):
            return float(tol)
    return endpoint_tol_ev()


def _endpoint_tol_source(records: Iterable[dict[str, Any]], stamped: bool) -> str:
    """The provenance label for the endpoint tolerance the rows render:
    ``stamped`` > ``ruling`` > ``assumed`` — the trust view never prints
    a bare number without saying which tier supplied it (gr593140).
    ``assumed`` covers both the engine constant and the baked default,
    the pre-gr593140 meaning of an unstamped tolerance."""
    if stamped:
        return "stamped"
    if _ruling_float(_GATE_SETTING_ENDPOINT_TOL) is not None:
        return "ruling"
    return "assumed"


def thresholds_from(
    records: list[dict[str, Any]],
    config: dict[str, Any] | None,
) -> Thresholds:
    """Resolve display thresholds: the ``tol_eV`` stamped on an
    ``endpoint_agreement`` record wins (it is what the run was actually
    judged against); otherwise a ruling override, otherwise the engine
    constant, flagged assumed. Ruling overrides for the absurd-magnitude
    and twin tolerances fold in the same way; every ruled parameter is
    named in ``ruling_params`` so the view can print its source."""
    stamped = any(
        isinstance(ev := r.get("evidence"), dict)
        and isinstance(ev.get("tol_eV"), int | float)
        and not isinstance(ev.get("tol_eV"), bool)
        for r in records
        if r.get("check") == "endpoint_agreement"
    )
    from precis.quest.compute import _TWIN_BARRIER_TOL_EV
    from precis.quest.frontier import _BARRIER_ABSURD_EV

    ruling_params: list[str] = []
    ruling_tol = _ruling_float(_GATE_SETTING_ENDPOINT_TOL)
    if ruling_tol is not None and not stamped:
        ruling_params.append("endpoint_tol_ev")
    ruling_absurd = _ruling_float(_GATE_SETTING_ABSURD_EV)
    if ruling_absurd is not None:
        ruling_params.append("absurd_ev")
    ruling_twin = _ruling_float(_GATE_SETTING_TWIN_TOL)
    if ruling_twin is not None:
        ruling_params.append("twin_tol_ev")
    gs = gate_settings()
    if gs.min_seeds_ruling:
        ruling_params.append("min_seeds")

    search = (config or {}).get("search") or {}
    thresh = search.get("energy_thresh")
    return Thresholds(
        endpoint_tol_ev=_endpoint_tol_ev(records),
        endpoint_tol_stamped=stamped,
        absurd_ev=(
            ruling_absurd if ruling_absurd is not None else float(_BARRIER_ABSURD_EV)
        ),
        twin_tol_ev=(
            ruling_twin if ruling_twin is not None else float(_TWIN_BARRIER_TOL_EV)
        ),
        energy_thresh_ev=(
            float(thresh)
            if isinstance(thresh, int | float) and not isinstance(thresh, bool)
            else None
        ),
        endpoint_tol_source=_endpoint_tol_source(records, stamped),
        ruling_params=tuple(ruling_params),
    )


def route_scope(
    results: dict[str, Any],
) -> tuple[set[str] | None, set[str]]:
    """``(route_steps, route_nodes)`` — the node set derived from each
    ``"a->b"`` route step (the engine derives it the same way and never
    stores it).

    ``route_steps`` is ``None`` when the results payload doesn't carry the
    key at all (older engine): callers then treat every fatal fail as
    on-route — the same convention ``_trust_context`` documents for the
    warnings view.
    """
    raw = results.get("route_steps")
    if not isinstance(raw, list):
        return None, set()
    steps = {str(s) for s in raw if isinstance(s, str)}
    nodes: set[str] = set()
    for s in steps:
        a, sep, b = s.partition("->")
        if sep:
            nodes.update((a, b))
    return steps, nodes


def _on_route(
    rec: dict[str, Any],
    scope: tuple[set[str] | None, set[str]],
) -> bool:
    """``_trust_summary``'s membership rule: the record's step is a route
    step OR its state is a route node. ``state``-only records (the
    ``endpoint_agreement`` records carry no step) are on-route through
    their state."""
    steps, nodes = scope
    if steps is None:
        return True
    return rec.get("step") in steps or rec.get("state") in nodes


def replay_barrier_gate(
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    engine: str | None = None,
    tol_eV: float | None = None,
) -> list[str]:
    """The barrier blocked-set, recomputed from stored records by
    ``autocatpath.pipeline._trust_summary``'s rule: ids of ``fail`` +
    ``severity: fatal`` records on the route, sorted. ``["no_route"]``
    when the route exists but is empty — the engine's own sentinel.
    Records stamped to a different engine version (:func:`is_stale`)
    never count.

    gr593139: an ``endpoint_agreement`` fail whose seed provably landed
    in a DISTINCT minimum that AGREES within itself
    (:func:`distinct_minimum_demotes` — a different fingerprint than
    the basin AND a within-minimum spread of at most ``tol_eV``,
    clustered per model like the engine) is landscape information, not
    a refusal — it leaves the blocked set. A spread beyond tolerance
    still blocks, whether it sits in the basin or in a second minimum:
    seeds sharing one non-basin fingerprint but disagreeing inside it
    are a within-minimum failure, not a basin split."""
    steps, _nodes = scope
    if steps is not None and not steps:
        return ["no_route"]
    tol = tol_eV if tol_eV is not None else _endpoint_tol_ev(records)
    models = {
        r.get("model")
        for r in records
        if r.get("check") == "endpoint_agreement"
        and r.get("verdict") == "fail"
        and r.get("severity") == "fatal"
    }
    minima_by_model = {
        m: endpoint_minima(records, scope, engine=engine, model=m) for m in models
    }
    out = []
    for r in records:
        if not (
            r.get("verdict") == "fail"
            and r.get("severity") == "fatal"
            and r.get("id") is not None
            and _on_route(r, scope)
            and not is_stale(r, engine)
        ):
            continue
        if r.get("check") == "endpoint_agreement" and distinct_minimum_demotes(
            r, minima_by_model.get(r.get("model"), {}), tol
        ):
            continue
        out.append(str(r["id"]))
    return sorted(set(out))


#: Evidence keys a record diagnostic renders as MEASURED values, in
#: display order (gr522897): what the check actually read — energy deltas,
#: counts, forces, curvatures. A record's other scalar evidence keys
#: append after these (a check minting an unstamped key still shows it).
_MEASURE_KEYS: tuple[str, ...] = (
    "delta_meV",
    "e_eV",
    "e_min_eV",
    "spread_eV",
    "barrier_eV",
    "n_valid",
    "n_at_min",
    "n_seeds",
    "n_imag",
    "imag_cm1",
    "collapsed_images",
    "desorbed_images",
    "ts_fmax",
    "curvature_eV",
    "converged",
    "d_nn_A",
    "disp_max_A",
    "bonds_broken",
    "bonds_formed",
)

#: Evidence keys naming the TOLERANCE the record was judged against —
#: stamped at mint (gr508948 stamped ``tol_eV``; ``bound_eV``/
#: ``cutoff_cm1`` ride the precis-side records) — with the short label
#: and unit each renders under. ``fmax`` is deliberately not here: on
#: engine records it is the convergence knob the run carried, not a
#: trust threshold — it renders under measured.
_TOL_KEYS: dict[str, tuple[str, str]] = {
    "tol_eV": ("tol", "eV"),
    "bound_eV": ("bound", "eV"),
    "cutoff_cm1": ("cutoff", "cm⁻¹"),
}

#: The rule label a check was judged under when no tolerance key is
#: stamped — the check's stated criterion, not a number we invent.
_CHECK_RULE: dict[str, str] = {
    "endpoint_agreement": "Δ endpoint energy across seeds",
    "detachment": "no mid-band fragment > 3.5 Å off slab (engine bound)",
    "saddle_verified": "TS interior, curvature < 0, climb residual ≤ 2·fmax",
    "neb_convergence": "converged",
    "collapsed_band": "0 collapsed or desorbed images",
    "multistart": "≥ 2 valid seeds at the minimum",
    "absurd_magnitude": "|barrier| within bound",
    "frequency": "exactly 1 imaginary mode past cutoff",
}

#: Record-level and evidence keys naming WHICH subject failed — a route
#: state, a band image, a seed, an IS/FS endpoint (gr522897: a refused
#: gate must say which endpoint/image, not just the check).
_WHERE_TOP: tuple[str, ...] = ("state", "step", "seed")
_WHERE_EV: tuple[str, ...] = ("image", "ts_image", "init_seed", "endpoint")

#: Evidence keys a diagnostic never double-reports — prose already
#: rendered, or a nested structure handled on its own.
_DIAG_SKIP: frozenset[str] = frozenset(
    {"reason", "detail", "events", "fingerprint", "model"}
)


def _fmt_ev_value(v: Any) -> str:
    return f"{v:g}" if isinstance(v, float) else str(v)


def record_diagnostic(rec: dict[str, Any]) -> dict[str, str]:
    """One trust record as a diagnostic row (gr522897): ``measured``
    (the values the check read), ``tol`` (the stamped tolerance, else the
    check's rule label — ``assumed`` never gets invented), ``where``
    (the route state / seed / band image that failed), ``reason`` (the
    minted prose). A caller can render a refusal as
    ``check verdict — measured vs tol — where — reason`` and a reader can
    tell a real disagreement from tolerance noise without opening the
    raw record."""
    ev = rec.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    parts: dict[str, list[str]] = {"measured": [], "tol": [], "where": []}
    for k in _MEASURE_KEYS:
        if k in ev and ev[k] is not None:
            parts["measured"].append(f"{k}={_fmt_ev_value(ev[k])}")
    for k, (label, unit) in _TOL_KEYS.items():
        if k in ev and ev[k] is not None:
            parts["tol"].append(f"{label} {_fmt_ev_value(ev[k])} {unit}")
    for k in _WHERE_TOP:
        v = rec.get(k)
        if v is not None:
            parts["where"].append(f"s{v}" if k == "seed" else str(v))
    for k in _WHERE_EV:
        if k in ev and ev[k] is not None:
            parts["where"].append(f"{k} {ev[k]}")
    events = ev.get("events")
    if isinstance(events, list):
        for e in events:
            if isinstance(e, dict):
                parts["where"].append(
                    f"img{e.get('image')} {e.get('fragment', '')}".rstrip()
                    + (f" {e['closest_A']} Å" if e.get("closest_A") is not None else "")
                )
    measured_keys = set(_MEASURE_KEYS)
    for k, v in ev.items():
        if (
            k in measured_keys
            or k in _TOL_KEYS
            or k in _WHERE_EV
            or k in _DIAG_SKIP
            or isinstance(v, bool)
            or not isinstance(v, (int, float, str))
        ):
            continue
        parts["measured"].append(f"{k}={_fmt_ev_value(v)}")
    tol = ", ".join(parts["tol"]) or _CHECK_RULE.get(str(rec.get("check")), "")
    return {
        "check": str(rec.get("check") or "?"),
        "verdict": str(rec.get("verdict") or "?"),
        "measured": ", ".join(parts["measured"]),
        "tol": tol,
        "where": "; ".join(parts["where"]),
        "reason": str(ev.get("reason") or ev.get("detail") or ""),
    }


def record_line(rec: dict[str, Any], *, sep: str = " ") -> str:
    """The one-line refusal digest: ``check<sep>verdict — measured (vs tol)
    — where — reason``, skipping empty slots. ``sep=': '`` renders the
    ``check: verdict`` head the harvest warnings list is pinned to."""
    d = record_diagnostic(rec)
    tail = d["measured"]
    if d["tol"]:
        tail = f"{tail} (vs {d['tol']})" if tail else f"vs {d['tol']}"
    if d["where"]:
        tail = f"{tail} — {d['where']}" if tail else d["where"]
    if d["reason"]:
        tail = f"{tail} — {d['reason']}" if tail else d["reason"]
    return f"{d['check']}{sep}{d['verdict']}" + (f" — {tail}" if tail else "")


def _subject(rec: dict[str, Any]) -> str:
    state, step = rec.get("state"), rec.get("step")
    if state and step:
        return f"{state}@{step}"
    return str(state or step or "?")


def _ev_short(rec: dict[str, Any], keys: tuple[str, ...]) -> str:
    ev = rec.get("evidence")
    if not isinstance(ev, dict):
        return ""
    return ", ".join(f"{k}={ev[k]}" for k in keys if k in ev and ev[k] is not None)


def _n_seeds(records: list[dict[str, Any]], results: dict[str, Any]) -> int:
    seeds = results.get("seeds")
    if isinstance(seeds, list) and seeds:
        return len(seeds)
    return len({r.get("seed") for r in records if r.get("seed") is not None})


def _check_verdict(
    recs: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    blocked: set[str],
) -> str:
    if not recs:
        return "not-run"
    if any(str(r.get("id")) in blocked for r in recs):
        return "fail"
    on_route = [r for r in recs if _on_route(r, scope)]
    if any(r.get("verdict") in ("fail", "marginal") for r in on_route):
        return "warn"
    return "pass"


def _not_run_reason(
    check: str,
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    results: dict[str, Any],
) -> str:
    n_seeds = _n_seeds(records, results)
    if check == "endpoint_agreement" and n_seeds < 2:
        return "1 seed: agreement needs ≥ 2"
    if check == "endpoint_agreement":
        return "no endpoint_identity records"
    if check == "saddle_verified":
        return "no band"
    return "no records emitted"


def _endpoint_input(
    recs: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    results: dict[str, Any],
    blocked: set[str],
    minima: dict[Any, dict[Any, dict[Any, float]]],
) -> str:
    steps, nodes = scope
    n_states = (
        len(nodes)
        if steps is not None
        else len({r.get("state") for r in recs if r.get("state")})
    )
    n_seeds = _n_seeds(recs, results)
    fails = [
        r for r in recs if r.get("verdict") == "fail" and str(r.get("id")) in blocked
    ]
    out = f"{n_states} route states × {n_seeds} seeds"
    # gr593139: distinct minima are reported as minima, never "split";
    # whatever still blocks is a same-minimum disagreement.
    multi = {str(st): len(gs) for st, gs in minima.items() if len(gs) > 1}
    if multi:
        out += f"; {sum(multi.values())} minima found on {', '.join(sorted(multi))}"
    if fails:
        worst = max(
            fails,
            key=lambda r: (r.get("evidence") or {}).get("delta_meV") or 0.0,
        )
        delta = (worst.get("evidence") or {}).get("delta_meV")
        out += (
            f"; worst {worst.get('state')} s{worst.get('seed')} +{delta} meV "
            "in one minimum"
        )
    return out


def _generic_input(
    check: str,
    recs: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    blocked: set[str],
) -> str:
    steps, _ = scope
    on_route = [r for r in recs if _on_route(r, scope)]
    n_bad = sum(1 for r in recs if str(r.get("id")) in blocked)
    if check == "neb_convergence":
        n_steps = (
            len(steps)
            if steps is not None
            else len({r.get("step") for r in recs if r.get("step")})
        )
        n_seeds = len({r.get("seed") for r in recs if r.get("seed") is not None})
        out = f"{n_steps} route steps × {n_seeds} seeds"
    elif check == "saddle_verified":
        counts: dict[str, int] = {}
        for r in on_route:
            v = str(r.get("verdict") or "?")
            counts[v] = counts.get(v, 0) + 1
        out = " · ".join(f"{n} {v}" for v, n in sorted(counts.items())) or "0"
    elif check == "multistart":
        n_zero = sum(1 for r in recs if not ((r.get("evidence") or {}).get("n_valid")))
        out = (
            f"{len(recs)} records, all n_valid ≥ 1"
            if not n_zero
            else (f"{len(recs)} records, {n_zero} with n_valid = 0")
        )
    else:
        out = (
            f"{len(on_route)} on-route records"
            if on_route
            else (f"{len(recs)} records (none on route)")
        )
    if n_bad:
        first = next(r for r in recs if str(r.get("id")) in blocked)
        detail = _ev_short(
            first,
            ("delta_meV", "tol_eV", "image", "closest_A", "reason", "fmax"),
        )
        out += f"; first blocker {_subject(first)} s{first.get('seed')}" + (
            f": {detail}" if detail else ""
        )
    return out


def gate_rows(
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    thresholds: Thresholds,
    results: dict[str, Any] | None = None,
    *,
    engine: str | None = None,
) -> list[dict[str, Any]]:
    """One row per gating check: ``gate``, ``verdict``, ``input`` digest,
    ``threshold``, ``blocking`` count of this check's records in the
    replayed blocked set. A silent check is ``not-run`` with a reason —
    never ``pass``. Checks the engine emitted but this list doesn't know
    append at the end rather than disappearing. Records stamped to an
    engine version other than ``engine`` are stale — they don't count,
    and the input digest says how many were set aside."""
    results = results if isinstance(results, dict) else {}
    live = [r for r in records if not is_stale(r, engine)]
    stale_by_check: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        if is_stale(r, engine):
            stale_by_check.setdefault(str(r.get("check")), []).append(r)
    blocked = set(replay_barrier_gate(records, scope, engine=engine))
    checks = list(GATE_ORDER)
    seen = {r.get("check") for r in records}
    checks += sorted(
        c for c in seen if c and c not in checks and c != "endpoint_identity"
    )

    rows: list[dict[str, Any]] = []
    for check in checks:
        recs = [r for r in live if r.get("check") == check]
        stale = stale_by_check.get(check, [])
        verdict = _check_verdict(recs, scope, blocked)
        n_block = sum(1 for r in recs if str(r.get("id")) in blocked)
        if not recs:
            input_ = (
                _not_run_reason(check, records, scope, results) if not stale else ""
            )
        elif check == "endpoint_agreement":
            input_ = _endpoint_input(
                recs,
                scope,
                results,
                blocked,
                endpoint_minima(live, scope, engine=engine),
            )
        else:
            input_ = _generic_input(check, recs, scope, blocked)
        if stale:
            engines = "+".join(sorted({record_engine(r) or "?" for r in stale}))
            tail = f"{len(stale)} stale, engine {engines}"
            input_ = f"{input_}; {tail}" if input_ else tail
        if check == "endpoint_agreement":
            src = thresholds.endpoint_tol_source or (
                "stamped" if thresholds.endpoint_tol_stamped else "assumed"
            )
            threshold = f"tol {thresholds.endpoint_tol_ev:g} eV ({src})"
        elif check == "neb_convergence":
            threshold = "converged"
        elif check == "saddle_verified":
            threshold = "ts not at endpoint, curvature < 0"
        elif check == "multistart":
            threshold = "n_valid ≥ 1"
        else:
            threshold = "any fatal fail"
        rows.append(
            {
                "gate": check,
                "verdict": verdict,
                "input": input_,
                "threshold": threshold,
                "blocking": n_block,
            }
        )
    return rows


def precis_guard_rows(
    candidate_meta: dict[str, Any] | None,
    *,
    barrier_ea: float | None,
    rate_limit_std: float | None,
    low_confidence: bool,
    thresholds: Thresholds,
    engine: str | None = None,
    current_engine: str | None = None,
) -> list[dict[str, Any]]:
    """The precis-side rows: the absurd-magnitude guard and the
    twin-disagreement guard (both read from the candidate's stamped meta —
    ``meta.candidate_ref``), the engine-staleness guard (the pathway's
    ``autocatpath_version`` vs the env-or-pinned current version — the
    same comparison the harvest's seed gate demotes on, so view='trust'
    answers ``engine:stale`` exactly when the harvest does), and the
    seed-spread readout that rides along for information and never
    gates."""
    cand = candidate_meta or {}
    rows: list[dict[str, Any]] = []
    absurd_ruling = " (ruling)" if "absurd_ev" in thresholds.ruling_params else ""
    twin_ruling = " (ruling)" if "twin_tol_ev" in thresholds.ruling_params else ""
    if barrier_ea is None:
        rows.append(
            {
                "gate": "absurd magnitude (precis)",
                "verdict": "not-run",
                "input": "no barrier value",
                "threshold": f"≤ {thresholds.absurd_ev} eV{absurd_ruling}",
                "blocking": 0,
            }
        )
    else:
        absurd = bool(cand.get("barrier_absurd"))
        rows.append(
            {
                "gate": "absurd magnitude (precis)",
                "verdict": "fail" if absurd else "pass",
                "input": f"|{barrier_ea:g}| eV",
                "threshold": f"≤ {thresholds.absurd_ev} eV{absurd_ruling}",
                "blocking": 1 if absurd else 0,
            }
        )
    twin = cand.get("barrier_twin_disagreement")
    if twin:
        rows.append(
            {
                "gate": "twin disagreement (precis)",
                "verdict": "fail",
                "input": f"twin {twin} disagrees",
                "threshold": f"≤ {thresholds.twin_tol_ev} eV{twin_ruling}",
                "blocking": 1,
            }
        )
    else:
        geom = cand.get("geom_hash_c")
        tier = cand.get("barrier_fidelity") or cand.get("tier")
        detail = (
            f"no geom_hash_c twin stamped at tier {tier}"
            if geom and tier
            else "no twin disagreement stamped"
        )
        rows.append(
            {
                "gate": "twin disagreement (precis)",
                "verdict": "not-run",
                "input": detail,
                "threshold": f"≤ {thresholds.twin_tol_ev} eV{twin_ruling}",
                "blocking": 0,
            }
        )
    if engine is None:
        eng_v, eng_in = "not-run", "no autocatpath_version stamp"
    elif current_engine is None:
        eng_v, eng_in = "not-run", "no env override or dist pin to compare"
    elif engine_version_stale(engine, current_engine):
        eng_v, eng_in = (
            "fail",
            f"engine {engine}, current is {current_engine} — rerun to trust",
        )
    else:
        eng_v, eng_in = (
            "pass",
            f"engine {engine} not older than current {current_engine}",
        )
    rows.append(
        {
            "gate": "engine staleness (precis)",
            "verdict": eng_v,
            "input": eng_in,
            "threshold": (
                "engine not older than env-or-pin (non-version token: ≠ ⇒ stale)"
            ),
            "blocking": 1 if eng_v == "fail" else 0,
        }
    )
    spread_v = "warn" if low_confidence else "pass"
    if rate_limit_std is None:
        spread_v, spread_in = "not-run", "no spread recorded"
    else:
        spread_in = f"std {rate_limit_std:g} eV on the rate-limiting step"
    rows.append(
        {
            "gate": "spread (info, never gates)",
            "verdict": spread_v,
            "input": spread_in,
            "threshold": (
                f"energy_thresh {thresholds.energy_thresh_ev:g} eV"
                if thresholds.energy_thresh_ev is not None
                else "energy_thresh (unset)"
            ),
            "blocking": "—",
        }
    )
    return rows


def endpoint_rows(
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    engine: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The per-state, per-seed endpoint table: one row per
    ``endpoint_identity`` record on a route state, annotated with the
    ``endpoint_agreement`` record's ``delta_meV``/verdict when one was
    minted for it. Failing states first; states whose seeds all agree on
    one fingerprint fold into the returned count instead of a row.
    Records stamped to another engine (:func:`is_stale`) render
    ``stale, rerun on current``, and a state touched by staleness never
    folds into the agree-count.

    gr593139: each distinct fingerprint is its own minimum entry —
    the ``min`` column labels it (``m0`` = the lowest basin; energy is
    the tie-break only) and a seed in a non-basin minimum that agrees
    within itself renders ``distinct minimum`` rather than ``fail``
    (its agreement record is demoted under the ruling — landscape
    information, not a refusal). A non-basin minimum whose seeds span
    more than tol is a within-minimum disagreement and keeps failing.
    """
    identity = [
        r
        for r in records
        if r.get("check") == "endpoint_identity"
        and r.get("state")
        and _on_route(r, scope)
    ]
    agree: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for r in records:
        if r.get("check") == "endpoint_agreement" and r.get("state"):
            agree[(r.get("model"), r.get("state"), r.get("seed"))] = r
            agree.setdefault((None, r.get("state"), r.get("seed")), r)

    tol = _endpoint_tol_ev(records)
    minima = endpoint_minima(records, scope, engine=engine)
    failing_states = {
        r.get("state")
        for r in agree.values()
        if r.get("verdict") == "fail"
        and not is_stale(r, engine)
        and not (
            (r.get("evidence") or {}).get("distinct_minimum")
            or distinct_minimum_demotes(r, minima, tol)
        )
    }
    stale_states = {
        r.get("state") for r in identity + list(agree.values()) if is_stale(r, engine)
    }
    rows: list[dict[str, Any]] = []
    folded = 0
    by_state: dict[Any, list[dict[str, Any]]] = {}
    for r in identity:
        by_state.setdefault(r["state"], []).append(r)
    for state, recs in by_state.items():
        ordinals = minimum_ordinals(recs)
        fps = {(r.get("evidence") or {}).get("fingerprint") for r in recs}
        if state not in failing_states and state not in stale_states and len(fps) <= 1:
            folded += 1
            continue
        for r in sorted(recs, key=lambda x: (x.get("seed") or 0,)):
            a = agree.get((r.get("model"), state, r.get("seed"))) or agree.get(
                (None, state, r.get("seed"))
            )
            ev = r.get("evidence") or {}
            aev = (a or {}).get("evidence") or {}
            stale = is_stale(r, engine) or (a is not None and is_stale(a, engine))
            fp = ev.get("fingerprint")
            verdict = (
                "stale, rerun on current"
                if stale
                else (a or {}).get("verdict", "not compared")
            )
            if (
                not stale
                and a is not None
                and a.get("verdict") in ("fail", "marginal")
                and (
                    aev.get("distinct_minimum")
                    or distinct_minimum_demotes(a, minima, tol)
                )
            ):
                verdict = "distinct minimum"
            rows.append(
                {
                    "state": state,
                    "seed": r.get("seed"),
                    "e_eV": ev.get("e_eV"),
                    "Δ meV": aev.get("delta_meV", "—"),
                    "min": ordinals.get(fp, "—"),
                    "fingerprint": fp or "?",
                    "verdict": verdict,
                }
            )
    rows.sort(
        key=lambda row: (
            row["state"] not in failing_states,
            str(row["state"]),
            row["seed"] if isinstance(row["seed"], int) else 0,
        )
    )
    return rows, folded


#: Fault families the trust methodology rules on (gr543165, Reto
#: 2026-10-31): the gate-row ``gate`` value → the family name.
#: ``seed_registration`` covers the precis-side seed gate — under
#: multi-seed-at-dispatch a run that can't prove ≥2 independent seeds is
#: a dispatch/pipeline bug, never a chemistry verdict.
_FAMILY_OF_GATE: dict[str, str] = {
    "endpoint_agreement": "endpoint_agreement",
    "saddle_verified": "saddle_verified",
    "detachment": "detachment",
    "seed independence (precis)": "seed_registration",
}


def failed_families(rows: Iterable[dict[str, Any]]) -> list[str]:
    """Fault-family names of the failed gating rows, in table order.
    Info rows (``blocking == "—"``) and checks the methodology doesn't
    cover are skipped; a family appears once."""
    out: list[str] = []
    for r in rows:
        if r.get("verdict") != "fail" or r.get("blocking") == "—":
            continue
        fam = _FAMILY_OF_GATE.get(str(r.get("gate")))
        if fam is not None and fam not in out:
            out.append(fam)
    return out


def second_basin(
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    engine: str | None = None,
) -> tuple[bool, str, set[int]]:
    """Whether a failed ``endpoint_agreement`` reads as a REPRODUCIBLE
    second basin (gr543165): every on-route failing state shows ≥2
    distinct seeds in ONE shared non-minimum fingerprint — the split
    repeats, so it is a real basin, not endpoint noise.

    Returns ``(reproducible, detail, lower_basin_seeds)`` —
    ``lower_basin_seeds`` is the seed set that stayed in the minimum
    basin at every compared failing state (the evidence a lower-basin
    credit cites); empty when nothing proves it.

    gr593139: a fail in a provably distinct minimum still COUNTS as a
    failing state here — the demotion moves it out of the blocked set
    (``replay_barrier_gate``), but this is the mechanism that judges
    whether the higher basin REPRODUCED (≥2 seeds sharing one
    fingerprint), which is what makes the lower basin creditable."""
    minima = endpoint_minima(records, scope, engine=engine)
    failing = {
        r.get("state")
        for r in records
        if r.get("check") == "endpoint_agreement"
        and r.get("verdict") == "fail"
        and r.get("state")
        and _on_route(r, scope)
        and not is_stale(r, engine)
    }
    if not failing:
        return False, "no on-route endpoint_agreement failures", set()
    minima = {
        st: {fp: seeds for fp, seeds in gs.items() if fp} for st, gs in minima.items()
    }
    reproducible: list[str] = []
    noisy: list[str] = []
    lower: set[int] | None = None
    for state in sorted(str(s) for s in failing):
        b = minima.get(state) or {}
        min_fp = min(b, key=lambda f: min(b[f].values()), default=None)
        min_seeds = set(b[min_fp]) if min_fp is not None else set()
        lower = min_seeds if lower is None else (lower & min_seeds)
        if min_fp is not None and any(
            fp != min_fp and len(seeds) >= 2 for fp, seeds in b.items()
        ):
            reproducible.append(state)
        else:
            noisy.append(state)
    if noisy:
        return (
            False,
            "no reproducible second basin on "
            + ", ".join(noisy + [f"(reproducible: {s})" for s in reproducible]),
            set(),
        )
    return (
        True,
        f"≥2 seeds share one higher basin on {', '.join(reproducible)}",
        lower or set(),
    )


def family_action(
    family: str,
    records: list[dict[str, Any]],
    scope: tuple[set[str] | None, set[str]],
    *,
    engine: str | None = None,
) -> dict[str, str] | None:
    """The methodology's prescribed next action for a failed fault
    family (gr543165 ruling): ``{"family", "action", "detail"}``, or
    ``None`` for a family the ruling doesn't cover.

    * ``endpoint_agreement``: reproducible second basin →
      ``credit-lower-basin``; otherwise ``re-place-endpoints`` (no
      credit).
    * ``saddle_verified``: ``ci-neb-rerun`` — a CI-NEB rerun, then
      require exactly one imaginary mode.
    * ``detachment``: ``stop`` — no rerun, no credit.
    * ``seed_registration``: ``file-gripe`` — a pipeline bug, not a
      chemistry fault.
    """
    if family == "endpoint_agreement":
        repro, detail, _lower = second_basin(records, scope, engine=engine)
        if repro:
            return {
                "family": family,
                "action": "credit-lower-basin",
                "detail": f"reproducible second basin — {detail}; "
                "credit the lower basin",
            }
        return {
            "family": family,
            "action": "re-place-endpoints",
            "detail": f"{detail} — re-place the endpoints; no credit",
        }
    if family == "saddle_verified":
        return {
            "family": family,
            "action": "ci-neb-rerun",
            "detail": "CI-NEB rerun, then require exactly one imaginary mode",
        }
    if family == "detachment":
        return {
            "family": family,
            "action": "stop",
            "detail": "stop — no rerun, no credit",
        }
    if family == "seed_registration":
        return {
            "family": family,
            "action": "file-gripe",
            "detail": "pipeline bug — record it as a gripe, not a chemistry fault",
        }
    return None


def trust_anchor(
    rows: Iterable[dict[str, Any]],
    *,
    pathway: Any,
    seeds: Iterable[int] | None,
    creditable: Iterable[str] = (),
) -> dict[str, Any] | None:
    """The named credit anchor (gr543165 ruling): ``pathway`` id + the
    gate rows that passed + the seed set — the artifact a quest cites
    when it credits a barrier. ``view='trust'`` renders it.

    ``None`` — no credit — when a gating row fails outside
    ``creditable`` (the methodology's credit-despite-fail set, e.g. a
    reproducible ``endpoint_agreement`` second basin), when the seed
    set is unprovable (``seeds=None`` — never credit what can't be
    named), or when nothing passed (a record-poor run anchors no
    credit). Rows with ``blocking == "—"`` are informational (the
    spread readout) — they never gate and never enter the pass list.
    ``not-run`` rows are named under ``not_run`` so the credit's
    coverage stays inspectable."""
    cred = {str(g) for g in creditable}
    rows = list(rows)
    failed = [
        r for r in rows if r.get("verdict") == "fail" and r.get("blocking") != "—"
    ]
    if any(str(r.get("gate")) not in cred for r in failed):
        return None
    gates = [
        str(r.get("gate"))
        for r in rows
        if r.get("verdict") == "pass" and r.get("blocking") != "—"
    ]
    if seeds is None or not gates:
        return None
    return {
        "pathway": pathway,
        "gates": gates,
        "not_run": [str(r.get("gate")) for r in rows if r.get("verdict") == "not-run"],
        "over": sorted({str(r.get("gate")) for r in failed}),
        "seeds": sorted({int(s) for s in seeds}),
    }


def struct_neb_anchor(
    run: Mapping[str, Any],
    *,
    seeds: Iterable[int] | None = None,
    creditable: Iterable[str] = (),
) -> dict[str, Any] | None:
    """The named credit anchor for one ``struct_neb_runs`` row — the
    same rule the pathway lane uses (gr543165: the methodology binds
    struct_neb too). The anchor names the run (``struct_neb:<id>`` —
    there is no pathway); the seed set is the run's ``multistart``
    ``init_seed`` values unless the caller pools same-edge sibling runs
    (the harvest's union — pass it as ``seeds``).

    ``struct_neb_runs`` carries no ``route_steps`` — one edge, so every
    record is on-route — and no ``results.seeds``; the seed set comes
    from ``multistart.starts[].init_seed`` (``None`` stays unprovable:
    no anchor)."""
    records = [r for r in (run.get("trust") or []) if isinstance(r, dict)]
    engine = run.get("engine")
    engine = engine if isinstance(engine, str) and engine else None
    rows = gate_rows(
        records,
        (None, set()),  # one edge — every record is on-route
        thresholds_from(records, None),
        engine=engine,
    )
    if seeds is None:
        ms = run.get("multistart")
        starts = ms.get("starts") if isinstance(ms, dict) else None
        if isinstance(starts, list):
            seeds = {
                int(st["init_seed"])
                for st in starts
                if isinstance(st, dict)
                and st.get("valid")
                and isinstance(st.get("init_seed"), int)
                and not isinstance(st.get("init_seed"), bool)
            }
    return trust_anchor(
        rows,
        pathway=f"struct_neb:{run.get('id')}",
        seeds=seeds,
        creditable=creditable,
    )
