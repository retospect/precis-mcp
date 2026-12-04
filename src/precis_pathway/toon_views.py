"""TOON renderings of pathway data — the LLM-facing tables.

Uses precis's own ``format.toon`` serialiser (braced ``{col⇥col}`` header,
TAB-separated homogeneous rows) so pathway output reads exactly like ``search``.
Numbers are pre-formatted to strings (2 dp) in the per-pathway tables — TOON
renders floats via ``repr`` otherwise, which spends tokens on
``0.7400000001``. The compare table is the exception: its rows keep raw
numbers so the table lens filters/sorts/aggregates on measurements, and the
2-dp formatting moves into the display map at render time.

Imports precis, so this module is handler-side (not part of the precis-free
``runner``/``analysis``/``text_views`` set).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from precis.format import toon
from precis.format.table_lens import lens_response, parse_lens_args
from precis.mcpd.verbcall import render_verb
from precis.quest.correction_policy import correction_policy, policy_era
from precis.response import Response
from precis.utils import pathway_conditions
from precis.utils import reaction_graph as analysis
from precis.utils.handle_registry import try_format
from precis.utils.pathway_rate_control import (
    finite_rate_control,
    rate_control_note,
    rate_control_source_note,
    usable_rate_control,
)

from .tof_sign import tof_sign, tof_sign_detail, tof_sign_label

if TYPE_CHECKING:
    from .environment import Environment

# Drill-down hint appended once a table actually carries a structure handle —
# see gripe 161576 (structure_refs was written by ingest.py but never surfaced
# anywhere an agent could read it back out).
_STRUCTURE_HINT = (
    "# {col} = precis structure handle for {what} relaxed geometry (slice 1b "
    'ingest). get {{"path": "structure/get", "id": "<handle>", "view": "atom"}} for per-atom '
    "fields, view='runs' for calc metadata."
)


def _structure_hint(col: str, what: str) -> str:
    return _STRUCTURE_HINT.format(col=col, what=what)


def _e(x: Any) -> str:
    return "" if x is None else f"{float(x):+.2f}"  # signed (relative energies)


def _b(x: Any) -> str:
    return "" if x is None else f"{float(x):.2f}"  # barriers (positive)


def _conf(low: Any, *, known: bool = True) -> str:
    """``low`` when flagged, ``ok`` only on a real measurement — a missing
    value gets no trust verdict (``n/a``)."""
    return "low" if low else ("ok" if known else "n/a")


def _ea_or_na(x: Any) -> str:
    """A barrier cell — ``n/a`` when the step has no computed barrier, never
    a measured-looking ``0.00`` or a silent blank (gr549592; the ``n/a``
    convention the ``energetic_span`` fix set)."""
    v = analysis._finite_or_none(x)
    return "n/a" if v is None else f"{v:.2f}"


def _barrier_cells(barrier: Any, std: Any, low: Any) -> dict[str, str]:
    """The ``Ea_eV``/``std``/``conf`` cells for one reaction step: a missing
    barrier is ``n/a`` across Ea and std (there is no spread to report) and
    carries no ``ok`` verdict; an engine ``low_confidence`` flag still
    renders ``low``."""
    if analysis._finite_or_none(barrier) is None:
        return {"Ea_eV": "n/a", "std": "n/a", "conf": "low" if low else "n/a"}
    return {"Ea_eV": _ea_or_na(barrier), "std": _b(std), "conf": _conf(low)}


def _roots(meta: dict[str, Any]) -> tuple[str, str]:
    return analysis.roots(meta.get("graph") or {}, meta.get("results", {}))


def _structure_handle(refs: dict[str, Any], state: Any) -> str:
    """``structure_refs`` maps state -> `structure` ref_id (int); render the
    universal handle (``st<ref_id>``) an agent can hand straight to
    ``get(kind='structure', id=...)``. Blank when this state has no ingested
    structure (older pathway, preview-only run, or a skipped bad geometry)."""
    ref_id = refs.get(state)
    if ref_id is None:
        return ""
    return try_format("structure", ref_id) or ""


# ── single-pathway tables ───────────────────────────────────────────────
def intermediates_toon(meta: dict[str, Any]) -> str:
    graph = meta.get("graph") or {}
    nm = {n["id"]: n for n in graph.get("nodes", [])}
    order = meta.get("results", {}).get("pathway", list(nm))
    refs = meta.get("structure_refs") or {}
    rows = [
        {
            "state": s,
            "rel_eV": _e(nm.get(s, {}).get("rel_energy")),
            "std": _b(nm.get(s, {}).get("energy_std")),
            "conf": _conf(nm.get(s, {}).get("low_confidence")),
            "structure": _structure_handle(refs, s),
        }
        for s in order
        if s in nm
    ]
    table = toon.dump(rows, schema=["state", "rel_eV", "std", "conf", "structure"])
    if any(r["structure"] for r in rows):
        table += "\n" + _structure_hint("structure", "that state's")
    return table


def steps_toon(meta: dict[str, Any]) -> str:
    graph = meta.get("graph") or {}
    refs = meta.get("structure_refs") or {}

    def _endpoints(source: Any, target: Any) -> str:
        a, b = _structure_handle(refs, source), _structure_handle(refs, target)
        if not a and not b:
            return ""
        return f"{a or '?'}→{b or '?'}"

    rows = [
        {
            "reaction": f"{e['source']}→{e['target']}",
            **_barrier_cells(
                e.get("barrier"), e.get("barrier_std"), e.get("low_confidence")
            ),
            "dE_eV": _e(e.get("delta_e")),
            "structures": _endpoints(e["source"], e["target"]),
        }
        for e in analysis._reaction_edges(graph)
    ]
    table = toon.dump(
        rows, schema=["reaction", "Ea_eV", "std", "dE_eV", "conf", "structures"]
    )
    if any(r["structures"] for r in rows):
        table += "\n" + _structure_hint("structures", "each side's (source→target)")
    return table


#: Collapses a flat warning string's numeric literals to a single ``N`` so
#: repeated templates that differ only by e.g. an fmax reading, a seed index,
#: or an eV value count as one template — see :func:`_collapse_template`.
#: The negative lookbehind excludes a digit run directly glued to a letter
#: (``NH2``, ``N2H4``) — those are species-formula tokens, not a
#: measurement, and must stay distinct (``NH2`` must never collapse onto
#: ``NH3``).
_NUM_RE = re.compile(r"(?<![A-Za-z])[0-9]+(?:\.[0-9]+)?")

#: Cap on distinct message templates rendered by ``warnings_toon``'s
#: "messages" section (me692126
#: "Warnings" fix 1) — a long tail of one-off templates still shows as a
#: trailing "(+K more templates)" count rather than being silently dropped.
_MESSAGE_TEMPLATE_CAP = 25


def _collapse_template(msg: str) -> str:
    return _NUM_RE.sub("N", str(msg))


def _trust_context(
    meta: dict[str, Any],
) -> tuple[list[dict[str, Any]], set[str] | None, dict[str, Any]]:
    """``(records, route_steps, trust_summary)`` pulled off ``meta['results']``
    — the same structured trust-records contract :func:`trust_toon` reads
    (``trust_schema`` 1-2). ``route_steps`` is ``None`` when the pathway's
    results don't carry it (older engine) — callers must then treat every
    fatal fail as on-route, per the spec's "when route_steps is absent, all
    fatal fails" rule."""
    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    records = [r for r in (results.get("trust") or []) if isinstance(r, dict)]
    route_steps = results.get("route_steps")
    route_steps = set(route_steps) if isinstance(route_steps, list) else None
    trust_summary = results.get("trust_summary")
    trust_summary = trust_summary if isinstance(trust_summary, dict) else {}
    return records, route_steps, trust_summary


def _on_route(rec: dict[str, Any], route_steps: set[str] | None) -> bool:
    return route_steps is None or rec.get("step") in route_steps


def _is_blocking(rec: dict[str, Any], route_steps: set[str] | None) -> bool:
    return (
        rec.get("verdict") == "fail"
        and rec.get("severity") == "fatal"
        and _on_route(rec, route_steps)
    )


