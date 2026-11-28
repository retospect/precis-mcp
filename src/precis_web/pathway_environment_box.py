"""Read-only control labels for the pathway environment box.

Availability belongs to the shared environment lookup. A stored kinetic
corner never licenses profile repricing: this slice applies only the existing
CHE and product protonation terms, and does not interpolate a rate.

The environment box and linked kinetics panel resolve legacy temperatures and
optimal potentials through ``pathway_environment.resolved_environment_config``.
Unprojectable run metadata cannot hide the original stored graph: its links
retain stored-view entry until a control selects a point, rather than serializing
fallback controls as a computed environment. Initial and linked records share
product-protonation terms; candidate links carry the visible potential even when
the record omits it.
The initial viewer lever uses the bounded summary optimum or blocked-route
fallback; the stored run potential remains unchanged for result matching.
"""

from __future__ import annotations

import math
from typing import Any, TypeGuard

from precis.errors import BadInput
from precis.quest.environment_basis import basis_tuple
from precis.utils.reaction_graph import has_potential_lever
from precis_pathway.environment import Environment, _sweep_point, lookup_environment
from precis_pathway.ph_terms import protonate_graph
from precis_web.pathway_environment import resolved_environment_config


def _finite(value: Any) -> TypeGuard[int | float]:
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(value)
    )


def _control(state: str, text: str, job: str | None = None) -> dict[str, Any]:
    return {"state": state, "text": text, "job": job}


def _resolved_gases(environment: Environment) -> dict[str, Any]:
    basis = basis_tuple({"environment": environment.to_dict()})
    return dict(zip(("inputs", "outputs", "inerts"), basis[3:6], strict=True))


def _rhe(environment: Environment) -> Environment:
    """The box follows the same RHE-only bank convention as linked_environment."""
    if "U_vs_SHE" not in environment.electrochemical:
        return environment
    record = environment.to_dict()
    record["electrochemical"]["U_vs_RHE"] = environment.u_rhe
    del record["electrochemical"]["U_vs_SHE"]
    return Environment.from_dict(record)


def _snaps(results: dict[str, Any], operating: dict | None) -> list[dict[str, Any]]:
    snaps = []
    if operating:
        try:
            point = Environment.from_operating_conditions(operating)
            snaps.append(
                {"label": "Quest operating point", "record": _rhe(point).to_dict()}
            )
        except BadInput:
            pass
    sweep = results.get("kinetics_sweep") or {}
    if not isinstance(sweep, dict):
        return snaps
    optimum = sweep.get("optimum") or {}
    if not isinstance(optimum, dict) or not _finite(optimum.get("value")):
        return snaps
    try:
        base = (
            Environment.from_record(sweep["environment"])
            if isinstance(sweep.get("environment"), dict)
            else None
        )
        # Select an actual recorded row, retaining its composition and all
        # provenance. The optimum's summary alone is not a solved point.
        for row in sweep.get("points") or []:
            if not isinstance(row, dict) or any(
                row.get(key) != optimum.get(key) for key in ("T", "p_total")
            ):
                continue
            point = _sweep_point(base, row)
            composition = optimum.get("composition")
            if composition is not None:
                if not isinstance(composition, dict):
                    continue
                stated = Environment.from_dict(
                    {
                        **point.to_dict(),
                        "gases": {"inputs": composition},
                        "p_total": optimum["p_total"],
                    }
                )
                # Compare resolved pressures without discarding provenance.
                stated_inputs = _resolved_gases(stated)["inputs"]
                point_inputs = _resolved_gases(point)["inputs"]
                if stated_inputs.keys() != point_inputs.keys() or any(
                    not math.isclose(
                        pressure, point_inputs[gas], rel_tol=1e-12, abs_tol=0.0
                    )
                    for gas, pressure in stated_inputs.items()
                ):
                    continue
            found = lookup_environment({"results": {"kinetics_sweep": sweep}}, point)
            if found["status"] == "exact":
                snaps.append(
                    {"label": "Sweep optimum", "record": _rhe(point).to_dict()}
                )
                break
    except (BadInput, KeyError, TypeError, AttributeError):
        pass
    return snaps


