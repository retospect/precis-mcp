"""Translate a run's complete demand before any counters move.

Hardware, local model and account counts are hard floors. The legacy scalar
memory bump is still present in queued runs. A structured footprint, including
an off-host job's launcher, must name its CPU and memory. Rate and cost cannot
be granted by the slot ledger, so defer requests that need an additional gate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from precis_jobrun import Run

__all__ = ["available", "declared", "maximum", "valid_inputs"]

_DIMENSIONS = frozenset({"cpu_milli", "mem_mb", "gpu", "vram_mb", "scratch_mb"})
_GROUPS = {"llm": ("llm:", "llm-api:"), "account": ("account:",)}
_FIELDS = _DIMENSIONS | _GROUPS.keys() | {"wall_s", "off_host", "rate", "cost_usd"}
_MAX = 2**31 - 1


def _positive(value: Any) -> bool:
    return type(value) is int and 0 < value <= _MAX


def _amount(value: Any) -> bool:
    return type(value) in (float, int) and 0 <= value <= _MAX and math.isfinite(value)


def _name(key: Any) -> bool:
    return (
        isinstance(key, str)
        and bool(key)
        and key.isprintable()
        and not any(c.isspace() for c in key)
    )


def _token(key: Any, prefixes: tuple[str, ...]) -> bool:
    return _name(key) and key.startswith(prefixes) and bool(key.partition(":")[2])


def _dimensions(raw: Mapping[str, Any]) -> dict[str, int] | None:
    if raw.keys() - _FIELDS or type(raw.get("off_host", False)) is not bool:
        return None
    if not _amount(raw.get("wall_s", 0)) or not _amount(raw.get("cost_usd", 0)):
        return None
    if raw.get("rate", []) != [] or raw.get("cost_usd", 0) != 0:
        return None
    if not _positive(raw.get("cpu_milli")) or not _positive(raw.get("mem_mb")):
        return None
    hardware = _hardware(raw)
    if hardware is None:
        return None
    extras = _extra_counts(raw)
    return None if extras is None else hardware | extras


def _hardware(raw: Mapping[str, Any]) -> dict[str, int] | None:
    needs: dict[str, int] = {}
    for key in _DIMENSIONS:
        value = raw.get(key, 0)
        if type(value) is not int or not 0 <= value <= _MAX:
            return None
        if value:
            needs[key] = value
    return needs


def _extra_counts(raw: Mapping[str, Any]) -> dict[str, int] | None:
    needs: dict[str, int] = {}
    for group, prefixes in _GROUPS.items():
        counts = raw.get(group, {})
        if not isinstance(counts, Mapping):
            return None
        for key, units in counts.items():
            if not _token(key, prefixes) or not _positive(units):
                return None
            needs[key] = units
    return needs


def _valid_counts(explicit: Any) -> bool:
    return explicit is None or (
        isinstance(explicit, Mapping)
        and all(_name(k) and _positive(v) for k, v in explicit.items())
    )


def _wall_budget(params: dict[str, Any], data: Mapping[str, Any]) -> bool:
    """Check the inputs used to size a native SSH lease before taking it."""
    resources = params.get("resources")
    if resources is None:
        return True
    if not isinstance(resources, dict):
        return False
    wall = resources.get("wall_seconds")
    if wall is None:
        return True
    extension = data.get("extended_s", 0)
    return _amount(wall) and _amount(extension) and wall + extension <= _MAX


def valid_inputs(run: Run) -> bool:
    """Only rank or admit jobs whose inputs the worker can interpret.

    An absent scratch object is valid. False and empty arrays are not
    substitute objects. Ranking reads the same counts as admission.
    """
    if run.data is not None and not isinstance(run.data, Mapping):
        return False
    if not isinstance(run.params, dict) or not _valid_counts(run.requires):
        return False
    data = run.data or {}
    if run.executor == "ssh_node" and not _wall_budget(run.params, data):
        return False
    return "footprint_req" not in data or _footprint(data["footprint_req"]) is not None


def declared(meta: dict[str, Any]) -> dict[str, int] | None:
    """Return all declared floors or refuse a malformed or unchecked request."""
    if not _valid_counts(meta.get("requires")):
        return None
    if "footprint_req" not in meta:
        return {}
    return _footprint(meta["footprint_req"])


def _footprint(raw: Any) -> dict[str, int] | None:
    if isinstance(raw, Mapping):
        return _dimensions(raw)
    if _amount(raw) and raw > 0:
        return {"mem_mb": math.ceil(raw)}
    return None


def maximum(*sources: Mapping[str, int]) -> dict[str, int]:
    """Take the largest requirement for each resource, independent of order."""
    result: dict[str, int] = {}
    for source in sources:
        for name, count in source.items():
            result[name] = max(result.get(name, 0), count)
    return result


def available(meta: dict[str, Any], needed: dict[str, int], offered: set[str]) -> bool:
    """No hard resource or dimension of a structured request can be dropped."""
    structured = isinstance(meta.get("footprint_req"), Mapping)
    return all(
        _name(key)
        and _positive(units)
        and (
            key in offered
            or not (
                structured
                or key in _DIMENSIONS
                or key.startswith(("account:", "llm-api:"))
            )
        )
        for key, units in needed.items()
    )
