"""Shared, read-only environment state for pathway and Pourbaix links.

Only the canonical ``env`` parameter opts into strict record validation.
Historical ``u``/``ph`` links retain each page's existing defaults and
clamps. Web pages use RHE only, resolving SHE links once on entry to the
same point via ``Environment.u_rhe`` while retaining pH.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from precis.quest.staircase import pathway_operating_u
from precis_pathway.environment import Environment, lookup_environment


def resolved_environment_config(meta: dict[str, Any]) -> dict[str, Any]:
    """Resolve legacy run temperature and potential for web environment readers.

    Keep this projection local to the viewer: fab exports retain their stored
    config semantics. Numeric primary fields (including strings) take precedence
    over secondary sentinels, and an explicit D1 environment owns its footing.
    """
    config = meta.get("config")
    config = config if isinstance(config, dict) else {}
    conditions = config.get("conditions") or {}
    electrochemistry = config.get("electrochemistry") or {}
    if not isinstance(conditions, dict) or not isinstance(electrochemistry, dict):
        # Leave malformed legacy blocks to the environment validator, which
        # reports an unavailable match instead of resolving a made-up footing.
        return config
    results = meta.get("results")
    results = results if isinstance(results, dict) else {}
    if (
        config.get("environment") is None
        and "temperature" not in conditions
        and "T" not in electrochemistry
        and results.get("T") is not None
    ):
        # Legacy profiles record T beside their results. Project it once so
        # the displayed point and stored-result matcher use the same footing.
        result_t = results["T"]
        conditions = {
            **conditions,
            "temperature": (
                result_t
                if isinstance(result_t, int | float) and not isinstance(result_t, bool)
                else None  # Preserve refusal of malformed legacy result temperatures.
            ),
        }
        config = {**config, "conditions": conditions}
    if (
        config.get("environment") is None
        and conditions.get("potential_U", electrochemistry.get("U_vs_RHE")) == "optimal"
    ):
        return {
            **config,
            "conditions": {
                **conditions,
                "potential_U": pathway_operating_u(config, results),
            },
        }
    return config


def linked_environment(params: Mapping[str, str]) -> Environment | None:
    """Decode explicit coordinates only; leave legacy links to their reader.

    ``display_u``/``display_ph`` are view hints, never environment inputs.
    Legacy ``u``/``ph`` aliases still denote an explicit user selection.
    """
    if "env" not in params:
        return None
    environment = Environment.from_url(params)
    if "U_vs_SHE" in environment.electrochemical:
        block = environment.to_dict()
        block["electrochemical"]["U_vs_RHE"] = environment.u_rhe
        del block["electrochemical"]["U_vs_SHE"]
        environment = Environment.from_dict(block)
    return environment


def environment_context(
    meta: dict[str, Any], environment: Environment | None
) -> dict[str, Any] | None:
    """The selected point and its stored-result availability, without compute."""
    if environment is None:
        return None
    return {
        "record": environment.to_dict(),
        "query": environment.to_url(),
        "lookup": lookup_environment(
            {**meta, "config": resolved_environment_config(meta)}, environment
        ),
    }


def matching_kinetics_results(
    meta: dict[str, Any], environment: Environment | None
) -> dict[str, Any]:
    """Keep each kinetics generation only when its own solve matches the point.

    A matching v1 solve does not license a v2 rate (or vice versa). Both the
    panel and route flux reader consume this same filtered results mapping.
    A matching previous v2 solve is promoted to the reader's current slot.
    """
    results = dict(meta.get("results") or {})
    if environment is None:
        return results
    meta = {**meta, "config": resolved_environment_config(meta)}
    for name in ("kinetics", "kinetics_v2"):
        record = results.get(name)
        match = lookup_environment({**meta, "results": {name: record}}, environment)
        if match["status"] != "exact":
            results.pop(name, None)
    if "kinetics_v2" not in results:
        previous = results.get("kinetics_v2_previous")
        match = lookup_environment(
            {**meta, "results": {"kinetics_v2_previous": previous}}, environment
        )
        if match["status"] == "exact":
            results["kinetics_v2"] = match["record"]
    return results