def _blocking_records(
    records: list[dict[str, Any]],
    route_steps: set[str] | None,
    trust_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fatal on-route fails, ``trust_summary.barrier.blocked_by`` ids first
    (when that list exists), then by step/seed for a stable read."""
    blocking = [r for r in records if _is_blocking(r, route_steps)]
    priority = list((trust_summary.get("barrier") or {}).get("blocked_by") or [])
    order = {rid: i for i, rid in enumerate(priority)}
    blocking.sort(
        key=lambda r: (
            order.get(r.get("id"), len(order)),
            _trust_subject(r),
            r.get("seed") or 0,
        )
    )
    return blocking


def _blocked_by_note(trust_summary: dict[str, Any]) -> str:
    barrier = trust_summary.get("barrier") or {}
    selectivity = trust_summary.get("selectivity") or {}
    n_barrier = len(barrier.get("blocked_by") or [])
    n_sel = len(selectivity.get("blocked_by") or [])
    return f"barrier blocked_by: {n_barrier} · selectivity blocked_by: {n_sel}"


def _counts_rows(
    records: list[dict[str, Any]],
    route_steps: set[str] | None,
) -> list[dict[str, Any]]:
    """One row per ``(check, verdict)`` among everything that isn't blocking
    and isn't a plain ``pass`` — the "3 marginal, 5 off-route" collapse from
    the spec. A ``fail`` at ``severity: warn`` renders as ``fail(warn)`` so it
    reads distinctly from a blocking fatal fail; a fatal fail that's simply
    off the reported route (so not blocking) still renders as plain ``fail``,
    with its off-route share called out via the count column."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in records:
        if _is_blocking(r, route_steps) or r.get("verdict") == "pass":
            continue
        verdict = r.get("verdict")
        vdisp = (
            "fail(warn)"
            if verdict == "fail" and r.get("severity") == "warn"
            else str(verdict or "?")
        )
        key = (str(r.get("check") or "?"), vdisp)
        groups.setdefault(key, []).append(r)

    rows = []
    for (check, vdisp), recs in sorted(groups.items()):
        total = len(recs)
        off = sum(1 for r in recs if not _on_route(r, route_steps))
        count = str(total) if not off else f"{total} (off-route {off})"
        rows.append({"check": check, "verdict": vdisp, "count": count})
    return rows


def _messages_toon(warns: list[Any]) -> str:
    if not warns:
        return "no messages — states/barriers converged and within tolerance."
    counts = Counter(_collapse_template(w) for w in warns)
    first: dict[str, str] = {}
    for w in warns:
        first.setdefault(_collapse_template(w), str(w))
    ordered = counts.most_common()  # count desc, ties in first-seen order
    shown = ordered[:_MESSAGE_TEMPLATE_CAP]
    # A template seen once keeps its literal numbers — collapsing "edge 3"
    # to "edge N" only pays off when it merges repeats.
    rows = [{"message": f"{n} × {t if n > 1 else first[t]}"} for t, n in shown]
    table = toon.dump(rows, schema=["message"])
    extra = len(ordered) - len(shown)
    if extra > 0:
        table += f"\n(+{extra} more templates)"
    return table


def _warnings_summary(meta: dict[str, Any]) -> str:
    """Compact ``blocking=<n> · other-records=<m> · messages=<k
    templates/<total>>`` line — replaces a raw ``len(warnings)`` count
    wherever one would otherwise read as "17 warnings" for one real
    blocker (spec fix 1, item 2)."""
    records, route_steps, trust_summary = _trust_context(meta)
    warns = meta.get("warnings") or []
    if records:
        n_blocking = sum(1 for r in records if _is_blocking(r, route_steps))
        n_other = sum(
            1
            for r in records
            if not _is_blocking(r, route_steps) and r.get("verdict") != "pass"
        )
    else:
        n_blocking = n_other = 0
    n_templates = len({_collapse_template(w) for w in warns})
    return (
        f"blocking={n_blocking} · other-records={n_other} · "
        f"messages={n_templates} templates/{len(warns)}"
    )


def warnings_toon(meta: dict[str, Any]) -> str:
    """Severity- and route-aware warnings view (spec:
    me692126 "Warnings" fix 1):
    the flat ``meta['warnings']`` prose list mixes informational marginal
    notes, a repeated data gap, off-route notes, and the few fatal on-route
    blockers, so on prod (2026-09-16, n=24) 16/24 pathways showed >10
    warnings for at most a couple of real problems. Three sections:
    ``blocking`` (the real, route-scoped fatal fails, from the structured
    ``trust`` records — never the prose), ``counts`` (everything else,
    collapsed to one row per check/verdict), ``messages`` (the flat prose,
    collapsed by numeric-literal template and capped)."""
    warns = meta.get("warnings") or []
    records, route_steps, trust_summary = _trust_context(meta)

    sections = [f"warnings: {_warnings_summary(meta)}"]
    if policy_era(meta.get("autocatpath_version")) != "legacy":
        sections += [f"correction provenance: {i}" for i in correction_policy(meta)[1]]
    sections.append("")

    if not records:
        sections.append("## blocking")
        sections.append("no trust records: pre-trust-schema artifact")
    else:
        blocking = _blocking_records(records, route_steps, trust_summary)
        sections.append("## blocking")
        if blocking:
            rows = [
                {
                    "step": _trust_subject(r),
                    "seed": r.get("seed"),
                    "check": r.get("check"),
                    "evidence": _trust_evidence(r),
                    "id": r.get("id"),
                }
                for r in blocking
            ]
            sections.append(
                toon.dump(rows, schema=["step", "seed", "check", "evidence", "id"])
            )
        else:
            sections.append("no blocking (fatal, on-route) trust records.")

        sections.append("")
        sections.append("## counts")
        counts_rows = _counts_rows(records, route_steps)
        sections.append(toon.dump(counts_rows, schema=["check", "verdict", "count"]))
        sections.append(_blocked_by_note(trust_summary))

    sections.append("")
    sections.append("## messages")
    sections.append(_messages_toon(warns))
    return "\n".join(sections)


def _trust_subject(rec: dict[str, Any]) -> str:
    """A trust record's step/state — matches catpath's own id-context
    convention (``state@step``, trust.record()): a state-relax record gives
    both ``state`` and ``step`` (the step context it relaxed for), a step
    (NEB) record only ``step``."""
    state, step = rec.get("state"), rec.get("step")
    if state and step:
        return f"{state}@{step}"
    return str(state or step or "?")


def _trust_evidence(rec: dict[str, Any]) -> str:
    ev = rec.get("evidence")
    if not isinstance(ev, dict) or not ev:
        return ""
    return ", ".join(f"{k}={v}" for k, v in ev.items())


def trust_toon(
    meta: dict[str, Any],
    *,
    pw_handle: str | None = None,
    candidate: dict[str, Any] | None = None,
    candidate_handle: str | None = None,
    pooled_seeds: set[int] | None = None,
    pooled_identity: list[dict[str, Any]] | None = None,
    seed_lookup_failed: bool = False,
) -> str:
    """The barrier trust gate, replayed from stored trust records
    (``trust_schema`` 1-2): one row per gating check with its input,
    threshold and verdict, then the per-state/per-seed endpoint table.
    The PASS/WARN/FAIL verdict respects stored barrier refusals and
    re-derives the blocked set from the records via
    :mod:`precis.utils.trust_gate` — a disagreement between the two says
    the stored summary no longer matches its records. A check that
    emitted no records reads ``not-run`` with a reason, never ``pass``
    (the 1-seed vacuous pass is labelled, not hidden). A pathway
    harvested before the trust-records contract existed gets the same
    guidance message it always did — never guess at a shape this reader
    doesn't understand. A screening-tier pathway is the exception: the
    rung is relax-only, so missing records are by design and the named
    next step is the neb-tier promotion door (gr592663).
    """
    from precis.quest.compute import _autocatpath_current_version, _pathway_tier
    from precis.utils import trust_gate

    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    schema = results.get("trust_schema")
    if schema not in (1, 2):  # 2 (engine 0.20.0) is additive over 1
        if _pathway_tier(meta) == "screening":
            # gr592663: no NEB legs ran, so no trust records exist by
            # design — "predates" is the wrong reason and "re-run on a
            # current engine" the wrong next step (a screening re-run
            # stays record-free). The deliberate door is the neb-tier
            # rerun of the pathway's candidate (request_rerun's tier
            # override); an off-ladder screening pathway drops
            # `search.screening` from its config instead.
            door = (
                f"{render_verb('put', 'structure', id=str(candidate_handle), mode='rerun', tier='neb')}"
                if candidate_handle
                else "re-put the pathway config without `search.screening`"
            )
            return (
                "screening tier: no NEB trust records (a screening run is "
                "relax-only by design); promote to neb tier to get a "
                f"gate — {door}."
            )
        return (
            "this pathway predates per-step trust records (its results carry "
            "no trust_schema in 1-2) — re-run it against a current "
            "autocatpath to get this view; try view='warnings' for the "
            "prose fallback."
        )
    records = [r for r in (results.get("trust") or []) if isinstance(r, dict)]
    if not records:
        return f"trust_schema={schema} but no trust records on this pathway."

    engine = meta.get("autocatpath_version")
    engine = engine if isinstance(engine, str) and engine else None
    current_engine = _autocatpath_current_version()
    stale_engine = bool(
        engine
        and current_engine
        and trust_gate.engine_version_stale(engine, current_engine)
    )
    tier = _pathway_tier(meta)
    pooled = pooled_seeds or set()
    scope = trust_gate.route_scope(results)
    thresholds = trust_gate.thresholds_from(records, meta.get("config"))
    record_blocked = trust_gate.replay_barrier_gate(records, scope, engine=engine)
    # A sibling-lookup failure renders the seed gate "not-run (lookup
    # failed)" and the verdict never PASS — a quiet fall-through here is
    # exactly the silent-PASS shape this gate exists to kill (gr517804
    # review item 10).
    seed_blk = (
        "seeds:lookup-failed"
        if seed_lookup_failed
        else trust_gate.seed_blocker(
            records,
            engine=engine,
            declared=results.get("seeds"),
            pooled=pooled,
            tier=tier,
            settings=trust_gate.gate_settings(),
        )
    )
    # Round-2 R1: pooled seeds must also AGREE at the endpoints — the
    # merged endpoint_identity evidence is replayed over the union, and
    # the endpoint_agreement gate row below reflects that verdict.
    union_blk: str | None = None
    union_input = ""
    if tier == "neb" and pooled and seed_blk is None and not seed_lookup_failed:
        union_run = trust_gate.run_seeds(
            records, engine=engine, declared=results.get("seeds")
        )
        if union_run is not None:
            union_blk, union_input = trust_gate.endpoint_union_blocker(
                records,
                pooled_identity or [],
                scope,
                run=union_run,
                union=union_run | pooled,
                engine=engine,
                tol_eV=thresholds.endpoint_tol_ev,
            )
    blocked = sorted(
        record_blocked
        + ([seed_blk] if seed_blk else [])
        + ([union_blk] if union_blk else [])
        + (["engine:stale"] if stale_engine else [])
    )
    rows = trust_gate.gate_rows(records, scope, thresholds, results, engine=engine)
    rows.append(
        trust_gate.seed_row(
            records,
            engine=engine,
            declared=results.get("seeds"),
            pooled=pooled,
            tier=tier,
            lookup_failed=seed_lookup_failed,
            settings=trust_gate.gate_settings(),
        )
    )
    seed_execution = trust_gate.seed_execution_note(meta)
    rows[-1]["input"] += f" · {seed_execution}"

    graph = meta.get("graph") or {}
    root, target = _roots(meta)
    rl = analysis.rate_limiting(graph, root, target)
    rl_std = rl.get("std") if rl else None
    barrier = (candidate or {}).get("barrier")
    if not isinstance(barrier, int | float) or isinstance(barrier, bool):
        barrier = meta.get("rate_Ea")
    barrier = (
        float(barrier)
        if isinstance(barrier, int | float) and not isinstance(barrier, bool)
        else None
    )
    low_conf = bool(
        (candidate or {}).get("barrier_low_confidence", meta.get("low_confidence"))
    )
    rows += trust_gate.precis_guard_rows(
        candidate,
        barrier_ea=barrier,
        rate_limit_std=(
            float(rl_std)
            if isinstance(rl_std, int | float) and not isinstance(rl_std, bool)
            else None
        ),
        low_confidence=low_conf,
        thresholds=thresholds,
        engine=engine,
        current_engine=current_engine,
    )

    head = [
        " · ".join(
            b
            for b in (
                f"gate · {pw_handle or 'pathway'}",
                f"candidate {candidate_handle}" if candidate_handle else "",
                ", ".join(str(m) for m in results.get("models") or [])
                or str(results.get("backend") or ""),
                f"seeds {results['seeds']}" if results.get("seeds") else "",
                f"engine {meta['autocatpath_version']}"
                if meta.get("autocatpath_version")
                else "",
                (
                    f"tier {(candidate or {}).get('barrier_fidelity') or (candidate or {}).get('tier')}"
                    if (candidate or {}).get("barrier_fidelity")
                    or (candidate or {}).get("tier")
                    else ""
                ),
            )
            if b
        )
    ]

    stored_summary = results.get("trust_summary")
    stored = (stored_summary if isinstance(stored_summary, dict) else {}).get(
        "barrier"
    ) or {}
    stored_blocked = [str(s) for s in stored.get("blocked_by") or []]
    available = stored.get("available")
    if isinstance(available, bool):
        verdict = "PASS" if available else "BLOCKED"
    else:
        verdict = "BLOCKED" if blocked else "PASS"
    # The precis-side guards (seed independence, absurd magnitude, twin
    # disagreement) gate a harvested barrier on top of the engine verdict
    # — a failed one blocks even when the engine's records were clean.
    if any(r["verdict"] == "fail" for r in rows if r["gate"].endswith("(precis)")):
        verdict = "BLOCKED"
    if seed_lookup_failed:
        # item 10: an unverifiable sibling pool never reads as a pass,
        # even when the stored summary is clean.
        verdict = "BLOCKED"
    ea_row = next((r for r in rows if r["gate"] == "endpoint_agreement"), None)
    # R1: the endpoint_agreement row reflects the union replay — a
    # union disagreement is a real fail and forces BLOCKED even when the
    # engine's own records were clean; a vacuous own check that the union
    # answered renders as the union's pass, never the bare not-run.
    union_threshold = f"tol {thresholds.endpoint_tol_ev:g} eV across the sibling union"
    if union_blk is not None:
        verdict = "BLOCKED"
        if ea_row is not None:
            ea_row.update(
                verdict="fail",
                input=union_input,
                threshold=union_threshold,
                blocking=1,
            )
    elif union_input and ea_row is not None and ea_row["verdict"] == "not-run":
        ea_row.update(
            verdict="pass",
            input=union_input,
            threshold=union_threshold,
            blocking=0,
        )
    if verdict == "PASS" and ea_row is not None and ea_row["verdict"] == "not-run":
        verdict += f" (vacuous: endpoint agreement not run — {ea_row['input']})"
    assurance, assurance_reasons = trust_gate.barrier_assurance(
        rows,
        trusted=verdict.startswith("PASS"),
        records=records,
        scope=scope,
        engine=engine,
    )
    strict_verdict = verdict
    if seed_lookup_failed or available is False or union_blk is not None:
        assurance = "FAIL"
    verdict = strict_verdict if assurance == "PASS" else assurance
    if assurance == "WARN":
        verdict += " ≈ " + ", ".join(assurance_reasons)
    replay = (
        "replay agrees with stored trust_summary"
        if sorted(stored_blocked) == record_blocked
        else (
            "replay DISAGREES with stored trust_summary — "
            f"replay-only: {sorted(set(record_blocked) - set(stored_blocked)) or '—'} · "
            f"stored-only: {sorted(set(stored_blocked) - set(record_blocked)) or '—'}"
        )
    )
    head.append(
        f"verdict: {verdict} · {len(record_blocked)} fatal on-route fails"
        + (f" · {seed_blk} {seed_execution}" if seed_blk else f" · {seed_execution}")
        + f" · {replay}"
    )
    # The named credit anchor (gr543165 ruling): pathway id + the gate
    # rows that passed + the seed set — a barrier is credited only
    # through it. A reproducible second basin stays creditable
    # ("credit the lower basin"): the anchor names which gate it
    # overrides and which seeds stayed in the minimum basin.
    anchor_run = trust_gate.run_seeds(
        records, engine=engine, declared=results.get("seeds")
    )
    union_seeds = (anchor_run | pooled) if anchor_run is not None else None
    repro, _basin_detail, lower_seeds = trust_gate.second_basin(
        [*records, *(pooled_identity or [])], scope, engine=engine
    )
    anchor = trust_gate.trust_anchor(
        rows,
        pathway=pw_handle or "pathway",
        seeds=union_seeds,
        creditable={"endpoint_agreement"} if repro else (),
    )
    if anchor is not None:
        anchor_line = (
            f"anchor: {anchor['pathway']} · gates "
            f"{', '.join(anchor['gates'])} · seeds {anchor['seeds']}"
        )
        if anchor["over"]:
            anchor_line += (
                f" · credited over {', '.join(anchor['over'])} "
                f"(lower basin, seeds {sorted(lower_seeds)})"
            )
        head.append(anchor_line)
    else:
        failed_gates = [
            str(r["gate"])
            for r in rows
            if r.get("verdict") == "fail" and r.get("blocking") != "—"
        ]
        head.append(
            "anchor: none — no credit ("
            + (
                f"{', '.join(failed_gates)} failed"
                if failed_gates
                else "no passing gates / unprovable seed set"
            )
            + ")"
        )
    if rl and rl.get("ea") is not None:
        step_label = str(rl["step"]).replace("→", "->")
        by_seed = sorted(
            (
                (r.get("seed"), (r.get("evidence") or {}).get("barrier_eV"))
                for r in records
                if r.get("check") == "saddle_verified" and r.get("step") == step_label
            ),
            key=lambda t: (t[0] is None, t[0]),
        )
        seed_bits = " · ".join(
            f"s{s} {e:g}" for s, e in by_seed if isinstance(e, int | float)
        )
        flag = "  [LOW CONFIDENCE]" if rl.get("low_confidence") else ""
        head.append(
            f"rate-limiting: {step_label} · Ea {_b(rl.get('ea'))} ± {_ea_or_na(rl.get('std'))} eV{flag}"
            + (f" · by seed: {seed_bits}" if seed_bits else "")
        )
    elif rl:
        head.append("rate-limiting: n/a — no computed barrier on the route")
    head.append("")
    head.append(
        toon.dump(rows, schema=["gate", "verdict", "input", "threshold", "blocking"])
    )
    if blocked:
        head.append("")
        head.append("blocked_by: " + " · ".join(blocked))

    erows, folded = trust_gate.endpoint_rows(records, scope, engine=engine)
    head += ["", "## endpoint agreement"]
    if erows:
        head.append(
            toon.dump(
                erows,
                schema=[
                    "state",
                    "seed",
                    "e_eV",
                    "Δ meV",
                    "min",
                    "fingerprint",
                    "verdict",
                ],
            )
        )
    if folded:
        head.append(f"({folded} route states agree across seeds — one basin each)")
    if not erows and not folded:
        head.append("no endpoint_identity records on the route.")
    # The methodology's prescribed action per failed fault family
    # (gr543165): reproducible second basin → credit the lower basin,
    # else re-place endpoints; saddle_verified → CI-NEB rerun + one
    # imaginary mode; detachment → stop; seed registration → a
    # pipeline-bug gripe.
    for fam in trust_gate.failed_families(rows):
        act = trust_gate.family_action(
            fam, [*records, *(pooled_identity or [])], scope, engine=engine
        )
        if act is not None:
            head += ["", f"next action ({act['family']}): {act['detail']}"]
    if seed_blk and not seed_lookup_failed:
        run = (
            trust_gate.run_seeds(records, engine=engine, declared=results.get("seeds"))
            or set()
        )
        hi = max(run | pooled, default=-1)
        nxt = sorted(run | {hi + 1, hi + 2})
        head += [
            "",
            f"next: {render_verb('put', 'structure', id=str(candidate_handle or '<st>'), mode='rerun', seeds=nxt)}"
            " — ≥2 fresh seed numbers give endpoint_agreement independent "
            "basins to compare (a seed an earlier sibling ran is a repeat)",
        ]
    return "\n".join(head)


def gate_verdict(
    meta: dict[str, Any],
    *,
    candidate_meta: dict[str, Any] | None = None,
    pooled_seeds: set[int] | None = None,
    pooled_identity: list[dict[str, Any]] | None = None,
    seed_lookup_failed: bool = False,
) -> tuple[str, str]:
    """The compact trust-gate verdict behind ``view='compare'``'s ``gate``
    column (gr592278) — the gripe's ``conf=ok`` rows were gate-BLOCKED on
    view='trust', and an agent picking candidates off the table had no way
    to see it. The same replay view='trust' runs — the record gate, pooled
    seed independence, the union endpoint-agreement replay, engine
    staleness, the precis-side guards — reduced to ``(verdict, why)`` with
    ``verdict ∈ pass | blocked | n/a``. ``n/a`` = the pathway predates
    trust records (or carries none); a sibling-lookup failure blocks
    (review item 10: an unverifiable pool never reads as a pass).

    One deliberate difference from view='trust': the stored verdict wins
    there verbatim, here a stored ``available=true`` the record replay
    contradicts reads ``blocked`` — the column is a candidate-picker, so
    it fails closed. ``why`` collapses the blockers to ``n×<check>``
    families plus the synthetic ids (``engine:stale``, ``seeds:…``,
    ``endpoint:union-…``) for the table cell.
    """
    from precis.quest.compute import _autocatpath_current_version, _pathway_tier
    from precis.utils import trust_gate

    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    if results.get("trust_schema") not in (1, 2):
        return "n/a", "pre-trust-schema"
    records = [r for r in (results.get("trust") or []) if isinstance(r, dict)]
    if not records:
        return "n/a", "no trust records"
    engine = meta.get("autocatpath_version")
    engine = engine if isinstance(engine, str) and engine else None
    current_engine = _autocatpath_current_version()
    tier = _pathway_tier(meta)
    pooled = pooled_seeds or set()
    scope = trust_gate.route_scope(results)
    thresholds = trust_gate.thresholds_from(records, meta.get("config"))
    blocked: list[str] = list(
        trust_gate.replay_barrier_gate(records, scope, engine=engine)
    )
    seed_blk = (
        "seeds:lookup-failed"
        if seed_lookup_failed
        else trust_gate.seed_blocker(
            records,
            engine=engine,
            declared=results.get("seeds"),
            pooled=pooled,
            tier=tier,
            settings=trust_gate.gate_settings(),
        )
    )
    if seed_blk:
        blocked.append(seed_blk)
    if tier == "neb" and pooled and seed_blk is None and not seed_lookup_failed:
        # round-2 R1: pooled seeds must also AGREE at the endpoints —
        # the same union replay view='trust' runs.
        union_run = trust_gate.run_seeds(
            records, engine=engine, declared=results.get("seeds")
        )
        if union_run is not None:
            union_blk, _input = trust_gate.endpoint_union_blocker(
                records,
                pooled_identity or [],
                scope,
                run=union_run,
                union=union_run | pooled,
                engine=engine,
                tol_eV=thresholds.endpoint_tol_ev,
            )
            if union_blk is not None:
                blocked.append(union_blk)
    rl = analysis.rate_limiting(meta.get("graph") or {}, *_roots(meta))
    rl_std = rl.get("std") if rl else None
    barrier = (candidate_meta or {}).get("barrier")
    if not isinstance(barrier, int | float) or isinstance(barrier, bool):
        barrier = meta.get("rate_Ea")
    low_conf = bool(
        (candidate_meta or {}).get("barrier_low_confidence", meta.get("low_confidence"))
    )
    guard_rows = trust_gate.precis_guard_rows(
        candidate_meta,
        barrier_ea=(
            float(barrier)
            if isinstance(barrier, int | float) and not isinstance(barrier, bool)
            else None
        ),
        rate_limit_std=(
            float(rl_std)
            if isinstance(rl_std, int | float) and not isinstance(rl_std, bool)
            else None
        ),
        low_confidence=low_conf,
        thresholds=thresholds,
        engine=engine,
        current_engine=current_engine,
    )
    guard_fail = sorted(
        str(r["gate"]).removesuffix(" (precis)")
        for r in guard_rows
        if r.get("verdict") == "fail"
    )
    blocked.extend(guard_fail)
    stored_summary = results.get("trust_summary")
    stored = (stored_summary if isinstance(stored_summary, dict) else {}).get(
        "barrier"
    ) or {}
    available = stored.get("available")
    if isinstance(available, bool):
        verdict = "pass" if available else "blocked"
        if available and blocked:
            # stored claims clean, the replay says otherwise — a picker
            # fails closed (view='trust' prints this as DISAGREES).
            verdict = "blocked"
    else:
        verdict = "blocked" if blocked else "pass"
    if guard_fail or seed_lookup_failed:
        verdict = "blocked"
    check_by_id = {
        str(r.get("id")): str(r.get("check"))
        for r in records
        if r.get("id") is not None
    }
    counts: dict[str, int] = {}
    for bid in blocked:
        name = check_by_id.get(bid, bid)
        counts[name] = counts.get(name, 0) + 1
    why = " · ".join(
        f"{n}×{name}" if n > 1 else name for name, n in sorted(counts.items())
    )
    return verdict, why


def row_anchor(
    meta: dict[str, Any],
    *,
    candidate_meta: dict[str, Any] | None = None,
    pooled_seeds: set[int] | None = None,
    pooled_identity: list[dict[str, Any]] | None = None,
    seed_lookup_failed: bool = False,
) -> str:
    """The row's named credit anchor for ``view='compare'`` (td625117
    review of the gate column: the table footnote pointed at view='trust'
    for the anchor — one lookup per row, and it supplied nothing). The
    exact computation view='trust' headlines: the record gate rows + seed
    row + precis-side guards, the union endpoint replay mutating the
    ``endpoint_agreement`` row, then :func:`trust_gate.trust_anchor` over
    the pooled union seed set. ``n/a`` mirrors the gate column for
    pre-trust-schema rows; a blocked row reads ``no credit (…)`` naming
    the failed gates; a sibling-lookup failure reads ``no credit (seed
    pool unverifiable)`` — an unprovable pool never anchors credit, and
    the cell is never blank."""
    from precis.quest.compute import _autocatpath_current_version, _pathway_tier
    from precis.utils import trust_gate

    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    if results.get("trust_schema") not in (1, 2):
        return "n/a"
    records = [r for r in (results.get("trust") or []) if isinstance(r, dict)]
    if not records:
        return "n/a"
    engine = meta.get("autocatpath_version")
    engine = engine if isinstance(engine, str) and engine else None
    tier = _pathway_tier(meta)
    pooled = pooled_seeds or set()
    scope = trust_gate.route_scope(results)
    thresholds = trust_gate.thresholds_from(records, meta.get("config"))
    rows = trust_gate.gate_rows(records, scope, thresholds, results, engine=engine)
    rows.append(
        trust_gate.seed_row(
            records,
            engine=engine,
            declared=results.get("seeds"),
            pooled=pooled,
            tier=tier,
            lookup_failed=seed_lookup_failed,
            settings=trust_gate.gate_settings(),
        )
    )
    rl = analysis.rate_limiting(meta.get("graph") or {}, *_roots(meta))
    rl_std = rl.get("std") if rl else None
    barrier = (candidate_meta or {}).get("barrier")
    if not isinstance(barrier, int | float) or isinstance(barrier, bool):
        barrier = meta.get("rate_Ea")
    low_conf = bool(
        (candidate_meta or {}).get("barrier_low_confidence", meta.get("low_confidence"))
    )
    rows += trust_gate.precis_guard_rows(
        candidate_meta,
        barrier_ea=(
            float(barrier)
            if isinstance(barrier, int | float) and not isinstance(barrier, bool)
            else None
        ),
        rate_limit_std=(
            float(rl_std)
            if isinstance(rl_std, int | float) and not isinstance(rl_std, bool)
            else None
        ),
        low_confidence=low_conf,
        thresholds=thresholds,
        engine=engine,
        current_engine=_autocatpath_current_version(),
    )
    # The union endpoint replay mutates the endpoint_agreement row exactly
    # as view='trust' does before the anchor judges it (a vacuous own
    # check the union answered passes; a union disagreement fails).
    if tier == "neb" and pooled and not seed_lookup_failed:
        union_run = trust_gate.run_seeds(
            records, engine=engine, declared=results.get("seeds")
        )
        if union_run is not None:
            union_blk, union_input = trust_gate.endpoint_union_blocker(
                records,
                pooled_identity or [],
                scope,
                run=union_run,
                union=union_run | pooled,
                engine=engine,
                tol_eV=thresholds.endpoint_tol_ev,
            )
            ea_row = next((r for r in rows if r["gate"] == "endpoint_agreement"), None)
            union_threshold = (
                f"tol {thresholds.endpoint_tol_ev:g} eV across the sibling union"
            )
            if union_blk is not None:
                if ea_row is not None:
                    ea_row.update(
                        verdict="fail",
                        input=union_input,
                        threshold=union_threshold,
                        blocking=1,
                    )
            elif union_input and ea_row is not None and ea_row["verdict"] == "not-run":
                ea_row.update(
                    verdict="pass",
                    input=union_input,
                    threshold=union_threshold,
                    blocking=0,
                )
    if seed_lookup_failed:
        return "no credit (seed pool unverifiable)"
    anchor_run = trust_gate.run_seeds(
        records, engine=engine, declared=results.get("seeds")
    )
    union_seeds = (anchor_run | pooled) if anchor_run is not None else None
    repro, _basin_detail, lower_seeds = trust_gate.second_basin(
        [*records, *(pooled_identity or [])], scope, engine=engine
    )
    anchor = trust_gate.trust_anchor(
        rows,
        pathway="pathway",
        seeds=union_seeds,
        creditable={"endpoint_agreement"} if repro else (),
    )
    if anchor is None:
        failed_gates = [
            str(r["gate"])
            for r in rows
            if r.get("verdict") == "fail" and r.get("blocking") != "—"
        ]
        return (
            "no credit ("
            + (
                ", ".join(failed_gates)
                if failed_gates
                else "no passing gates / unprovable seed set"
            )
            + ")"
        )
    cell = f"gates {', '.join(anchor['gates'])} · seeds {anchor['seeds']}"
    if anchor["over"]:
        cell += (
            f" · credited over {', '.join(anchor['over'])} "
            f"(lower basin, seeds {sorted(lower_seeds)})"
        )
    return cell


def potential_line(U: float) -> str:
    """The one-line CHE caveat every U-levered view leads with."""
    return (
        f"at U = {U:+.2f} V vs RHE — CHE: state energies shifted by n_H·eU; "
        "‡ barriers are U-independent (thermodynamic lever only, no solvation)"
    )


def analysis_text(
    meta: dict[str, Any],
    *,
    U: float | None = None,
    environment: Environment | None = None,
) -> str:
    """The analysis headline + tables; ``U`` (V vs RHE) re-levers the graph
    first (:func:`analysis.at_potential`) so span and the most endergonic
    route step are read at that potential."""
    graph = meta.get("graph") or {}
    root, target = _roots(meta)
    r = meta.get("results", {})
    n = r.get("n_samples", "?")
    models = ",".join(r.get("models", [])) or r.get("backend", "?")

    with_ph = environment is not None and "pH" in environment.electrochemical
    if environment is not None and environment.u_rhe is not None:
        U = environment.u_rhe
    if with_ph and U is None:
        from .environment import ph_analysis_potential

        U = ph_analysis_potential(meta)
    head = [f"{root} → {target}  ({models}, {n} samples)"]
    if U is not None:
        graph = analysis.at_potential(graph, U)
        head.append(potential_line(U))
    elif with_ph:
        head.append(
            "Potential not re-levered: graph has no n_H; using stored footing "
            "with potential-independent pH terms."
        )
    if with_ph and environment is not None:
        from .ph_terms import protonate_graph

        graph = protonate_graph(graph, environment, r)
        for edge, name, value in graph.get("ph_terms", []):
            head.append(f"graph term {name} ({edge}): {value:+.6f} eV")
        head.extend(graph.get("ph_notes", []))
    head.append("")
    rl = analysis.rate_limiting(graph, root, target)
    span = analysis.energetic_span(graph, root, target)
    if rl and rl["ea"] is not None:
        flag = "  [LOW CONFIDENCE]" if rl["low_confidence"] else ""
        head.append(
            f"rate-limiting: {rl['step']}   Ea = {_b(rl['ea'])} ± {_ea_or_na(rl['std'])} eV{flag}"
        )
        if rl["low_confidence"]:
            head.append(
                "  → spread exceeds tolerance; escalate this step's fidelity "
                "before trusting it."
            )
    elif rl:
        head.append("rate-limiting: n/a — no computed barrier on the route")
    at = f" at U = {U:+.2f} V" if U is not None else ""
    span_label = "n/a" if span is None else f"{_b(span)} eV"
    head.append(f"energetic span (whole-path apparent barrier){at}: {span_label}")
    # gr553328: the profile prices gases at its own table — a recorded
    # kinetics environment gets the one-line conditions note beside it.
    from precis.utils import pathway_conditions

    cond_note = pathway_conditions.conditions_note(meta)
    if cond_note:
        head.append(cond_note)
    if U is not None:
        step = analysis.most_endergonic_step(graph, root, target)
        if step is not None:
            head.append(
                f"most endergonic route step at U: {step['step']}   "
                f"ΔG = {step['delta_g']:+.2f} eV ({step['kind']} step)"
            )
    head.append(f"warnings: {_warnings_summary(meta)}   (view='warnings' for detail)")
    head.append("")

    ranked = analysis.barriers_ranked(graph)
    brows = [
        {
            "reaction": s["reaction"],
            **_barrier_cells(s["ea"], s["std"], s["conf"] == "low"),
        }
        for s in ranked
    ]
    head.append("barriers (descending):")
    head.append(toon.dump(brows, schema=["reaction", "Ea_eV", "std", "conf"]))

    sel = analysis.selectivity(graph, root, target)
    if len(sel) > 1:  # only meaningful when the root branches
        srows = [
            {
                "entry_step": s["entry_step"],
                "entry_Ea": _b(s["entry_ea"]),
                "role": "target-path" if s["on_target_path"] else "competing",
            }
            for s in sel
        ]
        head += [
            "",
            "selectivity (first steps out of root, lowest entry wins):",
            toon.dump(srows, schema=["entry_step", "entry_Ea", "role"]),
        ]
    if with_ph:
        from .staircase_routes import render_staircase, routes_from_results

        sr = routes_from_results(
            r, engine_version=meta.get("autocatpath_version"), environment=environment
        )
        head.extend(["", render_staircase(sr, r, u_rhe=U if U is not None else 0.0)])
    return "\n".join(head)


def step_view(meta: dict[str, Any], pw_handle: str, edge: dict[str, Any]) -> str:
    """Focused single-step view for a ``pw<id>~<source>→<target>`` selector
    (Simulation step deep-links, me690849).
    ``edge`` is one row of ``meta['graph']['links']`` — see
    :func:`precis.utils.reaction_graph._reaction_edges` for the shape."""
    refs = meta.get("structure_refs") or {}
    source, target = edge["source"], edge["target"]
    row = {
        "reaction": f"{source}→{target}",
        **_barrier_cells(
            edge.get("barrier"), edge.get("barrier_std"), edge.get("low_confidence")
        ),
        "dE_eV": _e(edge.get("delta_e")),
        "kind": edge.get("kind") or "reaction",
    }
    table = toon.dump(
        [row], schema=["reaction", "Ea_eV", "std", "dE_eV", "conf", "kind"]
    )
    lines = [f"step {pw_handle}~{row['reaction']}", table]
    a, b = _structure_handle(refs, source), _structure_handle(refs, target)
    if a or b:
        lines.append(f"structures: {a or '?'} → {b or '?'}")
        lines.append(_structure_hint("structures", "each side's (source→target)"))
    return "\n".join(lines)


# ── microkinetics digest (Eyring rates, honest v1) ───────────────────────
# CODATA-adjacent constants — good enough for an order-of-magnitude digest,
# not a metrology claim.
_KB_EV_PER_K = 8.617e-5  # Boltzmann constant, eV/K
_H_EV_S = 4.136e-15  # Planck constant, eV·s


def _eyring_rate(barrier_eV: Any, T_k: float = 300.0) -> float:
    """Eyring transition-state-theory rate constant k = (k_B·T/h)·exp(−Ea/k_B·T)
    for an electronic barrier (no ZPE/entropy correction — see the caveat line
    in :func:`kinetics_text`). ``float('nan')`` for a missing barrier, so
    downstream formatting renders '—' instead of raising."""
    if barrier_eV is None:
        return float("nan")
    kt = _KB_EV_PER_K * T_k
    try:
        return (kt / _H_EV_S) * math.exp(-float(barrier_eV) / kt)
    except (OverflowError, ValueError):
        return float("nan")


def _ea_str(x: Any) -> str:
    return "—" if x is None else f"{float(x):.2f}"


def _rate_str(x: float) -> str:
    return "—" if math.isnan(x) else f"{x:.2e}"


#: ``mf_status.state_err`` above this (ln-coverage step of the last
#: iteration) = the steady state did not settle — the engine's own
#: ``autocatpath.mkm._STATE_TOL``, where it warns. Mirrors
#: ``precis_web.pathway_kinetics._STATE_SETTLED_TOL``.
_STATE_SETTLED_TOL = 1e-4


def _mf_reading(
    v2: dict[str, Any],
) -> tuple[str | None, float | None, list[tuple[str, str]]]:
    """``(failure, state_err, failed_observables)`` of the record's
    mean-field solve: ``v2['mf_status']`` when the engine stamped it, else
    the warnings (``mean-field MKM failed (…)`` / ``mean-field observable
    <name> failed (…)``) of a stored record. ``state_err`` is ``None``
    unless the solve returned unsettled."""

    def _clean(msg: str) -> str:
        return re.sub(r"^\w*Error:\s*(?:mkm:\s*)?", "", msg).strip()

    st = v2.get("mf_status")
    if isinstance(st, dict):
        failure = None
        if st.get("ok") is False:
            failure = _clean(str(st.get("reason") or "")) or "unknown error"
        err = st.get("state_err")
        state_err = (
            float(err)
            if isinstance(err, (int, float))
            and math.isfinite(err)
            and err > _STATE_SETTLED_TOL
            else None
        )
        listed = st.get("failed_observables")
        found = [
            (str(o["name"]), str(o.get("reason") or ""))
            for o in (listed if isinstance(listed, list) else [])
            if isinstance(o, dict) and o.get("name")
        ]
        return failure, state_err, found
    warned: str | None = None
    parsed: list[tuple[str, str]] = []
    for w in v2.get("warnings") or []:
        if warned is None and (
            m := re.search(r"mean-field MKM failed \((.*)\)", str(w))
        ):
            warned = _clean(m.group(1))
        elif m := re.search(r"mean-field observable (\S+) failed \((.*)\)", str(w)):
            parsed.append((m.group(1), m.group(2).strip()))
    return warned, None, parsed


def _v2_status_lines(v2: dict[str, Any], product: str | None) -> list[str]:
    """The v2 solve's status ahead of any v1 detail: which rung of the ranked
    ladder (KMC median > MF > chain) produced the TOF, the mean-field
    failure reason pulled from the record's warnings, a non-positive TOF
    called what it is, the legacy-environment flag, ``bep_flux_share`` and
    an unknown target selectivity. The web panel re-derives the same
    reading (``precis_web.pathway_kinetics._v2_solve``)."""

    def _f(x: Any) -> float | None:
        return float(x) if isinstance(x, (int, float)) and math.isfinite(x) else None

    med = _f((v2.get("tof_kmc") or {}).get("median"))
    mf, chain = _f(v2.get("tof_mf")), _f(v2.get("tof_chain"))
    if med is not None and med > 0:
        rung, tof = "kmc", med
    elif mf is not None:
        rung, tof = "mf", mf
    elif chain is not None:
        rung, tof = "chain", chain
    else:
        rung, tof = "none", None
    failure, state_err, failed_obs = _mf_reading(v2)
    if failure is not None and rung != "mf":
        head = f"mean-field solve failed: {failure or 'unknown error'}" + (
            f" — showing {rung} estimate" if rung != "none" else " — no TOF estimate"
        )
    else:
        head = f"TOF from the {rung} rung" if rung != "none" else "no TOF on record"
    out = [f"v2 solve: {head}"]
    # gr559294: a classified negative tof_mf (mf_status.tof_sign, engine
    # >= the tof_sign cut) reads as its plain-words class, not a bare
    # "not a rate"; the sinks/sources detail rides the line below. Absent
    # on any older record — nothing changes there.
    sign = tof_sign(v2)
    if tof is not None:
        neg = (
            ""
            if tof > 0
            else f" — {tof_sign_label(sign)}"
            if rung == "mf" and sign is not None
            else " — no positive steady state, not a rate"
        )
        out.append(f"TOF ({rung}) = {_num_str(tof)}{neg}")
    if sign is not None and rung != "mf":
        out.append(f"tof_mf classified: {tof_sign_label(sign)}")
    if sign is not None and (detail := tof_sign_detail(sign)):
        out.append(detail)
    if state_err is not None:
        out.append(
            f"state not fully settled: ln-coverage step {state_err:.2g} — "
            "treat TOF as order-of-magnitude"
        )
    if failed_obs:
        out.append(
            "failed observables: "
            + "; ".join(f"{n} ({r})" if r else n for n, r in failed_obs)
        )
    if (v2.get("environment") or {}).get("legacy"):
        out.append("no pressures stated — gases priced at 1 bar reference")
    share = _f(v2.get("bep_flux_share"))
    if share is not None:
        out.append(f"bep_flux_share = {share:g} (BEP-priced fraction of target flux)")
    raw_sel = v2.get("selectivity")
    sel: dict[str, Any] = raw_sel if isinstance(raw_sel, dict) else {}
    if product and _f(sel.get(product)) is None:
        out.append(f"selectivity to {product}: unknown (not on the record)")
    return out


def kinetics_text(meta: dict[str, Any], T_k: float = 300.0) -> str:
    """Microkinetics digest for a computed pathway (Simulation step deep-links,
    me690849): Eyring rates + residence times +
    the largest electronic barrier, so a dossier can cite ``pw<id>~<label>``.
    A barrier maximum alone cannot establish rate control of the solved cycle.

    Without a solve record the view is honest v1 only: no steady-state
    coverages, no degree-of-rate-control — both need a full microkinetic
    solve (site balance, reverse rates) this view does not attempt; faking
    them would be worse than not having them. When the aggregate's solve
    record is present (``results.kinetics_v2``, the v1 ``results.kinetics``
    block filling what the record lacks, engine >= 0.33) the record leads —
    environment, Q/K, per-site-class coverages, reaction orders per gas,
    per-transition reversibility and degree of rate control read verbatim
    off it (:func:`_solve_lines`), closing on pointers to ``view='tpd'``
    and ``view='kinetics-sweep'`` — and the Eyring table follows below as
    the per-edge rate digest and ``pw<id>~<label>`` citation source.

    ``T_k`` tracks the recorded environment: the kinetics solve's own T
    (:func:`precis.utils.pathway_conditions.kinetics_environment`), else the
    profile/span's T (:func:`precis.utils.pathway_conditions.profile_conditions`),
    else the ``300.0`` default — the caller never overrides it today.
    """
    from precis.quest.compute import _autocatpath_current_version
    from precis.utils import trust_gate

    env = pathway_conditions.kinetics_environment(meta.get("results") or {})
    resolved_t = env.get("T") if env else None
    if resolved_t is None:
        resolved_t = pathway_conditions.profile_conditions(meta).get("T")
    if resolved_t is not None:
        T_k = resolved_t

    graph = meta.get("graph") or {}
    root, target = _roots(meta)
    path = analysis.reaction_path(graph, root, target)
    steps = analysis._path_steps(graph, path) or analysis._reaction_edges(graph)

    rows = []
    for e in steps:
        ea = e.get("barrier")
        k = _eyring_rate(ea, T_k)
        tau = 1.0 / k if k == k and k > 0 else float("nan")  # k==k rejects nan
        rows.append(
            {
                "reaction": f"{e['source']}→{e['target']}",
                "Ea_eV": _ea_str(ea),
                "k_f_/s": _rate_str(k),
                "tau_s": _rate_str(tau),
                "conf": _conf(
                    e.get("low_confidence"),
                    known=analysis._finite_or_none(ea) is not None,
                ),
            }
        )
    table = toon.dump(rows, schema=["reaction", "Ea_eV", "k_f_/s", "tau_s", "conf"])

    results = meta.get("results") or {}
    v2 = results.get("kinetics_v2")
    v2_rec = v2 if isinstance(v2, dict) else None
    lines = []
    engine = trust_gate.kinetics_engine_version(meta)
    current_engine = _autocatpath_current_version()
    if engine and current_engine:
        status = (
            "stale"
            if trust_gate.engine_version_stale(engine, current_engine)
            else "current"
        )
        lines.append(f"kinetics engine {engine} ({status}; current {current_engine})")
    if v2_rec is not None:
        lines += [
            *_v2_status_lines(v2_rec, results.get("target") or target),
            "",
        ]

    # The per-edge Eyring digest — kept below the record block as the only
    # per-edge rate table and the pw<id>~<label> citation source.
    eyring = [
        f"{root} → {target} — microkinetics (Eyring TST, T = {T_k:.0f} K)",
        "",
        table,
        "",
    ]
    rl = analysis.rate_limiting(graph, root, target)
    if rl:
        k_rl = _eyring_rate(rl["ea"], T_k)
        tau_rl = 1.0 / k_rl if k_rl == k_rl and k_rl > 0 else float("nan")
        flag = "  [LOW CONFIDENCE]" if rl["low_confidence"] else ""
        eyring.append(
            f"Rate-limiting step: {rl['step']} (Ea = {_ea_str(rl['ea'])} eV, "
            f"τ ≈ {_rate_str(tau_rl)} s){flag}"
        )
        eyring.append("")
    prefactor = _KB_EV_PER_K * T_k / _H_EV_S
    eyring.append(
        "Barriers are electronic (NEB, no ZPE/entropy). Eyring pre-exponential "
        f"A = k_B·T/h ≈ {prefactor:.1e} /s at {T_k:.0f} K; residence times "
        "ignore reverse reactions and surface-coverage effects."
    )
    kin = results.get("kinetics")
    drc_record = kin if isinstance(kin, dict) else {}
    # D8 reader flip: the v2 record answers first; the v1 block fills what
    # the record lacks (``environment_basis``, ``product`` — it holds
    # neither) through a shallow merge — a v1 value survives only where the
    # record's own is absent (``None`` fields never erase).
    if v2_rec is not None:
        merged = dict(kin) if isinstance(kin, dict) else {}
        merged.update({k: val for k, val in v2_rec.items() if val is not None})
        if isinstance(v2_rec.get("drc"), dict):
            drc_record = v2_rec
            # A v1 source stamp cannot establish provenance for v2 values.
            merged["drc_source"] = v2_rec.get("drc_source")
        else:
            # Nor can v2 provenance label sensitivities inherited from v1.
            merged["drc_source"] = (
                kin.get("drc_source") if isinstance(kin, dict) else None
            )
        # The record leads: environment, Q/K, coverages, orders,
        # reversibility, DRC and the view pointers, read off the record.
        lines += _solve_lines(
            merged,
            product=results.get("target") or target,
            drc_record=drc_record,
            v2=v2_rec,
        )
        lines += ["", *eyring]
    else:
        lines += eyring
        if isinstance(kin, dict):
            lines += [
                "",
                *_solve_lines(
                    kin,
                    product=results.get("target") or target,
                    drc_record=drc_record,
                ),
            ]
    # gr553328: the solve ran at its own environment — state it beside the
    # profile's gas pricing so the kT·ln(p/p°) difference is on the page.
    cond_note = pathway_conditions.conditions_note(meta)
    if cond_note:
        lines += ["", cond_note]
    return "\n".join(lines)


def tpd_text(meta: dict[str, Any]) -> str:
    """The D11 TPD comparison table (kinetics v2 slice 9, ``view='tpd'``):
    per adsorbate the compared reference (paper handle; ``null`` when the
    set holds none), beta, theta0, simulated vs reference T_p and FWHM,
    the status (matched | corrected | refused | mismatch | no_reference)
    with its reason, and every applied ``tpd_corrected`` offset with its
    sigma and base provenance — read off ``meta.results.kinetics_tpd``
    (the ``autocatpath_kinetics`` job's persist), never re-simulated."""
    results = meta.get("results") or {}
    tpd = results.get("kinetics_tpd")
    if not isinstance(tpd, dict):
        err = results.get("kinetics_tpd_error")
        return (
            f"TPD check failed: {err}"
            if isinstance(err, str) and err
            else "No TPD record on this pathway — the autocatpath_kinetics job "
            "(engine >= 0.39) runs the D11 check; this view renders its result."
        )
    records = tpd.get("tpd") or {}

    def _k(x: Any) -> str:
        """A temperature (K) to 0.1 K, a dash when absent."""
        return f"{x:.1f}" if isinstance(x, (int, float)) and math.isfinite(x) else "—"

    rows = [
        {
            "adsorbate": ads,
            "reference": rec.get("reference") or "null",
            "beta_K_s": rec.get("beta_K_s"),
            "theta0": rec.get("theta0"),
            "tp_sim_K": _k(rec.get("tp_sim_K")),
            "tp_ref_K": _k(rec.get("tp_ref_K")),
            "dT_p_K": _k(
                rec["tp_sim_K"] - rec["tp_ref_K"]
                if isinstance(rec.get("tp_sim_K"), (int, float))
                and isinstance(rec.get("tp_ref_K"), (int, float))
                else None
            ),
            "tp_corrected_K": _k(rec.get("tp_sim_corrected_K")),
            "fwhm_sim_K": _k(rec.get("fwhm_sim_K")),
            "fwhm_ref_K": _k(rec.get("fwhm_ref_K")),
            "status": rec.get("status"),
        }
        for ads, rec in sorted(records.items())
        if isinstance(rec, dict)
    ]
    schema = [
        "adsorbate",
        "reference",
        "beta_K_s",
        "theta0",
        "tp_sim_K",
        "tp_ref_K",
        "dT_p_K",
        "tp_corrected_K",
        "fwhm_sim_K",
        "fwhm_ref_K",
        "status",
    ]
    lines = [
        f"TPD check (D11) — reference family {tpd.get('family') or 'none (every reference null)'};"
        f" provider {tpd.get('provider')}; corrections {tpd.get('corrections_version')}",
        "",
        toon.dump(rows, schema=schema)
        if rows
        else "(no adsorbate desorbs from a bare state)",
        "",
    ]
    for ads, rec in sorted(records.items()):
        if isinstance(rec, dict) and rec.get("reason"):
            lines.append(f"{ads}: {rec.get('status')} — {rec['reason']}")
    for ads, off in sorted((tpd.get("offsets") or {}).items()):
        lines.append(
            f"{ads}: offset {off.get('offset_eV'):+.3f} ± {off.get('offset_sigma_eV'):.3f} eV "
            f"({off.get('provenance')} over {off.get('base_provenance')}; reference "
            f"{off.get('reference')}, fit rows {', '.join(off.get('fit_rows') or [])})"
        )
    for w in tpd.get("warnings") or []:
        lines.append(f"warning: {w}")
    return "\n".join(lines).rstrip() + "\n"


def kinetics_sweep_text(meta: dict[str, Any]) -> str:
    """The (T, p_total) mean-field sweep digest for a computed pathway
    (kinetics v2 D8, ``view='kinetics-sweep'``): the per-point TOF grid,
    the named optimum, and the competitive coverage map of
    ``objective.competing`` — read straight off
    ``meta.results.kinetics_sweep`` (the ``autocatpath_kinetics`` job's
    persist), never re-solved here."""
    results = meta.get("results") or {}
    sweep = results.get("kinetics_sweep")
    if not isinstance(sweep, dict) or not sweep.get("points"):
        return "No kinetics_sweep record on this pathway — the verify-tier aggregate mints the autocatpath_kinetics job; this view renders its result."
    points = sweep.get("points") or []
    optimum = sweep.get("optimum") or {}
    target = sweep.get("target") or "product"

    def _star(coverages: Any) -> Any:
        """The min per-class vacancy of a point's ``coverages`` record."""
        if not isinstance(coverages, dict):
            return None
        stars = [v.get("*") for v in coverages.values() if isinstance(v, dict)]
        vals: list[float] = [x for x in stars if isinstance(x, (int, float))]
        return min(vals) if vals else None

    rows = [
        {
            "T_K": p.get("T"),
            "p_total": _num_str(p.get("p_total")),
            "tof_mf_/s": _num_str(p.get("tof_mf")),
            "min_star": _num_str(_star(p.get("coverages"))),
        }
        for p in points
        if isinstance(p, dict)
    ]
    lines = [
        f"(T, p_total) mean-field sweep — TOF({target}) per site per second",
        "",
        toon.dump(rows, schema=["T_K", "p_total", "tof_mf_/s", "min_star"]),
        "",
    ]
    if optimum and optimum.get("value") is not None:
        optimum_drc = optimum.get("drc")
        # Optimum.as_dict stores only drc_top, so its sum cannot be checked.
        has_drc_map = isinstance(optimum_drc, dict)
        top = ""
        if optimum.get("drc_top"):
            if not has_drc_map:
                top = f"; drc_top {optimum['drc_top']} (sum check not stored)"
            elif usable_rate_control(optimum_drc):
                top = f"; drc_top {optimum['drc_top']}"
        lines.append(
            f"Optimum: T = {_num_str(optimum.get('T'))} K, "
            f"p_total = {_num_str(optimum.get('p_total'))} bar "
            f"({optimum.get('objective', 'objective')} = "
            f"{_num_str(optimum.get('value'))})" + top
        )
        source = optimum.get("drc_source", sweep.get("drc_source"))
        if has_drc_map:
            lines.append(rate_control_note(source, optimum_drc))
        elif top:
            lines.append(rate_control_source_note(source))
    comp = sweep.get("competing") or {}
    comp_points = comp.get("points") or []
    pair = comp.get("pair") or []
    if comp_points:
        c_rows = [
            {
                "T_K": c.get("T"),
                "p_total": _num_str(c.get("p_total")),
                **{t: _num_str(c.get(t)) for t in pair},
                "star": _num_str(c.get("star")),
            }
            for c in comp_points
            if isinstance(c, dict)
        ]
        lines += [
            "",
            f"Competitive coverage ({' vs '.join(map(str, pair))}):",
            toon.dump(c_rows),
        ]
    # slice 5 (D7): the lattice KMC runs only at kmc_points — the only rows
    # with tof_kmc (90 % interval) and correlation_effect = log10(kmc/mf)
    kmc_points = [p for p in (sweep.get("kmc_points") or []) if isinstance(p, dict)]
    if kmc_points:
        k_rows = []
        no_turnover = False
        for p in kmc_points:
            raw = p.get("tof_kmc")
            kmc: dict[str, Any] = raw if isinstance(raw, dict) else {}
            unmeasured = all(kmc.get(k) == 0 for k in ("median", "p5", "p95"))
            no_turnover = no_turnover or unmeasured
            raw_acc = p.get("acceleration")
            acc: dict[str, Any] = raw_acc if isinstance(raw_acc, dict) else {}
            effect = p.get("correlation_effect")
            k_rows.append(
                {
                    "point": p.get("label"),
                    "T_K": p.get("T"),
                    "p_total": _num_str(p.get("p_total")),
                    "tof_mf_/s": _num_str(p.get("tof_mf")),
                    "tof_kmc_/s": (
                        "no measurement" if unmeasured else _num_str(kmc.get("median"))
                    ),
                    "kmc_p5": _num_str(None if unmeasured else kmc.get("p5")),
                    "kmc_p95": _num_str(None if unmeasured else kmc.get("p95")),
                    "corr_effect_dec": (
                        f"{effect:+.2f}"
                        if not unmeasured
                        and isinstance(effect, (int, float))
                        and math.isfinite(effect)
                        else "unavailable"
                    ),
                    # slice 6 (D6): which accelerator ran, and its trust
                    # diagnostics (amc_leak, tof_scaling_drift)
                    "accelerator": acc.get("accelerator")
                    or kmc.get("accelerator")
                    or "—",
                    "amc_leak": _num_str(acc.get("amc_leak")),
                    "drift_dec": _num_str(acc.get("tof_scaling_drift")),
                }
            )
        lines += [
            "",
            "Lattice KMC at kmc_points (90 % interval; correlation_effect = log10(tof_kmc/tof_mf), a diagnostic):",
            toon.dump(
                k_rows,
                schema=[
                    "point",
                    "T_K",
                    "p_total",
                    "tof_mf_/s",
                    "tof_kmc_/s",
                    "kmc_p5",
                    "kmc_p95",
                    "corr_effect_dec",
                    "accelerator",
                    "amc_leak",
                    "drift_dec",
                ],
            ),
        ]
        if no_turnover:
            lines.append(
                "KMC no measurement: no net target turnover inside the event budget; "
                "not a measured zero rate. correlation_effect is unavailable."
            )
    inhibitors = sweep.get("inhibitors") or []
    if inhibitors:
        lines += ["", "Inhibitors: " + ", ".join(map(str, inhibitors))]
    warnings = sweep.get("warnings") or []
    if warnings:
        lines += ["", "Warnings:"] + [f"- {w}" for w in warnings]
    return "\n".join(lines)


def _num_str(x: Any) -> str:
    """``x`` as ``1.23e-04``, or an em dash when it is not a finite number."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return "—"
    return f"{x:.2e}"


def _pressures_str(table: Any) -> str:
    if not isinstance(table, dict) or not table:
        return "—"
    return ", ".join(f"{g}={_num_str(p)}" for g, p in sorted(table.items()))


def _environment_line(env: dict[str, Any], basis: Any) -> str:
    """One line for the kinetics v2 environment the solve ran on (D1)."""
    gases = env.get("gases") or {}
    p_total = env.get("p_total")
    total = (
        f"{_num_str(p_total)} bar ({'stated' if env.get('p_total_stated') else 'derived'})"
        if isinstance(p_total, (int, float))
        else "—"
    )
    parts = [
        f"T = {env.get('T')} K",
        f"p_total = {total}",
        f"inputs {_pressures_str(gases.get('inputs'))}",
        f"outputs {_pressures_str(gases.get('outputs'))}",
    ]
    if gases.get("preset"):
        parts.append(f"preset {gases['preset']}")
    if env.get("legacy"):
        parts.append("legacy conditions (unlisted gases at the 1 bar reference)")
    else:
        parts.append(f"unlisted {gases.get('unlisted')}")
    if isinstance(basis, str) and basis:
        parts.append(f"basis {basis[:12]}")
    return "Environment: " + "; ".join(parts)


def _coverage_lines(coverages: Any) -> list[str]:
    """The v2 record's steady-state coverages θ, one row per site class and
    species — ``*`` is the vacant site (ruling me568628: the header names
    no model — MF gives DRC, KMC gives TOF and coverages). Classes rank
    by their largest θ, species by θ then name; ``None``/non-finite
    entries and emptied classes drop out. Nothing usable → the ``none on
    this record`` line, never silence."""
    classes: list[tuple[str, list[tuple[str, float]]]] = []
    if isinstance(coverages, dict):
        for cls, table in coverages.items():
            if not isinstance(table, dict):
                continue
            species = [
                (str(sp), float(v))
                for sp, v in table.items()
                if isinstance(v, (int, float))
                and not isinstance(v, bool)
                and math.isfinite(v)
            ]
            if species:
                species.sort(key=lambda kv: (-kv[1], kv[0]))
                classes.append((str(cls), species))
    if not classes:
        return ["Coverages: none on this record"]
    classes.sort(key=lambda c: (-c[1][0][1], c[0]))
    rows = [
        {"site_class": cls, "species": sp, "theta": format(v, ".3g")}
        for cls, species in classes
        for sp, v in species
    ]
    return [
        "Coverages (θ per site class; * = vacant site):",
        toon.dump(rows, schema=["site_class", "species", "theta"]),
    ]


def _order_lines(orders: Any) -> list[str]:
    """The v2 record's reaction orders per gas (the ``order_<gas>`` scalars
    the harvest lifts), gas-name order; ``None``/non-finite values drop
    out. Nothing usable → the ``none on this record`` line."""
    rows = []
    if isinstance(orders, dict):
        rows = [
            {"gas": str(g), "order": f"{float(v):+.2f}"}
            for g, v in sorted(orders.items(), key=lambda kv: str(kv[0]))
            if isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(v)
        ]
    if not rows:
        return ["Reaction orders: none on this record"]
    return [
        "Reaction orders:",
        toon.dump(rows, schema=["gas", "order"]),
    ]


def _solve_lines(
    kin: dict[str, Any],
    product: str | None = None,
    *,
    drc_record: dict[str, Any] | None = None,
    v2: dict[str, Any] | None = None,
) -> list[str]:
    """The steady-state solve's environment, Q/K and per-step reversibility
    (``results_json['kinetics_v2']`` — the v1 block's fields survive the
    caller's merge where the record lacks them); empty on an older solve
    that carries none of them.  ``product`` is the pathway target — the
    record itself holds no product field.  ``v2`` is the raw v2 record:
    given a dict, its coverages and reaction orders render between Q/K
    and reversibility — read off the record, not the merge, so a null v2
    field cannot fall through to a stale flat v1 value (v1's
    ``{"NO@fcc": 0.61}`` belongs to a different solve) — and the pointers
    to ``view='tpd'``/``view='kinetics-sweep'`` close the block."""
    out: list[str] = []
    env = kin.get("environment")
    if isinstance(env, dict):
        out.append(_environment_line(env, kin.get("environment_basis")))
    qk = kin.get("q_over_k")
    if isinstance(qk, (int, float)):
        out.append(
            f"Q/K (overall {kin.get('product') or product or 'product'} formation) = {_num_str(qk)}"
            " — 1 is equilibrium, ≪ 1 is driven forward"
        )
    if isinstance(v2, dict):
        out += ["", *_coverage_lines(v2.get("coverages"))]
        out += ["", *_order_lines(v2.get("orders"))]
    z = kin.get("reversibility")
    if isinstance(z, dict) and z:
        rows = [{"transition": name, "z_rev/fwd": _num_str(v)} for name, v in z.items()]
        out += [
            "",
            "Reversibility z = r⁻/r⁺ per transition (steady-state chain solve):",
            toon.dump(rows, schema=["transition", "z_rev/fwd"]),
        ]
    drc = kin.get("drc")
    if isinstance(drc, dict) and isinstance(drc.get("X_RC"), dict):
        drc = drc["X_RC"]
    if isinstance(drc, dict):
        if drc_record is None:
            drc_record = kin
        out += [
            "",
            rate_control_note(drc_record.get("drc_source"), drc, record=drc_record),
        ]
        if usable_rate_control(drc, record=drc_record):
            finite_drc = finite_rate_control(drc)
            out.append(
                toon.dump(
                    [
                        {"transition": name, "X_RC": _num_str(value)}
                        for name, value in finite_drc.items()
                    ],
                    schema=["transition", "X_RC"],
                )
            )
    if isinstance(v2, dict):
        out += [
            "",
            "TPD table: view='tpd'",
            "(T, p_total) sweep and optimum: view='kinetics-sweep'",
        ]
    return out


# ── cross-candidate compare (interleaved profile) ───────────────────────
#: The compare table's gate/conf footnotes (gr592278) — `gate` is the
#: trust-gate verdict replayed per row, `conf` is ONLY the rate-limiting
#: step's seed-spread verdict; naming that on the table is the fix for
#: agents reading `ok` as "this candidate passed the gate".
_GATE_LEGEND = (
    "# gate = trust-gate verdict, replayed per row like view='trust': "
    "pass | blocked (…) | n/a (pre-trust-schema). "
    '"gate": "pass" keeps only passing rows.'
)
_ANCHOR_LEGEND = (
    "# anchor = the row's named credit anchor (gr543165), computed per row "
    "like view='trust': gates credited · seed set — what a quest citing "
    "this row's barrier names. 'no credit (…)' names the blocking gates; "
    "n/a = pre-trust-schema."
)
_CONF_LEGEND = (
    "# conf = seed-spread verdict on the RATE-limiting step ONLY (ok = std "
    "within tol) — NOT the trust gate; a pathway can read conf=ok and "
    "still be gate-blocked. See gate."
)

#: Row marker for a candidate the U lever could not shift (pre-CHE run,
#: no n_H on its graph) — the paged compare response carries this on the
#: row itself instead of naming every slug in the fixed header (gr592637
#: review: an unbounded header list can exceed the response cap and deny
#: even a one-row page).
_UNSHIFTED_MARK = " [no n_H — unshifted]"


def compare_toon(
    candidates: list[dict[str, Any]],
    *,
    U: float | None = None,
    lens_args: dict[str, Any] | None = None,
    lens_call: Callable[[dict[str, Any]], str] | None = None,
) -> str:
    """Render the comparison as text for in-process readers."""
    return compare_response(
        candidates, U=U, lens_args=lens_args, lens_call=lens_call
    ).body


_LEGEND_BUDGET = 1200  # bytes of step legend in a paged compare header


def compare_response(
    candidates: list[dict[str, Any]],
    *,
    U: float | None = None,
    lens_args: dict[str, Any] | None = None,
    lens_call: Callable[[dict[str, Any]], str] | None = None,
) -> Response:
    """`candidates`: [{slug, lever, graph, root, target, candidate?, gate?,
    anchor?, ref_id?}]. Rows = candidates; ``candidate`` (optional,
    gr592665) is the ``st<N> <title>`` cell naming the structure the
    pathway ran on — '-' when unstamped; ``gate`` (optional, gr592278) is
    the row's trust-gate verdict cell ('n/a' when the caller supplies
    none); ``anchor`` (optional, td625117 review) is the row's credit
    anchor cell — gates credited + seed set, or 'no credit (…)' — the
    same anchor view='trust' headlines ('n/a' when the caller supplies
    none). When they share a network, columns interleave state(rel eV) +
    ‡(barrier Eₐ) along the reaction coordinate; always: gate, anchor,
    RATE (max step), SPAN, conf. Sorted by RATE ascending (best first).
    With ``U`` (V vs RHE) every CHE-stamped candidate is re-levered to
    that potential and the table ranks by SPAN at U instead (RATE is
    U-independent); a candidate without ``n_H`` stays unshifted — the
    legacy text output names it in the header, while the paged response
    marks the row itself (``cand`` cell) and keeps only the count in the
    header: an unbounded slug list in the fixed header could exceed the
    response cap and deny even a one-row page (gr592637 review).

    ``lens_args`` + ``lens_call`` (gr592637) put the rows through the
    server-side table lens — ``where``/``sort``/``columns``/``limit``/
    ``cursor`` — with a footer naming the matched count, the left-out
    aggregates and the exact next call; both ``None`` keeps the plain dump
    (unit-level compares). ``sort`` there names a column (``-RATE``); the
    default order stays RATE (SPAN at ``U``) best-first.

    Rows carry the RAW measurements — filtering, sorting and aggregation
    run on the numbers, never on the 2-dp display strings (a ``where`` like
    ``{'RATE': {'max': 0.122}}`` must see 0.121 and 0.124, not two 0.12s);
    rounding happens only in the display map at render time."""
    legends = "\n".join((_GATE_LEGEND, _ANCHOR_LEGEND, _CONF_LEGEND))

    def _display(
        rows: list[dict[str, Any]],
        cols: list[str],
        disp: Mapping[str, Callable[[Any], Any]],
    ) -> list[dict[str, Any]]:
        return [
            {c: (disp[c](r.get(c)) if c in disp else r.get(c)) for c in cols}
            for r in rows
        ]

    def _table(
        rows: list[dict[str, Any]],
        schema: list[str],
        header: str,
        disp: Mapping[str, Callable[[Any], Any]],
        step_legend: Mapping[str, str] | None = None,
    ) -> Response:
        if lens_args is None or lens_call is None:
            if step_legend is not None:
                header += "  ".join(step_legend.values()) + "\n"
            return Response(
                body=f"{header}{toon.dump(_display(rows, schema, disp), schema=schema)}\n{legends}"
            )
        spec = parse_lens_args(lens_args, columns=schema)
        if step_legend is not None:
            # The paged header sits outside the byte guard: list only the
            # steps of the selected columns and bound the text, so a wide
            # route cannot exhaust the budget even for columns=['cand'].
            chosen = [
                t
                for k, t in step_legend.items()
                if spec.columns is None or k in spec.columns
            ]
            line, used = "", 0
            for i, t in enumerate(chosen):
                if used + len(t) > _LEGEND_BUDGET:
                    line += (
                        f"  (+{len(chosen) - i} more steps — select them via columns)"
                    )
                    break
                line += ("  " if line else "") + t
                used += len(t) + 2
            header += line + "\n"
        return lens_response(
            rows,
            spec,
            columns=schema,
            render=lambda rs, cs: toon.dump(_display(rs, cs, disp), schema=cs),
            call=lens_call,
            header=f"{header}{legends}\n",
            row_unit="pathways",
        )

    if not candidates:
        return Response(body="no computed candidates to compare.")

    notes: list[str] = []
    unshifted: list[str] = []
    paged = lens_args is not None and lens_call is not None
    if U is not None:
        levered: list[dict[str, Any]] = []
        for c in candidates:
            if analysis.has_potential_lever(c["graph"]):
                levered.append({**c, "graph": analysis.at_potential(c["graph"], U)})
            else:
                unshifted.append(str(c["slug"]))
                levered.append(c)
        candidates = levered
        notes.append(f"# {potential_line(U)}; ranked by SPAN at U")
        if unshifted:
            if paged:
                # The paged header is fixed (outside the byte guard), so a
                # growing slug list can exceed the response cap and deny
                # even a one-row page — the count stays here and each
                # unshifted row is marked in its cand cell instead.
                notes.append(
                    f"# {len(unshifted)} candidate(s) have no n_H (pre-CHE "
                    "run) and stay unshifted — marked on their rows"
                )
            else:
                notes.append(
                    "# no n_H (pre-CHE run), shown unshifted: " + ", ".join(unshifted)
                )

    profiles: list[dict[str, Any]] = []
    for c in candidates:
        path, cols = analysis.profile_positions(c["graph"], c["root"], c["target"])
        summ = analysis.summarize(c["graph"], c["root"], c["target"])
        profiles.append({"c": c, "path": path, "cols": cols, "summ": summ})

    paths = {tuple(p["path"]) for p in profiles}
    aligned = len(paths) == 1 and all(p["path"] for p in profiles)

    def _cand_cell(c: dict[str, Any]) -> str:
        # gr553326: the pw<id> handle beside the slug — a bare slug never
        # reached the ref id the /refs/pathway/<id> reader keys on. Bare
        # slug when the caller supplied no ref_id (unit-level compares).
        ref_id = c.get("ref_id")
        if ref_id is None:
            return str(c["slug"])
        handle = try_format("pathway", int(ref_id)) or f"pw{ref_id}"
        return f"{handle} {c['slug']}"

    def _row_scalars(p: dict[str, Any]) -> dict[str, Any]:
        rl = p["summ"]["rate_limiting"] or {}
        cand = _cand_cell(p["c"])
        if str(p["c"].get("slug")) in unshifted:
            # The U lever left this row's graph untouched (no n_H): the
            # marker rides the row so a paged response reports it without a
            # growing fixed header (gr592637 review).
            cand += _UNSHIFTED_MARK
        # RATE/SPAN stay raw numbers: the lens filters/sorts/aggregates on
        # them, and ``disp`` below rounds only for display.
        return {
            "cand": cand,
            "candidate": str(p["c"].get("candidate") or "-"),
            "gate": str(p["c"].get("gate") or "n/a"),
            "anchor": str(p["c"].get("anchor") or "n/a"),
            "lever": p["c"].get("lever", ""),
            "RATE": rl.get("ea"),
            "SPAN": p["summ"]["span"],
            "conf": _conf(rl.get("low_confidence"), known=rl.get("ea") is not None),
        }

    #: Display formatting per numeric column — applied at render time only,
    #: never to the values the lens sorts/filters/aggregates (gr592637 review).
    _scalar_disp: dict[str, Callable[[Any], Any]] = {
        "RATE": _ea_or_na,
        "SPAN": lambda v: _b(v) or "n/a",
    }

    def _sort_key(p: dict[str, Any]) -> tuple[bool, float]:
        # numeric, not on the 2-dp strings: "10.00" < "9.00" lexically.
        if U is not None:
            span = p["summ"]["span"]
            return (span is None, float(span) if span is not None else 0.0)
        ea = (p["summ"]["rate_limiting"] or {}).get("ea")
        return (ea is None, float(ea) if ea is not None else 0.0)

    profiles.sort(key=_sort_key)
    prefix = "".join(n + "\n" for n in notes)

    if not aligned:
        rows = [_row_scalars(p) for p in profiles]
        note = "# networks differ — scalar comparison only (RATE = rate-limiting Eₐ)\n"
        return _table(
            rows,
            ["cand", "candidate", "gate", "anchor", "lever", "RATE", "SPAN", "conf"],
            prefix + note,
            _scalar_disp,
        )

    # aligned: build interleaved columns from the shared coordinate.
    template = profiles[0]["cols"]
    step_legend: dict[str, str] = {}
    col_names = []
    for col in template:
        if col["kind"] == "state":
            col_names.append(col["label"])
        else:
            col_names.append(col["pos"])
            step_legend[col["pos"]] = f"{col['pos']} {col['label']}"
    schema = ["cand", "candidate", "gate", "anchor", *col_names, "RATE", "SPAN", "conf"]

    rows = []
    disp: dict[str, Callable[[Any], Any]] = dict(_scalar_disp)
    for p in profiles:
        row = _row_scalars(p)
        for col, name in zip(p["cols"], col_names):
            # Raw values through the lens; the display map rounds at render.
            row[name] = col["value"]
            disp[name] = _e if col["kind"] == "state" else _ea_or_na
        rows.append(row)

    head = "# ‡ = step barrier Eₐ; state cols = rel eV vs root.  "
    return _table(rows, schema, f"{prefix}{head}", disp, step_legend)