def environment_box(
    meta: dict,
    environment: Environment | None,
    *,
    operating_conditions: dict | None = None,
) -> dict[str, Any]:
    """Describe selected controls and stored availability without scheduling."""
    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    graph = meta.get("graph")
    graph = graph if isinstance(graph, dict) else {}
    nodes = graph.get("nodes")
    links = graph.get("links")
    # Match the diagram reader's filtering: an incomplete legacy row must
    # not discard the usable rest of the stored graph.
    graph = {
        **graph,
        "nodes": [
            node
            for node in (nodes if isinstance(nodes, list) else [])
            if isinstance(node, dict) and node.get("id") is not None
        ],
        "links": [
            link
            for link in (links if isinstance(links, list) else [])
            if isinstance(link, dict)
            and link.get("source") is not None
            and link.get("target") is not None
        ],
    }
    config = meta.get("config")
    config = config if isinstance(config, dict) else {}
    valid_run = True
    try:
        config = resolved_environment_config({**meta, "results": results})
        run = Environment.from_config(config)
    except (BadInput, AttributeError, TypeError):
        valid_run = False
        run = Environment.from_config({})
    run = _rhe(run)
    selected = _rhe(environment) if environment is not None else run
    # Constructors validate both temperatures; do not infer a trustworthy run
    # temperature from a malformed legacy config that fell back to reference.
    same_t = valid_run and math.isfinite(selected.T) and selected.T == run.T
    try:
        found = lookup_environment(
            {**meta, "config": config, "results": results}, selected
        )
    except (BadInput, TypeError, AttributeError):
        found = {"status": "none", "environment_basis": selected.basis}
    lookup = {
        key: value for key, value in found.items() if key not in {"record", "corners"}
    }
    if found["status"] == "exact":
        kinetic_text = "Kinetics: stored result at this environment."
    elif found["status"] == "bracketed":
        bounds = found["bounds"]
        kinetic_text = (
            f"Kinetics: bracketed between {bounds['T'][0]:g} and "
            f"{bounds['T'][1]:g} K, {bounds['p_total'][0]:g} and "
            f"{bounds['p_total'][1]:g} bar; no interpolated rate displayed."
        )
    else:
        kinetic_text = "Kinetics: not computed at this environment."
    thermo = results.get("thermo")
    state_modes = thermo.get("state_modes") if isinstance(thermo, dict) else None
    modes = isinstance(state_modes, dict) and bool(state_modes)
    kinetic_available = found["status"] in {"exact", "bracketed"}
    controls = {
        "T": _control(
            "stored" if same_t or kinetic_available else "not-computed",
            (
                "Stored profile at run T. "
                if same_t
                else "Profile not computed at selected T. "
            )
            + (
                "Stored modes available. "
                if modes
                else "Stored modes required to reprice T. "
            )
            + kinetic_text,
            None if same_t else "recompute_kinetics" if modes else "measure_modes",
        ),
        "U": _control(
            "closed-form" if has_potential_lever(graph) else "not-computed",
            (
                "CHE profile potential lever. "
                if has_potential_lever(graph)
                else "Profile has no potential lever. "
            )
            + "Kinetics has no U dependence.",
        ),
        "pH": _control(
            "closed-form" if "pH" in selected.electrochemical else "stored",
            "Released-product protonation terms; kinetics is unchanged."
            if "pH" in selected.electrochemical
            else "Stored reservoir footing preserved; no pH correction applied.",
        ),
        "ion_conc_M": _control(
            "not-computed",
            "Bulk verdict and spectator reservoirs only; not evaluated here. No profile or kinetics effect.",
        ),
    }
    pressure_reference = run.to_dict()
    pressure_reference["T"] = selected.T
    pressure_reference["electrochemical"] = selected.electrochemical or None
    same_pressure = valid_run and selected.matches(
        Environment.from_dict(pressure_reference)
    )
    pressure = _control(
        "stored" if same_pressure or kinetic_available else "not-computed",
        (
            "Stored profile at run pressures. "
            if same_pressure
            else "Pressure profile repricing not computed. "
        )
        + kinetic_text,
        None if same_pressure else "recompute_kinetics",
    )
    controls["p_total"] = pressure
    shifts: dict[str, float] = {}
    note = None
    try:
        # The first display and its serialized env must describe one footing.
        corrected = protonate_graph(graph, selected, results)
        originals = {str(node["id"]): node for node in graph.get("nodes", [])}
        for node in corrected.get("nodes", []):
            original = originals[str(node["id"])]
            for key in ("energy", "rel_energy"):
                if _finite(node.get(key)) and _finite(original.get(key)):
                    shifts[str(node["id"])] = node[key] - original[key]
                    break
    except (BadInput, KeyError, TypeError, AttributeError, ValueError) as exc:
        note = str(exc)
        controls["pH"] = _control("not-computed", note)
    resolved_gases = _resolved_gases(selected)
    if selected.p_total <= 0:
        controls["p_total"] = _control(
            "not-computed",
            "No gas composition recorded; total pressure is unspecified. "
            "Unlisted reservoirs retain their reference setting.",
            "recompute_kinetics",
        )
    gases = []
    for side in ("inputs", "outputs", "inerts"):
        table = resolved_gases.get(side)
        if isinstance(table, dict):
            for name, value in table.items():
                gases.append({"side": side, "name": name, "value": value, **pressure})
    return {
        "record": selected.to_dict(),
        # A fallback is a stored view, not a serializable computed point.
        "stored_view": environment is None and (not valid_run or note is not None),
        "run_record": run.to_dict(),
        "p_total_value": selected.p_total,
        "run_p_total": run.p_total,
        "controls": controls,
        "lookup": lookup,
        "gases": gases,
        "resolved_gases": resolved_gases,
        "snaps": _snaps(results, operating_conditions),
        "profile_shifts": shifts,
        "profile_note": note,
        "profile_available": bool(graph.get("nodes"))
        and (environment is None or (same_t and same_pressure and note is None)),
    }
