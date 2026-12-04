"""QuestHandler — the striving above the work (migration 0065, quest layer).

A **quest is a perpetual, unachievable striving** (the medieval Grail sense):
you never file it ``done``; you strive toward it and it *drives* — pulling
subtasks and knowledge acquisition into its service. It is the **only new kind**
in the model — the achievable structure beneath a quest stays ordinary
todos/projects, marked as serving the quest by a ``serves`` link. Full design:
``quest-layer`` (git-only).

Numeric-id ref (like memory/concept/gripe): ``refs.title`` = the striving
statement (+ success criteria); ``refs.meta`` carries ``priority`` (the striving
weight that flows down the ``serves`` DAG as the reweighting field, from slice 2)
and ``horizon``; the ``STATUS:`` tag carries the lifecycle
``active | dormant | abandoned`` (there is no ``done``). ``emits_card=True`` so
the statement is embedded as the reused ``card_combined`` chunk (ord=-1) — a
quest **is a vector**, the substrate the alignment floor + reading calibration
consume for free.

The **logbook** hangs off the quest as append-only ``quest_log`` chunks (the
``gripe`` body+comment pattern) — a WORM, dated ledger of deeds. Because the
chunks *are* the ledger, the fisheye's body slot reads :func:`quest_gist`
(statement + rubric) instead; the logbook stays at ``view='logbook'``. Append
idiom mirrors gripe's comment append, with an entry type:
``put(kind='quest', id=N, text='…', args={'entry': 'hypothesis'})``. A ``milestone`` entry
is a **deed** (the honest medieval sense of progress); an entry carrying a
``cost`` feeds the **tote** (lifetime spend = a query over the dated log, no
separate cost store). Dead-ends are first-class — recording what failed stops the
whole system re-treading it.

Slice 1 is **read-only structure**: the kind + the ``serves`` relation + the
logbook + the ``view='tree'`` rollup. Slice 2 (:mod:`precis.quest.reweight`)
flows priority down the ``serves`` DAG. Slice 3 (:mod:`precis.quest.gaps`) makes
the striving expose its own **exploration queue** — ``view='tree'`` now also
rolls up *health* (momentum + an embedding alignment floor) and *gaps* (thin
support, no literature, low-mastery served concepts, un-answered hypotheses);
``view='gaps'`` (per quest) and ``id='/gaps'`` (corpus-wide) surface just that
queue.

``view='synthesis'`` linearises the quest graph for the writer and attaches
live frontier figures as MCP images. ``view='literature'`` continuations
freeze the default upper bound, so later arrivals cannot shift page offsets.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from precis._result_budget import body_bytes
from precis.corrected_call import retry_call
from precis.errors import (
    BadInput,
    NotFound,
    ResultBudgetExceeded,
    Unsupported,
    nearest_option,
)
from precis.format.table_lens import (
    DEFAULT_LIMIT,
    _matches,
    lens_response,
    parse_lens_args,
)
from precis.handlers._eye import EYE_LADDER, is_eye_view
from precis.handlers._mode_help import require_mode
from precis.handlers._numeric_ref import (
    _BASE_VIEWS,
    NumericRefHandler,
    _parse_window_bound,
)
from precis.handlers._prio_tag import (
    prio_display,
    prio_tag_int,
    split_prio,
    validate_prio,
)
from precis.handlers._request_state import RequestState
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, KindSpec
from precis.quest import weave_tick as _weave_tick
from precis.quest.environment_space import ENVIRONMENT_AXES, ENVIRONMENT_TERMS
from precis.quest.logbook import (
    BY_VALUES as _BY_VALUES,
)
from precis.quest.logbook import (
    DEFAULT_BY as _DEFAULT_BY,
)
from precis.quest.logbook import (
    DEFAULT_ENTRY as _DEFAULT_ENTRY,
)
from precis.quest.logbook import (
    ENTRY_TYPES as _ENTRY_TYPES,
)
from precis.quest.logbook import (
    LOG_KIND as _LOG_KIND,
)
from precis.quest.logbook import StructureLinkReceipt
from precis.quest.logbook import append_entry as _append_logbook_entry
from precis.response import Response
from precis.store import Ref, Tag
from precis.store.revision_context import current_revision_context
from precis.store.types import _KIND_STATUS_VALUES, ChunkRow
from precis.utils import handle_registry, search_trace
from precis.utils.embed_query import query_vec_for
from precis.utils.idem import idem_lock_key, normalize_key
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.search_header import format_search_headline

if TYPE_CHECKING:
    from precis.quest.frontier import FrontierResult

log = logging.getLogger(__name__)

#: The perpetual lifecycle. A quest is a striving with NO achieved state — it
#: never completes (``quest-layer`` (git-only)). STATUS is a shared union
#: axis; the value-subset lives once in ``store.types._KIND_STATUS_VALUES``
#: and is enforced by the tag parser on every kind-scoped write — this
#: alias keeps the friendlier quest-specific error in ``tag()`` below.
_LIFECYCLE: frozenset[str] = _KIND_STATUS_VALUES["quest"]

#: Fidelity metadata keys that require non-negative integers. The separate
#: GPU-hour budget also accepts floats (see :func:`_check_fidelity_meta`).
_FIDELITY_INT_KEYS: tuple[str, ...] = (
    "fidelity_restale_cap",
    "fidelity_restale_band",
    "fidelity_promote_neb",
    "fidelity_promote_verify",
    "fidelity_mechanical_retry_cap",
)

#: ``edit(kind='quest', meta=...)``'s closed allowlist (quest-tick-incident-
#: fix): ``compute_lane`` (the reason-only switch —
#: :data:`precis.quest.COMPUTE_LANE_META_KEY`),
#: ``lit_lane`` (the lit-search stage's own switch —
#: :data:`precis.quest.body.LIT_LANE_META_KEY`, gr500282),
#: ``quest_body`` (catalyst vs. weave tick routing —
#: :data:`precis.quest.weave_tick.QUEST_BODY_META_KEY`), ``rubric_objectives``
#: (the frontier's measured-axis override, :mod:`precis.quest.frontier`),
#: ``demand`` / ``supply`` (a roadmap capability's per-axis requirement and
#: best cited literature value — :func:`_check_demand_meta` /
#: :func:`_check_supply_meta`, ``bootstrap-roadmap-quest.md``),
#: ``reaction_config`` (the autocatpath config the compute lane dispatches —
#: shallow-merged, :func:`_check_reaction_config`, gr489168),
#: ``lit_gate`` (the lit-search relevance gate's term lists —
#: ``{"host": [...], "reaction": [...]}``,
#: :func:`_check_lit_gate`, :mod:`precis.quest.lit_gate`, gr592951).
#: ``fidelity_restale_cap`` / ``fidelity_promote_neb`` /
#: ``fidelity_promote_verify`` (the ladder's human-set per-pass dispatch
#: caps, read by ``quest.compute`` ``promote_tiers``; each a non-negative
#: int and a COUNT per pass, not a time-windowed rate — gr649534; ``0`` =
#: that pass off — gr537835; and ``fidelity_restale_cap=0`` is wider still
#: — it holds EVERY automatic pathway re-mint on the quest, promote passes
#: and repair re-dispatches included — ``compute._automatic_rerun_hold``,
#: gr543908; the one exemption is the mechanical-rerun arm, gr593138:
#: untrusted barriers that classify mechanical requeue on the pinned
#: engine under ``fidelity_mechanical_retry_cap`` /
#: ``fidelity_mechanical_gpu_h_budget`` even under the hold — Reto ruling
#: 2026-11-12). ``fidelity_restale_band`` sets how far past the merged
#: frontier the restale pass reaches into the provisional band
#: (``compute._restale_scope``). At ``0`` the merged frontier stays in scope.
#: Mirrors ``todo.tag()``'s ``TAG_META_ALLOWED_KEYS`` promotion gate
#: (``guards.check_meta_keys_promotable``) — a closed set, not a general meta
#: bag; anything else still goes through ``put()``/create-time meta. Before
#: this, nothing could set ``compute_lane`` on a live quest at all — the
#: qu401863 incident's cause 2 (``quest-tick-incident-fix.md``).
_META_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "compute_lane",
        "quest_type",
        "lit_lane",
        "quest_body",
        "rubric_objectives",
        "demand",
        "supply",
        "operating_conditions",
        "environment_space",
        "reaction_config",
        "lit_gate",
        "fidelity_mechanical_gpu_h_budget",
        *_FIDELITY_INT_KEYS,
    }
)

#: ``view='status'`` (gr592666) row caps — the read is a ~1 kB orientation
#: digest that replaces a frontier+gaps+results round-trip; the full
#: listings stay at those views.
_STATUS_AXIS_CAP = 8
_STATUS_FRONTIER_CAP = 4
_STATUS_GAP_CAP = 5

#: ``meta.reaction_config``'s allowed keys — the autocatpath ``Config``
#: dataclass's field names (``autocatpath.config.Config``). The engine is an
#: optional extra (``catalyst``) absent from the MCP-server install, so the
#: live list comes from :func:`_reaction_config_allowed_keys`: the dataclass
#: when importable, this pinned copy otherwise. A test pins the copy to the
#: engine's own fields so a new engine knob either joins the allowlist or
#: reddens the pin (gr489168).
_REACTION_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "substrate",
        "target",
        "network",
        "network_her",
        "template",
        "reagents",
        "poisons",
        "substrates",
        "slab",
        "mlip",
        "search",
        "render",
        "outputs",
        "auto",
        "diagram",
        "dft",
        "refine",
        "outdir",
        "electrochemistry",
        "conditions",
        "thermo",
        "corrections",
        "coverage",
        "kinetics",
        "spectators",
        # kinetics v2 D1 (engine >= 0.32)
        "environment",
        "objective",
        # kinetics v2 D3 (engine >= 0.33)
        "consistency",
    }
)

_REACTION_CONFIG_NEXT = "meta={'reaction_config': {'network_her': True}}"


def _reaction_config_allowed_keys() -> frozenset[str]:
    """autocatpath ``Config``'s field names — the engine's own dataclass when
    the ``catalyst`` extra is installed, the pinned copy
    (:data:`_REACTION_CONFIG_KEYS`) when it isn't."""
    try:
        import dataclasses

        from autocatpath.config import Config
    except ImportError:
        return _REACTION_CONFIG_KEYS
    return frozenset(f.name for f in dataclasses.fields(Config))


def _check_reaction_config(meta: dict[str, Any]) -> None:
    """Reject a ``meta.reaction_config`` patch that isn't an autocatpath
    config fragment: a dict of ``Config`` field names only, with
    ``network_her`` a real bool (the HER-competitor switch — a truthy
    string would silently mis-set it, gr489168)."""
    if "reaction_config" not in meta:
        return
    value = meta["reaction_config"]
    if not isinstance(value, dict):
        raise BadInput(
            "meta.reaction_config must be a dict of autocatpath Config "
            f"fields, got {type(value).__name__}",
            next=_REACTION_CONFIG_NEXT,
        )
    allowed = _reaction_config_allowed_keys()
    unknown = sorted(set(value) - allowed, key=str)
    if unknown:
        raise BadInput(
            f"meta.reaction_config key(s) {unknown} are not autocatpath "
            f"Config fields — allowed: [{', '.join(sorted(allowed))}]",
            next=_REACTION_CONFIG_NEXT,
        )
    if "network_her" in value and not isinstance(value["network_her"], bool):
        raise BadInput(
            "meta.reaction_config.network_her must be a bool, "
            f"got {value['network_her']!r}",
            next=_REACTION_CONFIG_NEXT,
        )


_LIT_GATE_NEXT = (
    "meta={'lit_gate': {'host': ['Pd', 'Pd(111)'], "
    "'reaction': ['NO', 'NH3', 'nitric oxide reduction']}}"
)


def _check_lit_gate(meta: dict[str, Any]) -> None:
    """Reject a ``meta.lit_gate`` patch that isn't a term-list dict the
    lit-search gate can read: ``{"host": [...], "reaction": [...]}`` —
    each value a list of strings. Unknown keys are typos the read side
    would silently ignore, so the write door refuses them (the gate
    stays off until a good config lands — the conservative default,
    gr592951)."""
    if "lit_gate" not in meta:
        return
    value = meta["lit_gate"]
    if not isinstance(value, dict):
        raise BadInput(
            f"meta.lit_gate must be a dict of term lists, got {type(value).__name__}",
            next=_LIT_GATE_NEXT,
        )
    allowed = {"host", "reaction"}
    unknown = sorted(set(value) - allowed, key=str)
    if unknown:
        raise BadInput(
            f"meta.lit_gate key(s) {unknown} are not gate term lists — "
            f"allowed: {sorted(allowed)}",
            next=_LIT_GATE_NEXT,
        )
    for key, terms in value.items():
        if not isinstance(terms, list) or not all(isinstance(t, str) for t in terms):
            raise BadInput(
                f"meta.lit_gate.{key} must be a list of term strings, got {terms!r}",
                next=_LIT_GATE_NEXT,
            )


_DEMAND_ENTRY_KEYS: frozenset[str] = frozenset({"value", "source", "reason"})
_SUPPLY_ENTRY_KEYS: frozenset[str] = frozenset({"value", "evidence"})
_DEMAND_NEXT = (
    "meta={'demand': {'<axis key>': {'value': 2.0, 'source': 'se:<slug>', "
    "'reason': 'why the part needs it'}}}"
)
_SUPPLY_NEXT = "meta={'supply': {'<axis key>': {'value': 6.0, 'evidence': ['fi<id>']}}}"


def _rubric_summary(meta: dict[str, Any]) -> list[str]:
    """The rubric half of :func:`quest_gist`: a ``rubric:`` line from
    ``meta.rubric_objectives`` (``key <sense>`` per axis, ``(optional)``
    kept), plus ``demand:``/``supply:`` lines on a roadmap capability node
    — ``<axis>=<value>``, the target/best number, not its prose evidence."""
    lines: list[str] = []
    raw = meta.get("rubric_objectives")
    if isinstance(raw, list):
        axes = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            sense = str(item.get("sense") or "").strip() or "min"
            axis = f"{key} {sense}" + (" (optional)" if item.get("optional") else "")
            axes.append(axis)
        if axes:
            lines.append("rubric: " + " · ".join(axes))
    for field in ("demand", "supply"):
        entries = meta.get(field)
        if not isinstance(entries, dict):
            continue
        bits = []
        for axis in sorted(entries):
            entry = entries[axis]
            value = entry.get("value") if isinstance(entry, dict) else entry
            if value is not None:
                bits.append(f"{axis}={value}")
        if bits:
            lines.append(f"{field}: " + " · ".join(bits))
    return lines


def quest_gist(ref: Ref) -> str:
    """The one-chunk gist a quest's fisheye opens on — the striving
    statement (``refs.title``, all lines: the criteria ride its tail) plus
    its rubric, never the logbook (``view='logbook'`` keeps that).
    Composed from the ref rather than stored as a chunk: a
    ``rubric_objectives``/``demand``/``supply`` meta edit can't drift a
    derived gist, and quests minted before it existed need no backfill
    (``fisheye-everywhere.md`` in-scope 4)."""
    meta = ref.meta or {}
    parts: list[str] = []
    statement = (ref.title or "").strip()
    if statement:
        parts.append(statement)
    parts.extend(_rubric_summary(meta))
    if "environment_space" in meta:
        parts.append("environment_space: " + json.dumps(meta["environment_space"]))
    return "\n".join(parts)


def _objective_line(fr: Any, meta: dict[str, Any]) -> str:
    """The ``objective:`` header line of the frontier/leaderboard views.

    ``fr.objectives`` falls back to ``energy (min)`` when the quest
    declares no ``meta.rubric_objectives`` — fine for a materials quest,
    but on a non-materials quest with no candidates it asserts an
    objective nobody set (gr503440). Unset + no candidates says so
    plainly; unset + candidates keeps the default but flags it."""
    objs = " · ".join(f"{k} ({s})" for k, s in fr.objectives)
    if meta.get("rubric_objectives"):
        return f"objective: {objs}"
    if fr.frontier or fr.dominated or fr.provisional or fr.unevaluated:
        return f"objective: {objs} [default]"
    return "objective: (none set — meta.rubric_objectives)"


def _check_operating_conditions(meta: dict[str, Any]) -> None:
    """Validate the human-set bulk-Pourbaix point and optional window."""
    if "operating_conditions" not in meta:
        return
    value = meta["operating_conditions"]
    allowed = {"U_RHE", "pH", "ion_conc_M", "window"}
    if (
        not isinstance(value, dict)
        or {"U_RHE", "pH"} - set(value)
        or set(value) - allowed
    ):
        raise BadInput(
            "meta.operating_conditions requires U_RHE and pH, and accepts only "
            "ion_conc_M and window in addition",
            next=(
                "meta={'operating_conditions': {'U_RHE': -0.2, 'pH': 7, "
                "'ion_conc_M': 1e-6, 'window': {'U_RHE': [-0.4, 0], 'pH': [7, 10]}}}"
            ),
        )

    def number(x: Any) -> bool:
        return (
            isinstance(x, (int, float))
            and not isinstance(x, bool)
            and math.isfinite(float(x))
        )

    if not number(value["U_RHE"]) or not number(value["pH"]):
        raise BadInput(
            "meta.operating_conditions U_RHE and pH must be finite numbers",
            next="meta={'operating_conditions': {'U_RHE': -0.2, 'pH': 7}}",
        )
    if "ion_conc_M" in value and (
        not number(value["ion_conc_M"]) or not 0 < value["ion_conc_M"] <= 10
    ):
        raise BadInput(
            "meta.operating_conditions.ion_conc_M must be in (0, 10]",
            next="meta={'operating_conditions': {'U_RHE': -0.2, 'pH': 7, "
            "'ion_conc_M': 1e-6}}",
        )
    if "window" in value:
        window = value["window"]
        if not isinstance(window, dict) or not window or set(window) - {"U_RHE", "pH"}:
            raise BadInput(
                "meta.operating_conditions.window must contain U_RHE and/or pH spans",
                next="meta={'operating_conditions': {'U_RHE': -0.2, 'pH': 7, "
                "'window': {'U_RHE': [-0.4, 0]}}}",
            )
        for axis, span in window.items():
            if (
                not isinstance(span, list)
                or len(span) != 2
                or not all(number(x) for x in span)
                or span[0] > span[1]
            ):
                raise BadInput(
                    f"meta.operating_conditions.window.{axis} must be a finite "
                    "[lo, hi] span",
                    next=f"'window': {{'{axis}': [-0.4, 0]}} (lo <= hi, both finite)",
                )


def _check_environment_space(meta: dict[str, Any]) -> None:
    """Validate human-owned optimizer bounds and goals beside operating conditions."""
    if "environment_space" not in meta:
        return
    value = meta["environment_space"]
    hint = 'create {"path": "quest/edit", "id": "<N>", "meta": {"environment_space": {"axes": {"T": [350, 900], "p_total": [0.1, 100, "log"]}, "TOF_floor": 0.001, "tau_s": 1}}}'
    allowed = {"axes", "TOF_floor", "selectivity_floor", "tau_s", "weights"}
    if (
        not isinstance(value, dict)
        or {"axes", "TOF_floor"} - set(value)
        or set(value) - allowed
    ):
        raise BadInput(
            "meta.environment_space requires axes and TOF_floor; optional keys "
            "are selectivity_floor, tau_s and weights",
            next=hint,
        )

    def number(x: Any) -> bool:
        if not isinstance(x, (int, float)) or isinstance(x, bool):
            return False
        try:
            return math.isfinite(x)
        except OverflowError:
            return False

    axes = value["axes"]
    if not isinstance(axes, dict) or set(axes) - ENVIRONMENT_AXES:
        raise BadInput(
            "meta.environment_space.axes must map known axis names to spans",
            options=sorted(ENVIRONMENT_AXES),
            next=hint,
        )
    for axis, span in axes.items():
        if (
            not isinstance(span, list)
            or len(span) not in (2, 3)
            or not all(number(x) for x in span[:2])
            or span[0] > span[1]
            or (len(span) == 3 and (span[2] != "log" or span[0] <= 0))
            or (axis in {"T", "p_total", "ion_conc_M"} and span[0] <= 0)
            or (axis in {"NO", "H2"} and span[0] < 0)
        ):
            raise BadInput(
                f"meta.environment_space.axes.{axis} needs finite [lo, hi] "
                "with lo <= hi; optional third entry 'log' requires lo > 0; "
                "T, p_total and ion_conc_M must be positive, gas pressures nonnegative",
                next=hint,
            )
    for field in ("TOF_floor", "selectivity_floor", "tau_s"):
        if field not in value:
            continue
        if (
            not number(value[field])
            or value[field] <= 0
            or (field == "selectivity_floor" and value[field] > 1)
        ):
            raise BadInput(
                f"meta.environment_space.{field} must be finite and > 0 "
                "(selectivity_floor must also be <= 1)",
                next=hint,
            )
    if "weights" in value:
        weights = value["weights"]
        if (
            not isinstance(weights, dict)
            or not weights
            or set(weights) - ENVIRONMENT_TERMS
            or not all(number(w) and w >= 0 for w in weights.values())
            or not any(w > 0 for w in weights.values())
        ):
            raise BadInput(
                "meta.environment_space.weights must map objective terms to "
                "finite nonnegative weights, with at least one positive weight",
                options=sorted(ENVIRONMENT_TERMS),
                next=hint + "; weights example: {'m_th': 1, 's': 2, 'r': 1}",
            )


def _check_axis_map(
    field: str, value: Any, *, allowed: frozenset[str], next_hint: str
) -> dict[str, dict[str, Any]]:
    """Shared shell of ``demand``/``supply``: a dict keyed by a rubric axis
    key, each entry a dict with exactly ``allowed`` keys and a numeric
    ``value``. Returns the validated map for the per-field checks."""
    if not isinstance(value, dict):
        raise BadInput(
            f"meta.{field} must be a dict keyed by rubric_objectives axis key, "
            f"got {type(value).__name__}",
            next=next_hint,
        )
    for key, entry in value.items():
        if not isinstance(key, str) or not key.strip():
            raise BadInput(
                f"meta.{field} keys must be non-empty axis-key strings, got {key!r}",
                next=next_hint,
            )
        if not isinstance(entry, dict):
            raise BadInput(
                f"meta.{field}[{key!r}] must be a dict, got {type(entry).__name__}",
                next=next_hint,
            )
        extra = set(entry) - allowed
        if extra:
            sorted_allowed = ", ".join(sorted(allowed))
            raise BadInput(
                f"meta.{field}[{key!r}] key(s) {sorted(extra)} are unknown; "
                f"allowed keys are [{sorted_allowed}]",
                next=next_hint,
            )
        num = entry.get("value")
        if isinstance(num, bool) or not isinstance(num, (int, float)):
            raise BadInput(
                f"meta.{field}[{key!r}].value must be a number, got {num!r}",
                next=next_hint,
            )
    return value


def _check_fidelity_meta(meta: dict[str, Any]) -> None:
    """Reject a ``fidelity_*`` hold key unless it is an int >= 0 (a bool is
    not one). ``0`` switches that ladder pass off (gr537835).

    ``fidelity_restale_cap`` counts promotions per pass (gr649534).
    """
    for key in _FIDELITY_INT_KEYS:
        if key not in meta:
            continue
        val = meta[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise BadInput(
                f"meta.{key} must be an integer >= 0 (0 = pass off), got {val!r}",
                next=f"{render_verb('edit', 'quest', id='<N>', meta={key: 0})}",
            )
    budget = meta.get("fidelity_mechanical_gpu_h_budget")
    if budget is not None and (
        isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0
    ):
        raise BadInput(
            "meta.fidelity_mechanical_gpu_h_budget must be a number >= 0 "
            f"(GPU-hours for mechanical reruns, gr593138), got {budget!r}",
            next='create {"path": "quest/edit", "id": "<N>", "meta": {"fidelity_mechanical_gpu_h_budget": 36}}',
        )


def _check_demand_meta(meta: dict[str, Any]) -> None:
    """Reject ``meta.demand`` unless every axis entry is ``{value, source,
    reason}`` with a non-empty ``source`` (``se:<slug>`` / ``td<id>`` /
    ``qu<id>`` — where the number came from; v1 checks the string is
    present, not that it resolves) and a non-empty ``reason``."""
    if "demand" not in meta:
        return
    demand = _check_axis_map(
        "demand", meta["demand"], allowed=_DEMAND_ENTRY_KEYS, next_hint=_DEMAND_NEXT
    )
    for key, entry in demand.items():
        for field in ("source", "reason"):
            text = entry.get(field)
            if not isinstance(text, str) or not text.strip():
                raise BadInput(
                    f"meta.demand[{key!r}].{field} must be a non-empty string "
                    f"(source = se:<slug> / td<id> / qu<id>), got {text!r}",
                    next=_DEMAND_NEXT,
                )


def _check_supply_meta(meta: dict[str, Any]) -> None:
    """Reject ``meta.supply`` unless every axis entry is ``{value, evidence}``
    with a NON-EMPTY ``evidence`` list of handle strings — a supply number
    with no citation is exactly what the roadmap body exists to prevent
    (the "no number, no rung" rule, ``bootstrap-roadmap-quest.md``)."""
    if "supply" not in meta:
        return
    supply = _check_axis_map(
        "supply", meta["supply"], allowed=_SUPPLY_ENTRY_KEYS, next_hint=_SUPPLY_NEXT
    )
    for key, entry in supply.items():
        evidence = entry.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise BadInput(
                f"meta.supply[{key!r}] has no evidence — a supply value must "
                "cite at least one finding handle (evidence=['fi<id>', ...]); "
                "no number, no rung",
                next=_SUPPLY_NEXT,
            )
        # Well-formed handles, not merely non-empty strings: the whole point
        # of this gate is that a supply number is traceable, and
        # ``evidence=['trust me']`` would satisfy a non-empty-string check
        # while citing nothing. ``is_well_formed`` parses against the real
        # kind-code registry, so it rejects prose without hard-coding ``fi``
        # (a supply number cited to a paper or a structure is legitimate).
        # It does not check the target EXISTS — that is a resolve, and a
        # write-time guard has no business doing lookups.
        bad = [
            h
            for h in evidence
            if not isinstance(h, str)
            or "~" in h.strip()
            or not handle_registry.is_well_formed(h.strip())
        ]
        if bad:
            raise BadInput(
                f"meta.supply[{key!r}].evidence entries must be handles "
                f"(fi<id> / pa<id> / …), got {bad[:3]!r}",
                next=_SUPPLY_NEXT,
            )


#: ``PRIO:`` tag ↔ ``refs.prio`` column translation — the striving-weight
#: scale the todo tree rotates on and slice 2's reweighting reads
#: (:mod:`precis.quest.reweight`). Shared with the gripe handler; see
#: :mod:`precis.handlers._prio_tag`.
_split_prio = split_prio


#: Recursion guard for the tree rollup — a striving DAG can ladder deep and
#: diamond (a concept serving two routes that both serve one quest); a visited
#: set kills cycles, this caps the depth of sub-quest expansion.
_MAX_TREE_DEPTH = 4

#: Per-kind server listing cap in the tree rollup. A sub-quest with 84
#: serving papers (qu347481, 2026-10-01) pushed the roadmap root's tree past
#: the response frame, so the capability ledger — the block the view exists
#: for on a roadmap root — was cut off unseen. The tree is a rollup; the
#: full list is one ``view='links'`` away.
_MAX_TREE_SERVERS_PER_KIND = 8

#: Default-render logbook tail length — matches the web hub's ``entries[-10:]``
#: (``src/precis_web/routes/refs.py``) so the digest and the hub agree on
#: "recent". The full notebook lives behind ``view='logbook'``.
_TAIL_SIZE = 10


def _status_of(tags: list[Tag]) -> str | None:
    """Extract the ``STATUS:`` value from a tag list (``active`` / …)."""
    for t in tags:
        if t.namespace == "closed" and t.prefix == "STATUS":
            return t.value
    return None


#: Free-form tag (``Tag.open`` — the whole string lives in ``.value``,
#: namespace ``'open'``) stamped on a strategic root that
#: ``edit(mode='pause')`` itself paused — td573297. ``edit(mode='resume')``
#: only lifts ``STATUS:paused`` + this stamp from roots carrying it, so a
#: root a human paused by hand before the quest pause is never touched
#: either way.
_PAUSED_BY_QUEST = "paused-by:quest"


def _current_actor() -> str:
    """The write's actor string (``user:<abbrev>`` / ``agent``) for naming
    whoever paused/resumed a quest in its logbook entry — the same
    ``RevisionContext.actor`` the web's ``human_write_context`` sets."""
    ctx = current_revision_context()
    return (ctx.actor if ctx else None) or "agent"


def _logbook_by(actor: str) -> str:
    """The logbook's closed ``by=`` vocabulary (:data:`precis.quest.logbook.BY_VALUES`)
    for an ``actor`` string — human for a signed-in web user, agent otherwise."""
    return "human" if actor.startswith("user:") else "agent"


#: Quest-specific ``get(view=…)`` tokens on a concrete id, handled below
#: before the base ``links/log/raw`` fall-through. Kept here so the
#: unknown-view error can enumerate them — the base class only knows its own
#: ``_BASE_VIEWS`` and would otherwise mislead a caller into thinking
#: links/log/raw are the *only* quest views (they aren't).
_QUEST_CONCRETE_VIEWS: tuple[str, ...] = (
    "tree",
    "gaps",
    "dossier",
    "synthesis",
    "frontier",
    "leaderboard",
    "results",
    "series",
    "measures",
    "logbook",
    "literature",
    "pourbaix",
    "kinetics-summary",
    "status",
    "rubric",
    "served",
    "meta",
    "replay",
    "considerations",
    "tick-dryrun",
)


#: Most rows ``view='served'`` renders inline; the rest sit behind a
#: ``+N more`` line (qu164903-scale listings carry ~1.4k edges).
_SERVED_ROW_CAP = 200

#: ``view='results'``/``'frontier'`` default token budget — the tick's own
#: results-table budget (:data:`precis.quest.results_table.RESULTS_TABLE_TOKEN_BUDGET`),
#: so an agent reading the standalone view gets the same slice the tick sees
#: instead of a 60 KB paginated dump (gr345353). ``args={'budget': N}``.
_DEFAULT_VIEW_BUDGET = 2500


def _budget_arg(args: dict[str, Any] | None, *, minimum: int = 1) -> int:
    """``args['budget']`` as an int at or above the view's minimum."""
    if not isinstance(args, dict) or "budget" not in args:
        return _DEFAULT_VIEW_BUDGET
    raw = args["budget"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        requirement = (
            "a positive int" if minimum == 1 else f"an int of at least {minimum}"
        )
        raise BadInput(
            f'"budget": {json.dumps(raw, ensure_ascii=False, default=str)}: budget must be {requirement} (tokens)',
            next='"budget": 2500',
        )
    return raw


def _ledger_page_arg(
    args: dict[str, Any] | None, name: str, default: int, minimum: int
) -> int:
    """One ``view='considerations'`` history-window knob — ``args['limit']``
    (>= 1) or ``args['offset']`` (>= 0), the same paging the memory
    ledger's ``limit=``/``offset=`` kwargs take (gr662069)."""
    if not isinstance(args, dict) or args.get(name) is None:
        return default
    raw = args[name]
    try:
        parsed = int(str(raw))
    except (TypeError, ValueError):
        parsed = minimum - 1
    if parsed < minimum:
        raise BadInput(
            f"args={{{name!r}: {raw!r}}}: {name} must be an integer >= {minimum}",
            next=f"{render_verb('get', 'quest', id='<N>', view='considerations', args={name: '<int>'})}",
        )
    return parsed


#: ``view='results'`` ``args['format']`` values — ``'toon'`` (default) is the
#: agent-facing rendering; ``'text'`` is the fixed-width copy the tick prompt
#: embeds. The text copy is opt-in since gr592661: printing both doubled the
#: payload inside the 24 kB response cap, starving the rows.
_RESULTS_FORMATS: tuple[str, ...] = ("toon", "text")


def _results_format_arg(args: dict[str, Any] | None) -> str:
    """``args['format']`` for ``view='results'`` — ``'toon'`` (default) or
    ``'text'`` (the tick prompt's fixed-width copy)."""
    if not isinstance(args, dict) or "format" not in args:
        return "toon"
    raw = args["format"]
    if raw not in _RESULTS_FORMATS:
        raise BadInput(
            f'"format": {json.dumps(raw, ensure_ascii=False, default=str)}: format must be one of '
            f"{', '.join(_RESULTS_FORMATS)}",
            next='get {"path": "quest/get", "id": "<N>", "view": "results", "format": "text"}',
        )
    return str(raw)


def _trusted_arg(args: dict[str, Any] | None) -> bool:
    """``args['trusted']`` for ``view='frontier'``/``'leaderboard'``/
    ``'results'`` — ``true`` keeps only candidates carrying an
    affirmative trust verdict (gr592277)."""
    if not isinstance(args, dict) or "trusted" not in args:
        return False
    raw = args["trusted"]
    if not isinstance(raw, bool):
        raise BadInput(
            f'"trusted": {json.dumps(raw, ensure_ascii=False, default=str)}: trusted must be a bool',
            next='get {"path": "quest/get", "id": "<N>", "view": "results", "trusted": "<true>"}',
        )
    return raw


def _sort_arg(args: dict[str, Any] | None) -> str | None:
    """``args['sort']`` for the same views — a measure key to rank rows
    by (gr592277); :func:`_sort_spec_for` resolves it to ``(key, sense)``
    against the frontier."""
    if not isinstance(args, dict) or "sort" not in args:
        return None
    raw = args["sort"]
    if isinstance(raw, (list, tuple)):
        return None  # a table-lens column sort: _lens_args passes it through
    if not isinstance(raw, str) or not raw.strip():
        raise BadInput(
            f'"sort": {json.dumps(raw, ensure_ascii=False, default=str)}: sort must name a measure key',
            next='get {"path": "quest/get", "id": "<N>", "view": "leaderboard", "sort": "barrier"}',
        )
    return raw.strip()


def _sort_spec_for(fr: Any, key: str | None) -> tuple[str, str] | None:
    """``args['sort']`` → ``(key, sense)``: the declared objective sense
    when ``key`` is one, ``min`` for any other measure a candidate
    carries; BadInput naming the carried keys when none does (gr592277)."""
    if key is None:
        return None
    carried = sorted(
        {k for c in (*fr.frontier, *fr.dominated, *fr.unevaluated) for k in c.measures}
        | {k for pc in fr.provisional for k in pc.measures}
    )
    if key not in carried:
        raise BadInput(
            f'"sort": {json.dumps(key, ensure_ascii=False, default=str)}: no candidate carries that measure',
            options=carried,
            next=(
                f"{render_verb('get', 'quest', id='<N>', view='leaderboard', sort=str(carried[0]))}"
                if carried
                else None
            ),
        )
    return key, next((s for k, s in fr.objectives if k == key), "min")


def _shape_fr(fr: Any, *, trusted: bool, sort: tuple[str, str] | None) -> Any:
    """The candidate views' shared ``args={'trusted': true, 'sort': key}``
    transform (gr592277).

    ``trusted`` drops every candidate without an affirmative trust
    verdict (:func:`precis.quest.frontier.candidate_trusted` —
    provisional rows are judged on their wrapped candidate, whose flags
    carry the ``*_untrusted_value`` stash). ``sort`` orders each band
    best-first on its declared sense; unmeasured sinks to the band's
    tail. Bands themselves never re-split — the filter and the sort
    re-cut the rows, not the Pareto partition.
    """
    from precis.quest.frontier import candidate_trusted

    if trusted:
        fr = replace(
            fr,
            frontier=[c for c in fr.frontier if candidate_trusted(c) is True],
            pass_frontier=[c for c in fr.pass_frontier if candidate_trusted(c) is True],
            dominated=[c for c in fr.dominated if candidate_trusted(c) is True],
            provisional=[
                pc for pc in fr.provisional if candidate_trusted(pc.candidate) is True
            ],
            unevaluated=[c for c in fr.unevaluated if candidate_trusted(c) is True],
        )
    if sort is not None:
        key, sense = sort

        def _sk(measures: dict[str, float]) -> tuple[bool, float]:
            v = measures.get(key)
            if not isinstance(v, (int, float)):
                return (True, 0.0)
            return (False, v if sense == "min" else -v)

        fr = replace(
            fr,
            frontier=sorted(fr.frontier, key=lambda c: _sk(c.measures)),
            dominated=sorted(fr.dominated, key=lambda c: _sk(c.measures)),
            provisional=sorted(fr.provisional, key=lambda pc: _sk(pc.measures)),
            unevaluated=sorted(fr.unevaluated, key=lambda c: _sk(c.measures)),
        )
    return fr


def _split_sort(fr: Any, key: str | None) -> tuple[tuple[str, str] | None, str | None]:
    """``args['sort']`` → ``(legacy measure sort, lens sort)``.

    A bare carried measure key keeps its gr592277 meaning (best-first on its
    declared sense, applied before the lens); anything else — ``-col``, a
    non-measure column — goes to the table lens as an explicit column sort.
    """
    if key is None or key.startswith(("-", "+")):
        return None, key
    try:
        return _sort_spec_for(fr, key), None
    except BadInput:
        return None, key


def _lens_args(args: dict[str, Any] | None, lens_sort: str | None) -> dict[str, Any]:
    """``args`` with ``sort`` replaced by the lens-bound part (list sorts pass)."""
    out = dict(args or {})
    if lens_sort is None and isinstance(out.get("sort"), str):
        out.pop("sort")
    elif lens_sort is not None and isinstance(out.get("sort"), str):
        out["sort"] = lens_sort
    return out


def _lens_call(
    quest_id: int, view: str, *, trusted: bool, sort: str | None
) -> Callable[[dict[str, Any]], str]:
    """The literal ``get(...)`` the table-lens footer names for ``args``."""

    def call(a: dict[str, Any]) -> str:
        full = dict(a)
        if trusted:
            full = {"trusted": True, **full}
        if sort is not None and "sort" not in full:
            full["sort"] = sort
        return f"{render_verb('get', 'quest', id=quest_id, view=view, args=full)}"

    return call


def _view_args_line(*, trusted: bool, sort: tuple[str, str] | None) -> str | None:
    """The ``filter:`` note the candidate views print when
    ``trusted``/``sort`` shaped the listing — the answer to "trusted AND
    best" names its own args (gr592277)."""
    bits = []
    if trusted:
        bits.append("trusted only")
    if sort is not None:
        bits.append(f"sorted by {sort[0]} ({sort[1]})")
    return "filter: " + " · ".join(bits) if bits else None


#: Default ``view='logbook'`` page size. At the measured ~280 B/entry of
#: qu164903's 1302-entry, 362 kB notebook (gr537834) fifty entries lands
#: near 14 kB — well under the 24 kB transport cap; ``args={'limit': N}``
#: re-sizes and the trailer's ``next:`` names the older page.
_LOGBOOK_PAGE = 50

#: ``view='literature'`` page size (gr592952) — arrival rows are one line
#: each (~110 B), so 100 rows stay well under the transport cap; the
#: trailer's ``next:`` carries the resolved window + offset.
_LITERATURE_PAGE = 100

#: ``args={'kinds': …}`` values ``view='literature'`` accepts — and its
#: default when the arg is absent: the literature-bearing serving kinds.
#: A structure or concept in the quest's service is not a literature
#: arrival (td702287 review), so absent never means every serves-source
#: kind.
_LITERATURE_KINDS: tuple[str, ...] = ("paper", "finding")

#: The ``lit-search: "<query>" → …`` preamble on a lit-search logbook line
#: — view='literature' parses the query back out for edges minted before
#: ``meta.found_by`` (gr592952). The handles clause runs to the
#: ``; seen``/`` [local`` tails or end of line; handles print ``[pa1]``
#: since gr690465 and bare ``pa1`` before it, so the parse takes both.
_LIT_SEARCH_LINKED_RE = re.compile(
    r'^lit-search: "(.*)" → linked \d+ source\(s\): (.*?)(?:;| \[local |$)'
)


def _literature_offset(value: Any) -> int:
    """``args['offset']`` for ``view='literature'`` paging — >= 0."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BadInput(
            f'"offset": {json.dumps(value, ensure_ascii=False, default=str)}: offset must be an integer >= 0',
            next='get {"path": "quest/get", "id": "<N>", "view": "literature", "offset": 0}',
        )
    return value


def _literature_view_fit(
    render_page: Callable[[int], str],
    *,
    full_body: str,
    page_rows: int,
    ref: Ref,
) -> Callable[[int], str]:
    """The ``budget_fit`` for an over-cap ``view='literature'`` page.

    100 rows of multibyte titles/queries can overrun
    ``PRECIS_MAX_BODY_BYTES`` — and always once the context cap binds —
    and the generic line-fit then cut the trailer, dropping the ``next:``
    continuation and leaving the rest of the window unreachable (review
    td702287). Instead the page cuts at a whole-arrival-row boundary,
    keeps its ``next:`` tail, and the tail's offset points at the first
    omitted row, so following it covers every arrival exactly once —
    the same contract :func:`precis.handlers._links_render._links_view_fit`
    gives ``view='links'``.
    """
    total = body_bytes(full_body)

    def fit(cap: int) -> str:
        if total <= cap:
            return full_body
        lo, hi = 0, page_rows
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if body_bytes(render_page(mid)) <= cap:
                lo = mid
            else:
                hi = mid - 1
        if lo == 0:
            raise ResultBudgetExceeded(
                f"get: literature page is {total} bytes and even one arrival "
                f"row does not fit under the {cap}-byte result budget",
                next=(
                    f"{render_verb('get', 'quest', id=ref.id, view='literature', kinds='paper')}"
                    " — narrow the kind or tighten "
                    "the since/until window"
                ),
            )
        return render_page(lo)

    return fit


#: Compact relative ``since=``/``until=`` — ``30m``/``12h``/``7d``/``2w`` —
#: read as "<n> <unit> ago" off now (gr537834); anything else defers to
#: :func:`_parse_window_bound` (ISO or span).
_LOGBOOK_REL_RE = re.compile(r"^(\d+)([smhdw])$", re.IGNORECASE)
_LOGBOOK_REL_UNITS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
    "w": "weeks",
}


def _logbook_bound(value: Any, field: str, *, now: datetime) -> datetime | None:
    """``args['since']``/``args['until']`` → an aware datetime.

    ISO date/timestamp via :func:`_parse_window_bound` (naive = UTC), or a
    compact ``<n><unit>`` duration — ``7d`` — read as "<n> <unit> ago" off
    ``now``. ``until`` stays exclusive, matching the search contract.
    """
    if value is None:
        return None
    m = _LOGBOOK_REL_RE.match(str(value).strip())
    if m is not None:
        return now - timedelta(
            **{_LOGBOOK_REL_UNITS[m.group(2).lower()]: int(m.group(1))}
        )
    return _parse_window_bound(value, field)


def _logbook_limit(value: Any) -> int:
    """``args['limit']`` as a positive int, default :data:`_LOGBOOK_PAGE`."""
    if value is None:
        return _LOGBOOK_PAGE
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BadInput(
            f'"limit": {json.dumps(value, ensure_ascii=False, default=str)}: limit must be a positive int (entries)',
            next='"limit": 50',
        )
    return value


#: ``view='frontier'`` evidence-ladder page size — the top-N provisional
#: candidates printed when ``args={'trusted': true}`` leaves the confirmed
#: frontier empty (gr592563); ``args={'limit': N}`` widens.
_LADDER_PAGE = 10


def _utc_aware(dt: datetime) -> datetime:
    """``chunks.created_at`` is ``timestamptz`` — aware out of psycopg; a
    hand-built fixture may be naive, which the house convention reads as
    UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_z(dt: datetime) -> str:
    """Full-precision UTC ISO with the house ``Z`` suffix."""
    return _utc_aware(dt).isoformat().replace("+00:00", "Z")


#: ``_frontier_empty_lines``'s cap on the per-axis trusted-complement
#: handle list — past it the count alone prints (gr592277).
_TRUSTED_NAMES_CAP = 10


def _axis_handles(fr: FrontierResult, axis: str) -> tuple[list[str], list[str]]:
    """Return the trusted and untrusted measurements across all bands."""
    from precis.quest.frontier import _merge_provisional_measures

    trusted: list[str] = []
    untrusted: list[str] = []
    for c in (*fr.frontier, *fr.dominated, *fr.unevaluated):
        measures, untrusted_keys = _merge_provisional_measures(c)
        if axis in measures:
            (untrusted if axis in untrusted_keys else trusted).append(c.handle)
    for pc in fr.provisional:
        if axis in pc.measures:
            (untrusted if axis in pc.untrusted_keys else trusted).append(
                pc.candidate.handle
            )
    return trusted, untrusted


def _axis_handle_response(
    quest_id: int, fr: FrontierResult, axis: str, args: dict[str, Any]
) -> Response:
    mode = args.get("class", "untrusted")
    if mode not in ("trusted", "untrusted"):
        raise BadInput(
            "frontier axis class must be trusted or untrusted",
            next="use args={'axis': 'barrier', 'class': 'trusted'}",
        )
    trusted, untrusted = _axis_handles(fr, axis)
    handles = trusted if mode == "trusted" else untrusted
    rows = [{"handle": handle} for handle in handles]
    spec = parse_lens_args(args, columns=["handle"], default_limit=len(rows) or 1)
    call = _lens_call(quest_id, "frontier", trusted=False, sort=None)

    def render(page: list[dict[str, Any]], _cols: list[str]) -> str:
        return ", ".join(row["handle"] for row in page) or "none"

    return lens_response(
        rows,
        spec,
        columns=["handle"],
        render=render,
        call=lambda page: call({"axis": axis, "class": mode, **page}),
        header=f"── {mode} on {axis} ({len(handles)}) ──\n",
        row_unit="candidates",
    )


def _results_where_alias(
    args: dict[str, Any] | None, *, trusted: bool
) -> dict[str, str]:
    alias = {"trusted": "yes"} if trusted else {}
    raw = (args or {}).get("class")
    if raw is None:
        return alias
    key, _, value = raw.partition("=") if isinstance(raw, str) else ("", "", "")
    choices = {
        "trusted": ("yes", "no"),
        "engine": (),
        "gate": ("pass", "blocked"),
        "tier": ("screening", "neb", "verify"),
        "band": ("frontier", "beaten", "provisional", "awaiting"),
    }
    options = choices.get(key)
    if not value or options is None or (options and value not in options):
        raise BadInput(
            f"invalid results class {raw!r}",
            options=list(choices),
            next="use args={'class': 'trusted=yes'} or combine columns with args={'where': {...}}",
        )
    if key in alias and alias[key] != value:
        raise BadInput(
            "results class contradicts the trusted shortcut",
            next='drop "trusted": true to select trusted=no',
        )
    alias[key] = value
    return alias


def _frontier_empty_lines(fr: FrontierResult) -> list[str]:
    """Why the confirmed frontier is empty — the headline under the band.

    An empty frontier means NO candidate is *evaluated* (converged + every
    required objective present), which is not the same as "none converged":
    a quest ranking on an axis the candidates don't carry yet (qu164903's
    13 trusted barriers with no ``span_at_Uopt``, gr345354) read as no
    results. Name the missing required axes with counts, and the optional
    ones so the reader knows which flag already relaxes the split. Where a
    required axis fails on TRUST rather than presence, each count names its
    complement — the converged candidates that DO carry it trusted — while
    few enough to read (gr592277: "barrier ×252" alone never said which
    one candidate carried a barrier worth believing).
    """
    # A converged candidate that lacks a required key sits in ``provisional``
    # (measured, unconfirmed — reasons name the gap) or, with no measures at
    # all, in ``unevaluated``; both are "converged but not evaluated".
    converged = [c for c in fr.unevaluated if c.converged]
    provisional = [pc for pc in fr.provisional if pc.candidate.converged]
    if not converged and not provisional:
        return ["  (none converged yet)"]
    optional = fr.optional
    required = [k for k, _ in fr.objectives if k not in optional]
    missing: Counter[str] = Counter()
    untrusted: Counter[str] = Counter()
    for c in converged:
        for k in required:
            if c.measures.get(k) is None:
                missing[k] += 1
    for pc in provisional:
        for k in required:
            if k in pc.untrusted_keys:
                untrusted[k] += 1
            elif pc.measures.get(k) is None:
                missing[k] += 1
    n = len(converged) + len(provisional)
    why: list[str] = []
    if missing:
        why.append(
            "lack a required objective: "
            + " · ".join(f"{k} ×{c}" for k, c in missing.most_common())
        )
    if untrusted:
        bits = []
        for k, count in untrusted.most_common():
            handles, _ = _axis_handles(fr, k)
            if not handles:
                suffix = " (trusted: none)"
            elif len(handles) <= _TRUSTED_NAMES_CAP:
                suffix = f" (trusted: {', '.join(handles)})"
            else:
                suffix = f" (trusted: {len(handles)} candidates)"
            bits.append(f"{k} ×{count}{suffix}")
        why.append("carry it untrusted: " + " · ".join(bits))
    # split invariant: converged + every required key present ⇒ evaluated
    if not why:  # pragma: no cover
        return ["  (none evaluated yet)"]
    opt = (
        f"; optional (not required): {', '.join(sorted(optional))}" if optional else ""
    )
    return [
        f"  (none evaluated yet — {n} converged candidate(s) {'; '.join(why)}{opt}; "
        'flag an axis {"optional": true} in rubric_objectives to rank without it)'
    ]


#: A create-time ``prio=`` plumbed from ``put`` into ``_create`` (which the
#: base class calls with a fixed arg set). Request-scoped, not an instance
#: attribute: one handler instance serves concurrent calls.
_PUT_PRIO: RequestState[int | None] = RequestState("precis_quest_put_prio", None)


class QuestHandler(NumericRefHandler):
    #: args= keys each verb reads out of ``args`` (gr475332); dispatch
    #: rejects any other key. Keep in step with the verb bodies.
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "get": ArgsSpec(
            {
                "budget",
                "has_fulltext",
                "limit",
                "since",
                "until",
                "axis",
                "class",
                "page_size",
                "offset",
                "format",
                # view='replay' baseline knobs (td610893)
                "trials",
                "seed",
                "top_frac",
                # view='logbook' text filter (gr592279) — kept out of the
                # top-level q= kwarg, which is find-in-ref's door.
                "q",
                # view='logbook' signal filter (gr592952) — keeps only
                # entries whose meta carries that signal (e.g. lit-search).
                "signal",
                # view='literature' arrival listing (gr592952): the window,
                # the ref-kind filter and the paging offset.
                "kinds",
                # candidate-view trust filter + measure sort (gr592277)
                "trusted",
                "sort",
                # table lens (gr592637): where/columns/cursor beside the
                # existing sort/limit, on results/leaderboard/frontier
                "where",
                "columns",
                "cursor",
            }
        ),
    }

    #: ``edit(id=[...])`` repeats the same edit per id in one transaction
    #: (gr514482); the method itself keeps its scalar-id signature.
    edit_id_list: ClassVar[str] = "repeat"

    #: A quest is a consideration scope (gr662069): ``link(rel='considered',
    #: meta={'verdict': …, 'reason': …, 'depth': …})`` records a candidate
    #: verdict on it — the lit-search relevance gate's first consumer
    #: (gr592951). Opens the base ``link``'s meta=/reason= door (gr662070).
    link_meta: ClassVar[bool] = True

    spec: ClassVar[KindSpec] = KindSpec(
        kind="quest",
        title="Quest",
        description=(
            "A perpetual, unachievable striving (the medieval Grail sense) that "
            "pulls subtasks + knowledge acquisition into its service. Never "
            "`done` — lifecycle is active/dormant/abandoned. Body is the "
            "striving statement (+ criteria). Append logbook entries with "
            'create {"path": "quest/put", "id": "<N>", "text": "<text>", '
            '"entry": "hypothesis"}; rewrite the founding '
            "statement in place with "
            'create {"path": "quest/edit", "id": "<N>", "mode": "replace", '
            '"text": "<text>"} '
            "(logbook/links/tags untouched); mark serving work with "
            'create {"path": "<kind>/link", "id": "<id>", "target": "quest:<N>", '
            '"rel": "serves"}. '
            'search {"t": "quest", "view": "roots"} (or '
            "id='/roots') draws the serves DAG from its roots — the top-level "
            "strivings; view='tree' rolls up the "
            "servers + deed ledger + health + gaps; view='gaps' (per quest) or "
            "id='/gaps' (all active quests) surfaces the exploration queue; "
            "view='synthesis' the writer's graph linearisation — directions, "
            "served evidence and live frontier figures as MCP images; "
            "view='dossier' the deprecated pinned synthesis (kept for quests "
            "not yet converted); view='frontier' "
            "the Pareto frontier of candidate materials (banded); "
            "view='leaderboard' the same frontier as a TOON design table; "
            "view='results' a lineage-ordered results table (one row per "
            "candidate across every band, dopant/site/co-adsorbate columns; "
            '"format": "text" prints the tick prompt\'s fixed-width '
            'copy instead); those three take "trusted": true (only '
            'affirmatively-trusted candidates) and "sort": "<measure>" '
            "(rank rows by any carried measure, on its declared objective "
            "sense); they also take the table lens (gr592637): "
            "args={'where': {col: value|[set]|{'min','max'}}, 'sort': '-col', "
            "'columns': [...], 'limit': N, 'cursor': token} — the footer "
            "carries the matched count, aggregates of the rows left out and "
            "the exact next call; "
            "view='series' the controlled series among them (one axis varied "
            "per block); view='measures' the best live measured value per "
            "measurand over everything serving it; view='pourbaix' the "
            "per-candidate surface-Pourbaix validity maps; view='replay' "
            "the measured history as an optimisation benchmark (top-5% "
            "coverage + regret vs a seeded random baseline); "
            "view='considerations' the quest's scoped verdict ledger — "
            "current rel='considered' verdicts, the reopen queue and the "
            'judgment history ("limit": "<N>", "offset": "<M>" pages it). '
            "See ``quest-layer`` (git-only)."
        ),
        supports_get=True,
        supports_search=True,
        supports_search_hits=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_tag=True,
        supports_link=True,
        is_numeric=True,
        id_required=False,
        note_like=True,
        # edit()'s accepted modes — see todo.py's identical annotation
        # (gr292913) for why an omitted mode= still needs this declaration.
        # 'pause'/'resume' (td573297) are the one-click MCP twin of the
        # /work web buttons: they stamp/lift STATUS:paused on the quest's
        # live strategic roots and flip the quest's own STATUS, never a
        # text/meta rewrite.
        edit_modes=("replace", "pause", "resume"),
    )

    kind: ClassVar[str] = "quest"
    sense: ClassVar[str] = "quest"

    #: Every quest is born striving.
    default_tags_on_create: ClassVar[tuple[str, ...]] = ("STATUS:active",)

    #: Emit an embeddable ``card_combined`` (the statement) so the quest is a
    #: vector — the substrate for the alignment floor + reading calibration.
    emits_card: ClassVar[bool] = True

    #: An overflowing queryless list names its ``STATUS:`` groups
    #: (gr639965) — the lifecycle is the grouping every quest carries,
    #: and queryless browse excludes only ``STATUS:abandoned``, so the
    #: line contrasts the live states. Closed-namespace axis, unlike
    #: memory's open one; the narrowing door is still a ``tags=`` paste
    #: (``STATUS:active`` is a live filter).
    facet_closed_axis: ClassVar[str | None] = "STATUS"

    #: Ref id of the most recent create, captured in ``_render_create_ack`` so
    #: the ``_create`` override can apply a create-time ``PRIO:`` to the column
    #: after the base transaction commits (the base insert doesn't take prio).
    _last_created_id: int | None = None

    # ── create: sync a create-time PRIO: into the prio column ────────

    def _create(
        self,
        *,
        text: str | None,
        tags: list[str] | None,
        link: str | None,
        rel: str | None = None,
        auto_refresh_days: int | None = None,
        put_meta: dict[str, Any] | None = None,
    ) -> Response:
        tags, prio_from_tag = _split_prio(tags)
        if (put_prio := _PUT_PRIO.get()) is not None:
            # An explicit ``put(prio=)`` wins over the tag alias.
            prio_from_tag = put_prio
        resp = super()._create(
            text=text,
            tags=tags,
            link=link,
            rel=rel,
            auto_refresh_days=auto_refresh_days,
        )
        if prio_from_tag is not None and self._last_created_id is not None:
            self.store.set_prio(self._last_created_id, prio_from_tag)
        return resp

    # ── list-view filters (id='/<view>') ────────────────────────────

    def _supported_list_views(self) -> tuple[str, ...]:
        # /recent (base) + the lifecycle shorthands + /gaps (the corpus-wide
        # exploration queue) + /roots (the serves DAG drawn from its roots —
        # gr634363; same render as search(view='roots')). `active` is the
        # daily reach ("what are we striving toward?"); dormant/abandoned
        # surface the set-aside + renounced strivings; /gaps rolls up what
        # is thin across every active quest.
        return ("recent", "active", "dormant", "abandoned", "gaps", "roots")

    def _search_view_names(self) -> frozenset[str]:
        # view='roots' (gr634363) lives on search(); get(view='roots') with
        # no id redirects to the search spelling instead of dying on the
        # generic "requires id=".
        return frozenset({"roots"})

    def _list_view(self, view: str) -> Response | None:
        if view in ("active", "dormant", "abandoned"):
            return self._list_by_tags([f"STATUS:{view}"], page_size=20)
        if view == "gaps":
            return self._render_gaps_dashboard()
        if view == "roots":
            return self._render_roots_forest()
        return super()._list_view(view)

    # ── tag: guard the perpetual lifecycle ──────────────────────────

    def tag(  # type: ignore[override]
        self,
        *,
        id: str | int,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        prio: int | None = None,
        reason: str | None = None,
        **_kw: Any,
    ) -> Response:
        # A quest never completes: reject any STATUS value outside the
        # active/dormant/abandoned lifecycle before the generic tag path
        # (which would happily accept STATUS:done from the shared union).
        for t in add or []:
            if isinstance(t, str) and t.startswith("STATUS:"):
                val = t.split(":", 1)[1].strip()
                if val not in _LIFECYCLE:
                    raise BadInput(
                        f"STATUS:{val} is not a quest lifecycle state — a quest "
                        "is a perpetual striving with no `done`",
                        options=sorted(_LIFECYCLE),
                        next="STATUS: is one of active / dormant / abandoned",
                    )
        # ``PRIO:`` → the canonical prio column (the striving weight slice 2's
        # reweighting reads), stripped from the tag set like todo does. A bare
        # ``PRIO:*`` in remove clears the column. An explicit ``prio=`` kwarg
        # (declared at the verb level alongside todo's) wins over the tag
        # alias.
        prio = validate_prio(prio)
        add, prio_from_tag = _split_prio(add)
        clear_prio = False
        if remove:
            kept = [t for t in remove if prio_tag_int(t) is None]
            clear_prio = len(kept) != len(remove)
            remove = kept or None
        if prio is None:
            prio = prio_from_tag
        if prio is not None or clear_prio:
            ref_id = self._coerce_id(id)
            self._resolve_live_ref(ref_id)
            self.store.set_prio(ref_id, prio)
            if not add and not remove:
                # Only a prio write happened — the base tag() would reject an
                # otherwise-empty call.
                shown = (
                    f"prio={prio_display(prio)}" if prio is not None else "prio=cleared"
                )
                # The prio write above committed on its own connection; the
                # gr504803 audit row lands right after it.
                self._record_tag_reason(ref_id, reason)
                return Response(body=f"set {shown} on {self._sense()} id={ref_id}")
        return super().tag(id=id, add=add, remove=remove, reason=reason, **_kw)

    # ── put: create or append a logbook entry ───────────────────────

    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        mode: str | None = None,
        tags: list[str] | None = None,
        untags: list[str] | None = None,
        link: str | None = None,
        unlink: str | None = None,
        rel: str | None = None,
        entry: str | None = None,
        by: str | None = None,
        cost: float | None = None,
        prio: int | None = None,
        # Blind-retry dedupe (gr658432): on a create the key stamps
        # ``meta.idem_key`` on the minted ref; on ``id=N + text`` it
        # dedupes the appended logbook entry instead.
        idem_key: str | None = None,
        **_kw: Any,
    ) -> Response:
        # ``put(id=N, text=…)`` appends a quest_log chunk — the logbook-entry
        # idiom for this kind (mirrors gripe's comment append). The base
        # NumericRefHandler.put rejects id-presence unconditionally, so we
        # intercept before delegating.
        if id is not None:
            if prio is not None:
                # Reject rather than silently drop — priority mutation on
                # an existing quest goes through tag().
                raise BadInput(
                    "prio= is not accepted when appending a logbook entry",
                    next=f"use {render_verb('tag', self.kind, id=id, prio=prio)}",
                )
            if text is None or not text.strip():
                raise BadInput(
                    f"appending a logbook entry to {self._sense()} id={id!r} "
                    "requires text=",
                    next=(
                        f"{render_verb('put', self.kind, id=id, text='what happened', entry='observation')}"
                    ),
                )
            # Tags / mode belong on tag() against the ref, not the append
            # path; link=/unlink=/rel= ride along in one transaction.
            if tags is not None or untags is not None:
                raise BadInput(
                    "tags=/untags= are not accepted when appending a logbook entry",
                    next=(
                        f"use {render_verb('tag', self.kind, id=id, add=['<tag>'])}"
                        f" or {render_verb('tag', self.kind, id=id, remove=['<tag>'])}"
                    ),
                )
            if mode is not None:
                raise BadInput(
                    f"mode= is not accepted on {self._sense()} put",
                    next=f"{render_verb('delete', self.kind, id=id)}",
                )
            return self._append_then_link(
                lambda: self._append_log(
                    id=id,
                    text=text,
                    entry=entry,
                    by=by,
                    cost=cost,
                    idem_key=idem_key,
                ),
                id=id,
                link=link,
                unlink=unlink,
                rel=rel,
                what="logbook entry",
            )
        # Create path: plumb a create-time ``prio=`` into ``_create`` via a
        # request-scoped slot (``_PUT_PRIO``, as todo / gripe do). The
        # ``PRIO:`` tag alias keeps working; the explicit kwarg wins.
        with _PUT_PRIO.bind(validate_prio(prio)):
            return super().put(
                id=id,
                text=text,
                mode=mode,
                tags=tags,
                untags=untags,
                link=link,
                unlink=unlink,
                rel=rel,
                idem_key=idem_key,
            )

    def _append_log(
        self,
        *,
        id: str | int,
        text: str,
        entry: str | None,
        by: str | None,
        cost: float | None,
        idem_key: str | None = None,
    ) -> Response:
        entry_type = (entry or _DEFAULT_ENTRY).strip().lower()
        if entry_type not in _ENTRY_TYPES:
            raise BadInput(
                f"unknown logbook entry type {entry!r}",
                options=sorted(_ENTRY_TYPES),
                next=(
                    "entry= is one of: " + ", ".join(sorted(_ENTRY_TYPES)) + " "
                    "(a milestone is a deed; a cost feeds the tote)"
                ),
            )
        by_who = (by or _DEFAULT_BY).strip().lower()
        if by_who not in _BY_VALUES:
            raise BadInput(
                f"unknown logbook author {by!r}",
                options=sorted(_BY_VALUES),
                next="by= is one of: " + ", ".join(sorted(_BY_VALUES)),
            )
        ref_id = self._coerce_id(id)
        ref = self._resolve_live_ref(ref_id)
        # Shared append path (precis.quest.logbook) — the same insert the
        # autonomous quest_tick writes through, so there is one logbook writer.
        receipt = StructureLinkReceipt()
        key = normalize_key(idem_key, kind=self.kind) if idem_key is not None else None

        def _insert() -> int:
            return _append_logbook_entry(
                self.store,
                ref.id,
                text=text,
                entry_type=entry_type,
                by=by_who,
                cost=cost,
                link_receipt=receipt,
                extra_meta={"idem_key": key} if key is not None else None,
            )

        if key is not None:
            # Lock-then-lookup inside one pinned transaction (gr658432):
            # a retried append under the same key returns the first
            # entry's block handle instead of logging a duplicate.
            with self.store.atomic() as conn:
                conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (idem_lock_key(f"{_LOG_KIND}:{ref.id}:{key}"),),
                )
                hit = next(
                    (
                        c
                        for c in self.store.chunks.list_chunks_for_ref(ref.id)
                        if c.chunk_kind == _LOG_KIND
                        and (c.meta or {}).get("idem_key") == key
                    ),
                    None,
                )
                if hit is not None:
                    block = handle_registry.format_handle("quest", ref.id)
                    return Response(
                        body=(
                            f"existing logbook entry on {self._sense()} "
                            f"id={ref.id} for idem_key={key!r} "
                            f"({block}~{hit.ord}; returning it instead of "
                            "appending a duplicate)"
                        ),
                        reused=True,
                    )
                entry_no = _insert()
        else:
            entry_no = _insert()
        deed = " (a deed)" if entry_type == "milestone" else ""
        # The ack prints the linkable block handle, not the bare 1-based
        # entry number — '~N' selects a chunk by its 0-based ord, so the
        # bare number missed by one as a link target (gr511468).
        block = f"{handle_registry.format_handle('quest', ref.id)}~{entry_no - 1}"
        links = (
            f"; {receipt.summary()}"
            if receipt.linked or receipt.skipped or receipt.failed
            else ""
        )
        return Response(
            body=f"logged {entry_type} on {self._sense()} id={ref.id}{deed} ({block}){links}"
        )

    # ── search: title search + scope= inside one logbook ───────────

    def search(
        self,
        *,
        q: str | None = None,
        scope: str | int | None = None,
        within: str | int | None = None,
        chunk_scope: str | None = None,
        mode: str | None = None,
        view: str | None = None,
        sort: str | None = None,
        page_size: int = 10,
        page: int = 1,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        # ``args={'roots': true}`` — the ``view='roots'`` forest spelled as
        # a flag (gr634363); declared so it survives the accepted-kwargs
        # gate. Both spellings given must agree.
        roots: bool | None = None,
        **kw: Any,
    ) -> Response:
        """``scope='qu<N>'`` — ranked hits inside ONE quest's logbook
        (gr592279).

        Without a scope this is the base numeric-ref search (the striving
        statement, one row per quest). With one, the hits are the
        ``quest_log`` *entries* (``ql<cid>`` handles), ranked by ``q`` —
        the read ``view='logbook'`` can't give on a 2,653-entry notebook.
        ``args={'within': 'qu<N>'}`` is the same door in args= spelling,
        and a ``chunk_scope`` value naming a quest resolves to it too
        (the shape agents reached for first).

        ``view='roots'`` (gr634363) is the corpus-wide read instead: the
        live ``serves`` DAG drawn from its roots — the quests that serve
        no other live quest — so the top-level strivings list in one
        call, each with its sub-quest ladder indented beneath.
        """
        q = fold_match_all_q(q)
        if within is not None:
            if scope is not None and str(scope).strip() != str(within).strip():
                raise BadInput(
                    f'scope={scope!r} and "within": {json.dumps(within, ensure_ascii=False, default=str)} disagree',
                    next="pass one — they are the same door",
                )
            scope = within
        if scope is None and isinstance(chunk_scope, str):
            parsed_scope = handle_registry.parse(chunk_scope.strip())
            if parsed_scope is not None and parsed_scope[0] == self.kind:
                # ``args={'chunk_scope': 'qu<N>'}`` — memory's title/body
                # scope knob re-aimed at one quest. This kind has no
                # title/body split, so treat it as the within-scope it
                # names; 'title'/'body' still fold away below.
                scope = chunk_scope
                chunk_scope = None
        if roots:
            if view not in (None, "roots"):
                raise BadInput(
                    f'view={view!r} and "roots": true disagree',
                    next='pass one — search {"t": "quest", "view": "roots"}',
                )
            view = "roots"
        if scope is None:
            if view == "roots":
                # The corpus-wide read the flat listing can't give
                # (gr634363): which live quests serve no other quest.
                return self._roots_forest(
                    q=q,
                    sort=sort,
                    page=page,
                    mode=mode,
                    chunk_scope=chunk_scope,
                    exclude_ref_ids=exclude_ref_ids,
                    include_ref_ids=include_ref_ids,
                    extras=kw,
                )
            if view not in (None, "ids", "list", "index", "count"):
                raise BadInput(
                    f"unknown view {view!r} for {render_verb('search', self.kind)}",
                    options=["roots", "count"],
                    next=(
                        f"{render_verb('search', self.kind, view='roots')} — the "
                        "serves DAG drawn from its roots · view='count' "
                        '("group_by": "state") for filtered totals'
                    ),
                )
            return super().search(
                q=q,
                chunk_scope=chunk_scope,
                mode=mode,
                view=view,
                sort=sort,
                page_size=page_size,
                page=page,
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
                **kw,
            )
        # The scope pins the ref; every filter that selects *refs*
        # (tags=/status=/link=, id range, the browse sorts, a dated
        # window, the count/group_by facets) is unanswerable inside one
        # logbook. Refuse them loudly rather than drop them — the
        # silent-drop version of this call is the gripe.
        unapplied = sorted(
            [k for k, v in kw.items() if v not in (None, "", [], {})]
            + (["chunk_scope"] if chunk_scope not in (None, "") else [])
        )
        if unapplied:
            raise BadInput(
                f"{unapplied} {'is' if len(unapplied) == 1 else 'are'} not "
                f"applied by a scoped {self._sense()} search — scope= already "
                "pins the ref",
                next=(
                    'search {"t": "quest", "q": "…", "scope": "qu<id>"} — the '
                    'dated/bounded listing is get {"path": "quest/get", "id": "<id>", "view": "logbook", "since": "7d", "until": "<until>", "limit": "<N>"}'
                ),
            )
        if view not in (None, "ids", "list"):
            raise BadInput(
                f"unknown view {view!r} for a scoped {self._sense()} search",
                options=["ids", "list"],
                next='search {"t": "quest", "q": "…", "scope": "qu<id>", "view": "ids"}',
            )
        if sort not in (None, "relevance", "recency"):
            raise BadInput(
                f"sort={sort!r} is not applied by a scoped {self._sense()} "
                "search — hits rank by q=; 'recency' re-orders them newest-first",
                options=["relevance", "recency"],
                next='search {"t": "quest", "q": "…", "scope": "qu<id>"}',
            )
        ref = self._resolve_logbook_scope(scope)
        if q is None or not q.strip():
            raise BadInput(
                f"scope={scope!r} narrows the search to {self._sense()} "
                f"{ref.id}'s logbook — it still needs q=",
                next=(
                    f"{render_verb('search', 'quest', q='…', scope=f'qu{ref.id}')} — or the "
                    f"bounded listing: {render_verb('get', 'quest', id=ref.id, view='logbook', since='7d')}"
                ),
            )
        try:
            offset = max(0, (int(page) - 1) * int(page_size))
        except (TypeError, ValueError):
            raise BadInput(
                f"page=/page_size= must be integers, got page={page!r}, "
                f"page_size={page_size!r}",
                next='search {"t": "quest", "q": "…", "scope": "qu<id>", "page_size": 20}',
            ) from None
        recency = sort == "recency"
        hits = self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec_for(getattr(self.hub, "embedder", None), q, mode),
            mode=mode,
            kind=self.kind,
            scope_ref_id=ref.id,
            chunk_kinds=[_LOG_KIND],
            # recency re-orders BEFORE the page is cut: slicing the
            # relevance-ranked pool first would drop newer entries that
            # scored under the cutoff (td626940). The pool is bounded by
            # one quest's logbook, so fetch it whole and slice after the
            # re-order.
            limit=(
                max(len(self._log_entries(ref.id)), 1) if recency else int(page_size)
            ),
            offset=0 if recency else offset,
            # Same lift as paper's scope= (gr510534): inside one logbook
            # "the closest entries this quest has" IS an honest answer —
            # a natural-language query must not come back empty while
            # keywords hit.
            max_distance=None,
            exclude_ref_ids=exclude_ref_ids,
            include_ref_ids=include_ref_ids,
        )
        pool_size = len(hits)
        if recency:
            hits.sort(
                key=lambda h: (
                    _utc_aware(h[0].created_at)
                    if h[0].created_at
                    else datetime.min.replace(tzinfo=UTC)
                ),
                reverse=True,
            )
            hits = hits[offset : offset + int(page_size)]
        total = max(
            self.store.chunks.count_chunks_lexical(
                q=q,
                kind=self.kind,
                scope_ref_id=ref.id,
                chunk_kinds=[_LOG_KIND],
                exclude_ref_ids=exclude_ref_ids,
                include_ref_ids=include_ref_ids,
            ),
            pool_size,
        )
        search_trace.page([f"ql{block.id}" for block, _ref, _s in hits], rendered=True)
        return self._render_logbook_hits(ref, hits, q=q, total=total, view=view)

    def _resolve_logbook_scope(self, scope: str | int) -> Ref:
        """``scope=`` → the live quest whose logbook is searched.

        Accepts the record handle (``qu<N>``), a logbook-entry handle
        (``ql<N>`` → its owning quest), ``quest:<id>``, or a bare int —
        the same spellings the eye + logbook prints emit.
        """
        if isinstance(scope, str):
            s = scope.strip()
            resolved = self.store.resolve_handle(s)
            if resolved is not None:
                if resolved.kind != self.kind:
                    raise BadInput(
                        f"scope={scope!r} resolves to a {resolved.kind} — a "
                        "scoped logbook search names one quest",
                        next='search {"t": "quest", "q": "…", "scope": "qu<id>"}',
                    )
                return self._resolve_live_ref(resolved.ref_id)
            if handle_registry.parse(s) is not None:
                # Well-formed handle naming no live row — NotFound like
                # paper's scope= (gr340059), not a slug-shaped BadInput.
                raise NotFound(
                    f"quest handle {s!r} not found",
                    next='search {"t": "quest", "q": "…"} to find one',
                )
        return self._resolve_live_ref(self._coerce_id(scope))

    def _logbook_hits(
        self,
        ref_id: int,
        q: str,
        *,
        limit: int,
    ) -> list[tuple[ChunkRow, float]]:
        """Ranked ``quest_log`` chunk hits inside one quest — the shared
        retrieval behind ``search(scope=)`` and ``view='logbook'``'s
        ``args={'q': …}`` (gr592279)."""
        return [
            (block, score)
            for block, _ref, score in self.store.chunks.search_chunks(
                q=q,
                query_vec=query_vec_for(getattr(self.hub, "embedder", None), q, None),
                kind=self.kind,
                scope_ref_id=ref_id,
                chunk_kinds=[_LOG_KIND],
                limit=limit,
                max_distance=None,
            )
        ]

    @staticmethod
    def _logbook_entry_head(block: ChunkRow) -> str:
        """The ``### ql<cid> ~<ord> · <etype> · <stamp> · <by>`` hit line —
        the plain logbook header plus the entry's linkable handle."""
        bmeta = block.meta or {}
        etype = bmeta.get("entry_type", "note")
        by = bmeta.get("by", "?")
        stamp = (
            _utc_aware(block.created_at).strftime("%Y-%m-%d %H:%MZ")
            if block.created_at
            else "?"
        )
        cost = bmeta.get("cost")
        cost_s = f" cost={cost:g}" if cost else ""
        handle = handle_registry.chunk_head_label("quest", block.id, block.ord, None)
        return f"### {handle} · {etype} · {stamp} · {by}{cost_s}"

    def _render_logbook_hits(
        self,
        ref: Ref,
        hits: list[tuple[ChunkRow, Ref, float]],
        *,
        q: str,
        total: int,
        view: str | None,
    ) -> Response:
        """Render the scoped logbook hits: headline + one block per entry."""
        if not hits:
            body = f"no logbook entries in {self._sense()} {ref.id} match {q!r}"
            body += render_next_section(
                [
                    (
                        f"{render_verb('search', 'quest', q='broader term', scope=f'qu{ref.id}')}",
                        "loosen the query",
                    ),
                    (
                        f"{render_verb('get', 'quest', id=ref.id, q=q)}",
                        "literal find-in-ref instead",
                    ),
                    (
                        f"{render_verb('get', 'quest', id=ref.id, view='logbook')}",
                        "page the notebook newest-first",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        lines = [
            format_search_headline(
                n_returned=len(hits),
                total=total,
                noun=f"{self._sense()} {ref.id} logbook match",
                query=q,
            )
        ]
        if view == "ids":
            lines.extend(f"ql{block.id}" for block, _r, _s in hits)
        elif view == "list":
            for block, _r, _s in hits:
                first = next(
                    (
                        ln.strip()
                        for ln in (block.text or "").splitlines()
                        if ln.strip()
                    ),
                    "",
                )
                lines.append(
                    f"ql{block.id} ~{block.ord} — {self._snippet(first, max_chars=100)}"
                )
        else:
            for block, _r, score in hits:
                lines.append(
                    f"\n{self._logbook_entry_head(block)}  (score={score:.4f})\n"
                    f"{self._snippet(block.text)}"
                )
        return Response(body="\n".join(lines), result_count=len(hits))

    # ── edit: in-place rewrite of the founding striving statement ────

    def edit(
        self,
        *,
        id: str | int | None = None,
        mode: str = "replace",
        text: str | None = None,
        meta: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        """In-place rewrite of the founding striving statement (``refs.title``),
        and/or a patch-merge onto the quest's ``meta`` (allowlisted).

        Only ``mode='replace'`` is supported. ``text=`` mirrors ``memory``/
        ``todo``'s edit: same id, same ``STATUS:``/``PRIO:`` tags, same
        logbook entries, same ``serves``/``served-by`` links — only the
        statement text changes. The old wording lands in ``ref_events`` as a
        ``body_replaced`` row (``view='log'`` for the diff). Distinct from
        the logbook append (``put(id=N, text=…, args={'entry': …})``), which never
        touches the founding text; this is the "wordsmith the striving,
        keep everything else" verb (gripe 169979).

        ``meta=`` is a **closed allowlist**
        (:data:`_META_ALLOWED_KEYS` — ``compute_lane``/``quest_type``/``quest_body``/
        ``rubric_objectives``/``demand``/``supply``/
        ``operating_conditions``/``environment_space``/``reaction_config``),
        patch-merged via
        ``store.stamp_ref_meta`` (existing keys outside the patch untouched —
        never a whole-dict clobber; ``reaction_config`` itself shallow-merges
        into the stored config so a ``network_her`` flip keeps ``slab``/
        ``mlip``/``search`` — gr489168) and logged as a ``meta_patched``
        ``ref_events`` row (``view='log'``). An unknown key is refused naming the
        allowlist, mirroring ``todo.tag()``'s ``check_meta_keys_promotable``
        gate; ``demand``/``supply`` are shape-checked (a ``supply`` axis with
        no ``evidence`` is refused — no number, no rung), and operating
        conditions require finite point coordinates and valid optional spans.
        May be combined
        with ``text=`` in one call, or passed alone (no ``text=`` required)
        — the incident-response path: ``edit(kind='quest', id=N,
        meta={'compute_lane': 'off'})`` needs no statement rewrite
        (``quest-tick-incident-fix.md``).

        ``mode='pause'``/``mode='resume'`` (td573297, no ``text=``/``meta=``)
        are the MCP twin of the /work web page's per-quest Pause/Resume
        buttons: pause stamps ``STATUS:paused`` + a ``paused-by:quest`` tag
        on every live strategic root (a ``serves``-linked todo with
        ``meta.rotation_root`` true, not already ``done``/``won't-do``) that
        isn't already paused by hand, moves the quest to
        ``STATUS:dormant``, and appends one logbook line naming the actor
        and the roots touched; resume lifts ``STATUS:paused`` + the stamp
        only from roots carrying it, moves the quest back to
        ``STATUS:active``, and appends the matching line. Neither cancels a
        job. Both are idempotent — a second pause/resume touches nothing
        and says so.
        """
        if id is None:
            raise BadInput(
                'create {"path": "quest/edit"} requires id=',
                next='create {"path": "quest/edit", "id": "<N>", "mode": "replace", "text": "new striving statement"}',
            )
        if mode in ("pause", "resume"):
            if text is not None or meta is not None:
                raise BadInput(
                    f"{render_verb('edit', 'quest', mode=mode)} accepts only id= — "
                    "no text=/meta=",
                    next=f"{render_verb('edit', 'quest', id=id, mode=mode)}",
                )
            ref_id = self._coerce_id(id)
            ref = self._resolve_live_ref(ref_id)
            return (
                self._pause_quest(ref) if mode == "pause" else self._resume_quest(ref)
            )
        # A meta-only patch rewrites no text, so mode= has nothing to select
        # and is not required. It cannot simply be validated either: the
        # tool-layer ``tools/core.py::edit`` defaults mode= to the file-kind
        # ``'find-replace'`` (see todo.py's KindSpec annotation, gr292913),
        # so an omitted mode= arrives here as a value this kind rejects —
        # which would make the incident-response shape this path exists for
        # (``edit(kind='quest', id=N, meta={'compute_lane': 'off'})``)
        # unreachable over the MCP door.
        meta_only = meta is not None and (text is None or not text.strip())
        if not meta_only:
            require_mode(spec=self.spec, verb="edit", mode=mode)
        ref_id = self._coerce_id(id)
        ref = self._resolve_live_ref(ref_id)

        meta_changed: list[str] = []
        if meta is not None:
            unknown = sorted(set(meta) - _META_ALLOWED_KEYS)
            if unknown:
                allowed = ", ".join(sorted(_META_ALLOWED_KEYS))
                raise BadInput(
                    f'create {{"path": "quest/edit", "meta": "<meta>"}} key(s) {unknown} not '
                    f"allowed — the allowlist is [{allowed}]",
                    options=sorted(_META_ALLOWED_KEYS),
                    next=(
                        "drop the unrecognised key(s); other quest meta is "
                        'set at create time via create {"path": "quest/put"}'
                    ),
                )
            _check_demand_meta(meta)
            _check_supply_meta(meta)
            _check_operating_conditions(meta)
            _check_environment_space(meta)
            _check_reaction_config(meta)
            _check_lit_gate(meta)
            _check_fidelity_meta(meta)
            if "quest_type" in meta and meta["quest_type"] not in ("slab", "molecular"):
                raise BadInput(
                    "meta.quest_type must be 'slab' or 'molecular'",
                    options=["slab", "molecular"],
                )
            patch = dict(meta)
            # ``reaction_config`` is itself a dict: merge the patch into the
            # stored config rather than clobbering its sibling keys — a
            # ``network_her`` flip keeps ``slab``/``mlip``/``search``
            # (gr489168).
            if "reaction_config" in patch:
                prev_rc = (ref.meta or {}).get("reaction_config")
                merged_rc = dict(prev_rc) if isinstance(prev_rc, dict) else {}
                merged_rc.update(patch["reaction_config"])
                patch["reaction_config"] = merged_rc
            old_vals = {k: (ref.meta or {}).get(k) for k in patch}
            with self.store.tx() as conn:
                self.store.stamp_ref_meta(ref_id, patch, conn=conn)
                self.store.append_event(
                    ref_id,
                    source="agent",
                    event="meta_patched",
                    payload={"old": old_vals, "new": patch},
                    conn=conn,
                )
            meta_changed = sorted(meta)

        if text is None or not text.strip():
            if not meta_changed:
                raise BadInput(
                    'create {"path": "quest/edit", "mode": "replace"} requires text= '
                    "(or meta= to patch compute_lane/quest_body/"
                    "rubric_objectives/demand/supply/operating_conditions/environment_space/"
                    "reaction_config)",
                    next=(
                        'create {"path": "quest/edit", "id": "<N>", "mode": "replace", "text": "new striving statement"}'
                        " or "
                        'create {"path": "quest/edit", "id": "<N>", "meta": {"compute_lane": "off"}}'
                    ),
                )
            return Response(
                body=(f"patched meta {meta_changed} on {self._sense()} id={ref.id}.")
            )

        with self.store.tx() as conn:
            old_text = self.store.replace_ref_text(
                ref.id, text, source="agent", conn=conn
            )
            if self.emits_card:
                # Re-embed the card so search/alignment reads the rewritten
                # statement, not the stale one (DELETE+INSERT re-enters the
                # embed worker's queue).
                self.store.chunks.upsert_card_combined(ref.id, text, conn=conn)
        old_words = len((old_text or "").split())
        new_words = len(text.split())
        meta_note = f" meta patched: {meta_changed}." if meta_changed else ""
        return Response(
            body=(
                f"replaced striving statement of {self._sense()} id={ref.id} "
                f"({old_words} → {new_words} words).{meta_note} "
                "logbook/links/tags untouched. view='log' for the full diff."
            )
        )

    # ── edit(mode='pause'|'resume'): park/unpark the strategic roots ──

    def _strategic_roots(self, quest_id: int) -> list[Ref]:
        """Live-or-not todos ``serves``-linked to ``quest_id`` carrying
        ``meta.rotation_root`` — the quest's strategic roots, the same set
        :func:`precis.todo.work_view._todo_servers` renders as the quest's
        expansion, narrowed to the rotation-root rows pause/resume acts on."""
        links = self.store.links_for(quest_id, direction="in", relation="serves")
        ids = {ln.src_ref_id for ln in links}
        if not ids:
            return []
        refs = self.store.fetch_refs_by_ids(ids, include_deleted=False)
        return [
            r
            for r in refs.values()
            if r.kind == "todo" and (r.meta or {}).get("rotation_root")
        ]

    def _root_status(self, root_id: int) -> tuple[str, list[Tag]]:
        tags = self.store.tags_for(root_id)
        return (_status_of(tags) or "open"), tags

    def _quest_log_pause_resume(
        self, quest_id: int, *, verb: str, root_ids: list[int]
    ) -> None:
        actor = _current_actor()
        roots_text = (
            ", ".join(handle_registry.format_handle("todo", i) for i in root_ids)
            or "none"
        )
        _append_logbook_entry(
            self.store,
            quest_id,
            text=f"{verb} by {actor}: roots {roots_text}",
            entry_type="decision",
            by=_logbook_by(actor),
        )

    def _pause_quest(self, ref: Ref) -> Response:
        """``STATUS:paused`` + :data:`_PAUSED_BY_QUEST` onto every live
        strategic root not already paused (a root paused by hand is left
        alone and not stamped), then the quest to ``STATUS:dormant``.
        Idempotent: a second pause touches nothing."""
        todos = self.hub.sibling("todo")
        paused: list[int] = []
        for root in sorted(self._strategic_roots(ref.id), key=lambda r: r.id):
            status, _tags = self._root_status(root.id)
            if status in ("done", "won't-do", "paused"):
                continue
            todos.tag(id=root.id, add=["STATUS:paused", _PAUSED_BY_QUEST])
            paused.append(root.id)
        already_dormant = _status_of(self.store.tags_for(ref.id)) == "dormant"
        if not already_dormant:
            self.tag(id=ref.id, add=["STATUS:dormant"])
        if not paused and already_dormant:
            return Response(
                body=f"{self._sense()} id={ref.id} is already paused — no change"
            )
        self._quest_log_pause_resume(ref.id, verb="paused", root_ids=paused)
        roots_text = (
            ", ".join(handle_registry.format_handle("todo", i) for i in paused)
            or "none"
        )
        return Response(
            body=(
                f"paused {self._sense()} id={ref.id}: {len(paused)} root(s) "
                f"paused ({roots_text}); quest STATUS:dormant. logbook: see "
                "view='logbook'."
            )
        )

    def _resume_quest(self, ref: Ref) -> Response:
        """Lift ``STATUS:paused`` + :data:`_PAUSED_BY_QUEST` only from roots
        carrying that stamp — a root paused by hand before the quest pause
        stays paused — then the quest back to ``STATUS:active``. Idempotent:
        a second resume touches nothing."""
        todos = self.hub.sibling("todo")
        resumed: list[int] = []
        for root in sorted(self._strategic_roots(ref.id), key=lambda r: r.id):
            _status, tags = self._root_status(root.id)
            if not any(
                t.namespace == "open" and t.value == _PAUSED_BY_QUEST for t in tags
            ):
                continue
            todos.tag(id=root.id, add=["STATUS:open"], remove=[_PAUSED_BY_QUEST])
            resumed.append(root.id)
        already_active = _status_of(self.store.tags_for(ref.id)) == "active"
        if not already_active:
            self.tag(id=ref.id, add=["STATUS:active"])
        if not resumed and already_active:
            return Response(
                body=f"{self._sense()} id={ref.id} is already active — no change"
            )
        self._quest_log_pause_resume(ref.id, verb="resumed", root_ids=resumed)
        roots_text = (
            ", ".join(handle_registry.format_handle("todo", i) for i in resumed)
            or "none"
        )
        return Response(
            body=(
                f"resumed {self._sense()} id={ref.id}: {len(resumed)} root(s) "
                f"resumed ({roots_text}); quest STATUS:active. logbook: see "
                "view='logbook'."
            )
        )

    # ── get: default single-ref + view='tree' rollup ────────────────

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        q: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        if (args or {}).get("class") is not None and view not in {
            "results",
            "frontier",
        }:
            raise BadInput(
                "quest class is supported on results and frontier",
                next="use view='results' with args={'class': 'trusted=yes'}",
            )
        if (r := self._route_find(id=id, view=view, q=q)) is not None:
            return r
        # `view='tree'` on a concrete id rolls up the servers + deed ledger +
        # health + gaps; `view='gaps'` is the focused exploration queue for one
        # quest. Path-views (id='/active', id='/gaps') and the base views
        # (links/log/raw) fall through to NumericRefHandler.get unchanged.
        concrete = id is not None and not (isinstance(id, str) and id.startswith("/"))
        if view == "tree" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_tree(ref))
        if view == "gaps" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_gaps_only(ref))
        if view == "synthesis" and concrete:
            from precis.quest.synthesis import render_synthesis

            return render_synthesis(
                self.store, self._resolve_live_ref(self._coerce_id(id))
            )
        if view == "dossier" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_dossier(ref))
        if view == "frontier" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return self._render_frontier(
                ref,
                trusted=_trusted_arg(args),
                sort=_sort_arg(args),
                args=args,
            )
        if view == "leaderboard" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return self._render_leaderboard(
                ref,
                trusted=_trusted_arg(args),
                sort=_sort_arg(args),
                args=args,
            )
        if view == "results" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return self._render_results(
                ref,
                budget=_budget_arg(args),
                fmt=_results_format_arg(args),
                trusted=_trusted_arg(args),
                sort=_sort_arg(args),
                args=args,
            )
        if view == "series" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_series(ref, budget=_budget_arg(args)))
        if view == "measures" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_measures(ref))
        if view == "logbook" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_logbook(ref, args))
        if view == "literature" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return self._render_literature(ref, args)
        if view == "pourbaix" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_pourbaix(ref))
        if view == "kinetics-summary":
            from precis.utils.pathway_kinetics_summary import kinetics_summary_response

            if not concrete:
                raise BadInput(
                    "quest kinetics-summary needs a concrete quest id",
                    next='get {"path": "quest/get", "id": "qu…", "view": "kinetics-summary"}',
                )
            ref = self._resolve_live_ref(self._coerce_id(id))
            return kinetics_summary_response(self.store, quest_id=ref.id, args=args)
        # gr489411: 'status' / 'rubric' are the two names callers reach
        # for when they want the lifecycle line / the measured axes
        # without the whole digest — serve them instead of erroring.
        if view == "status" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_status(ref))
        if view == "tick-dryrun" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_tick_dryrun(ref, args))
        if view == "meta" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_meta(ref))
        if view == "rubric" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_rubric(ref))
        if view == "served" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_served(ref, args))
        if view == "considerations" and concrete:
            # gr662069 (me626852): a quest is a consideration scope — the
            # lit-search's verdict ledger. The shared render shows
            # current verdicts, the reopen queue (stale + edge-lost) and
            # the paged judgment history — everything view='links'
            # cannot show.
            if isinstance(id, list):
                raise BadInput(
                    "view='considerations' requires one quest id",
                    next='get {"path": "quest/get", "id": "<N>", "view": "considerations"}',
                )
            from precis.handlers._memory_considerations import (
                render_considerations,
            )

            ref = self._resolve_live_ref(self._coerce_id(id))
            return render_considerations(
                self.store,
                ref,
                history_limit=_ledger_page_arg(args, "limit", 10, 1),
                history_offset=_ledger_page_arg(args, "offset", 0, 0),
            )
        if view == "replay" and concrete:
            ref = self._resolve_live_ref(self._coerce_id(id))
            return Response(body=self._render_replay(ref, args))
        # The eye ladder (fisheye-everywhere AC 2): `fisheye` / `fisheye+1hop` /
        # `fisheye+2hop`, any rung with a `+recall` suffix. One-hop shows the
        # quests it serves and the ones serving it under `Roadmap`, plus the
        # findings, papers and structures that serve it (`served-by`;
        # sub-quests first, then findings). Legacy `supports` rows from
        # findings still read `supported-by` under `Notes & links`.
        if concrete and is_eye_view(view):
            return self.eye(id=id, extent=view, q=q)
        # An unrecognised view on a concrete id would otherwise fall through to
        # NumericRefHandler.get, whose error lists only links/log/raw — hiding
        # the six quest views above. "deeds" is a shape a caller reaches for
        # (the skill prose is saturated with the word), so name it explicitly:
        # deeds are a filtered slice of view='log'. (Tooling-log audit:
        # recurring guess.)
        if concrete and view is not None and view not in _BASE_VIEWS:
            # gr613469: lead with the corrected call — the same get,
            # nearest valid view swapped in — ahead of the view prose.
            view_options = [*_QUEST_CONCRETE_VIEWS, *EYE_LADDER, *_BASE_VIEWS]
            near = nearest_option(view, view_options)
            corrected = (
                retry_call("get", kind="quest", id=id, view=near) if near else None
            )
            nexts = [corrected] if corrected else []
            nexts += [
                f"quest views: {', '.join(_QUEST_CONCRETE_VIEWS)} "
                "(quest-specific) · "
                "fisheye ladder (kwd, summary, verbatim, fisheye, "
                "fisheye+1hop, fisheye+2hop, optionally +recall) · "
                "links, log, raw (generic)",
                'no \'deeds\' view — default get {"path": "quest/get", "id": "<N>"} shows a '
                "digest with a logbook tail; view='logbook' is the full lab "
                "notebook; view='log' is the raw ref-events ledger",
            ]
            raise Unsupported(
                f"unknown view {view!r} for the quest kind",
                options=view_options,
                next=nexts,
            )
        return super().get(id=id, view=view, q=q, **_kw)

    def _loop_line(self) -> str:
        """``loop: lit|dark|off|unknown`` — the deployment switch of the
        autonomous tick loop (``quest_loop_reconcile``). Armed means switch
        lit and quest active, not that a loop job runs right now."""
        from precis.workers.service_config import dark_switch_states

        try:
            states = dark_switch_states(self.store)
        except Exception:
            log.debug("quest status: dark-switch read failed", exc_info=True)
            return "loop: unknown"
        for row in states:
            if row.get("service") == "quest_loop_reconcile":
                return f"loop: {row['state']}"
        return "loop: unknown"

    def _render_tick_dryrun(self, ref: Ref, args: dict[str, Any] | None) -> str:
        """``view='tick-dryrun'`` previews stored context without model
        calls or writes (gr681306). A roadmap body renders the chosen role,
        gap and role prompt via :func:`precis.quest.roadmap_tick.roadmap_tick`.
        Other bodies omit semantic skill injection, leave missing dossier
        and ledger state untouched, and parse legacy ledger text in memory.
        Candidate geometry hashes are computed in memory as needed.
        ``args={'budget': N}`` bounds the whole response at four UTF-8
        bytes per token, default
        :data:`_DEFAULT_VIEW_BUDGET`."""
        from precis._result_budget import _fit_head
        from precis.quest.body import resolved_quest_body
        from precis.quest.weave_tick import QUEST_BODY_ROADMAP

        banner = "dry run: no model called, nothing written"
        notice = '(preview truncated; increase "budget": "<N>")'
        # Even a banner-only preview must have room for the truncation notice.
        overhead = (
            len(banner) + len(notice) + 3
        )  # two newlines before the head, one after
        budget = _budget_arg(args, minimum=(overhead + 3) // 4)
        prompt_cap = budget * 4 - len(banner) - 2

        body = resolved_quest_body(self.store, ref.id)
        if body == QUEST_BODY_ROADMAP:
            from precis.quest.roadmap_tick import (
                render_role_report,
                roadmap_tick,
            )

            text = render_role_report(
                roadmap_tick(self.hub, None, ref.id, dry_run=True)
            )
        else:
            from precis.quest.tick import build_tick_prompt

            text = build_tick_prompt(self.store, ref, quest_body=body, dry_run=True)
        if len(text.encode("utf-8")) <= prompt_cap:
            return f"{banner}\n\n{text}"
        head, _ = _fit_head(text, budget * 4 - overhead)
        return f"{banner}\n\n{head}\n{notice}" if head else f"{banner}\n\n{notice}"

    def _render_status(self, ref: Ref) -> str:
        """``view='status'`` — the one-call orientation read (gr592666).

        The lifecycle line (STATUS, prio, horizon — the read agents reach
        for to check whether a quest is still striving, gr489411), the
        ``loop:`` line reporting the deployment switch for the autonomous
        tick loop (gr681306, with "quest is dormant: no loop is minted"
        when the quest is not active), plus the
        counts that used to need a frontier+gaps+results round-trip:
        candidate bands + fidelity tiers and the trusted-per-axis coverage
        the frontier header computes, the open exploration queue
        (``view='gaps'``), the last coordinator tick, and the operator
        holds in force (``fidelity_restale_cap=0`` is the master hold, with
        one exemption: mechanical reruns on the pinned engine;
        ``fidelity_promote_*=0`` holds one pass; ``compute_lane`` /
        ``lit_lane`` ``off``). Sized to ~1 kB — listings cap at
        ``_STATUS_*_CAP`` and point at the full views."""
        from precis.quest import frontier as frontier_mod
        from precis.quest import gaps as gapmod

        tags = self.store.tags_for(ref.id)
        status = _status_of(tags) or "active"
        # The reconciler mints loops only for an explicit STATUS:active tag
        # (allocator.active_quest_ids); an untagged quest is not armed.
        armed = _status_of(tags) == "active"
        meta = ref.meta or {}
        lines = [f"quest {ref.id}: striving {status}"]
        if ref.prio is not None:
            lines.append(f"priority: {prio_display(ref.prio)}")
        if meta.get("horizon"):
            lines.append(f"horizon: {meta['horizon']}")
        lines.append(self._loop_line())
        if not armed:
            lines.append("quest is dormant: no loop is minted")

        live = gapmod._live_servers(self.store, ref.id)
        m = gapmod.quest_momentum(self.store, ref.id, servers=live)
        momentum = (
            f"momentum: {m.label} · {m.recent_entries} recent log · "
            f"{m.recent_server_events} server event"
            f"{'' if m.recent_server_events == 1 else 's'}/"
            f"{gapmod.MOMENTUM_WINDOW_DAYS}d"
        )
        if m.open_todo_servers:
            momentum += (
                f" · {m.open_todo_servers} open todo"
                f"{'' if m.open_todo_servers == 1 else 's'}"
            )
        if m.blocked_todo_servers:
            momentum += f" · {m.blocked_todo_servers} blocked (child-failed)"
        lines.append(momentum)

        # An inquiry or roadmap body has no Pareto frontier at all (the
        # frontier view says so plainly) — say it in one line rather than
        # emitting empty bands.
        body = meta.get(_weave_tick.QUEST_BODY_META_KEY)
        if body in (_weave_tick.QUEST_BODY_INQUIRY, _weave_tick.QUEST_BODY_ROADMAP):
            lines.append(f"candidates: — ({body} body: no Pareto frontier)")
        else:
            fr = frontier_mod.quest_frontier(self.store, ref.id)
            lines.append(_objective_line(fr, meta))
            from precis.quest import protocol as protocol_mod

            lines += protocol_mod.protocol_lines(self.store, ref.id)
            if not (fr.frontier or fr.dominated or fr.provisional or fr.unevaluated):
                lines.append("candidates: none yet")
            else:
                bands = (
                    f"candidates: {len(fr.frontier)} frontier · "
                    f"{len(fr.dominated)} beaten · {len(fr.provisional)} "
                    f"provisional · {len(fr.unevaluated)} awaiting"
                )
                tiers: Counter[str] = Counter()
                for c in (*fr.frontier, *fr.dominated, *fr.unevaluated):
                    tiers[str(c.flags.get("tier") or "")] += 1
                for pc in fr.provisional:
                    tiers[str(pc.candidate.flags.get("tier") or "")] += 1
                tier_bits = [
                    f"{tier} {tiers[tier]}"
                    for tier in frontier_mod.TIER_GLYPH
                    if tiers.get(tier)
                ]
                if tiers.get(""):
                    tier_bits.append(f"unstamped {tiers['']}")
                if tier_bits:
                    bands += " — " + " · ".join(tier_bits)
                lines.append(bands)

                # Trusted-per-axis coverage — the counts the frontier
                # header computes (the hub's axis picker labels), but
                # trusted only: a provisional candidate's untrusted-value
                # backfill (``pc.untrusted_keys``) is noise, not coverage.
                # Declared objectives seed at 0 so an axis nothing has
                # measured yet still shows (the picker's "(0)"); a
                # truly-unevaluated candidate's measures count too —
                # ``unevaluated`` means missing a required *objective*
                # value, and every value on a plain Candidate's
                # ``measures`` is trusted by construction (untrusted
                # values never land there — they route to provisional
                # via flags).
                trusted: Counter[str] = Counter()
                for k, _sense in fr.objectives:
                    trusted.setdefault(k, 0)
                for c in (*fr.frontier, *fr.dominated, *fr.unevaluated):
                    for k in c.measures:
                        trusted[k] += 1
                for pc in fr.provisional:
                    for k in pc.measures:
                        if k not in pc.untrusted_keys:
                            trusted[k] += 1
                if trusted:
                    shown = trusted.most_common(_STATUS_AXIS_CAP)
                    bits = " · ".join(f"{k} {n}" for k, n in shown)
                    more_axes = len(trusted) - len(shown)
                    lines.append(
                        f"trusted: {bits}"
                        + (f" (+{more_axes} axes)" if more_axes else "")
                    )
                if fr.frontier:
                    head = fr.frontier[:_STATUS_FRONTIER_CAP]
                    lead = " · ".join(f"{c.handle} {c.name[:30]}" for c in head)
                    more_frontier = len(fr.frontier) - len(head)
                    lines.append(
                        f"frontier: {lead}"
                        + (f" +{more_frontier} more" if more_frontier else "")
                    )

        gap_list = gapmod.quest_gaps(self.store, ref.id, servers=live)
        if gap_list:
            lines.append(f"gaps ({len(gap_list)}):")
            for g in gap_list[:_STATUS_GAP_CAP]:
                where = f" [{g.handle}]" if g.handle else ""
                lines.append(f"  ▫ {g.kind}: {g.detail}{where}")
            if len(gap_list) > _STATUS_GAP_CAP:
                lines.append(
                    f"  (+{len(gap_list) - _STATUS_GAP_CAP} more — view='gaps')"
                )
        else:
            lines.append("gaps: none")

        # Last coordinator tick — the newest tick ACTIVITY on this quest's
        # quest_tick jobs, not a job's mint time: one coordinator job
        # executes many ticks over its life, each writing a ``job_event``
        # chunk (the same trail quest.status's tick-events read), so the
        # max chunk timestamp is the last real tick. A freshly re-minted
        # job still queued (never claimed → no chunks yet) contributes
        # nothing and can't mask the previous loop's activity.
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT MAX(c.created_at) FROM chunks c "
                "JOIN refs j ON j.ref_id = c.ref_id "
                "WHERE j.kind = 'job' AND j.retired_at IS NULL "
                "AND j.meta->>'job_type' = 'quest_tick' "
                "AND (j.meta #>> '{params,quest_id}')::bigint = %s "
                "AND c.chunk_kind = 'job_event'",
                (ref.id,),
            ).fetchone()
        last_tick = row[0] if row else None
        lines.append(
            "last tick: "
            + (
                _utc_aware(last_tick).strftime("%Y-%m-%d %H:%MZ")
                if last_tick is not None
                else "never"
            )
        )

        holds: list[str] = []

        def _fval(key: str) -> int | None:
            v = meta.get(key)
            if v is None:
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        cap = _fval("fidelity_restale_cap")
        if cap is not None and cap <= 0:
            holds.append(
                "fidelity_restale_cap=0 (every automatic pathway re-mint held, "
                "except mechanical reruns on the pinned engine under their "
                "retry cap and GPU-h budget)"
            )
        for key in ("fidelity_promote_neb", "fidelity_promote_verify"):
            v = _fval(key)
            if v is not None and v <= 0:
                holds.append(f"{key}=0 (promote pass off)")
        for lane in ("compute_lane", "lit_lane"):
            if str(meta.get(lane) or "") == "off":
                holds.append(f"{lane}=off")
        if holds:
            lines.append("holds: " + " · ".join(holds))
        return "\n".join(lines)

    def _render_meta(self, ref: Ref) -> str:
        """``view='meta'`` — the patchable meta keys
        (:data:`_META_ALLOWED_KEYS`) as compact JSON, one per line, each
        value clipped so the body stays well inside the 4 KB cap (gr537834)."""
        meta = ref.meta or {}
        lines = [f"# meta — quest {ref.id} (patchable keys)"]
        for key in sorted(_META_ALLOWED_KEYS):
            if key not in meta:
                continue
            val = json.dumps(meta[key], separators=(",", ":"), default=str)
            if len(val) > 300:
                val = val[:300] + f"... ({len(val)} chars)"
            lines.append(f"{key}: {val}")
        if len(lines) == 1:
            lines.append("(none set)")
        return "\n".join(lines)

    def _render_rubric(self, ref: Ref) -> str:
        """``view='rubric'`` — the rubric axes (``meta.rubric_objectives``)
        plus ``demand:``/``supply:`` lines, the same summary the fisheye
        gist composes via :func:`_rubric_summary` (gr489411)."""
        meta = ref.meta or {}
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        lines = [f"# rubric — quest {ref.id}: {head}"]
        rubric = _rubric_summary(meta)
        if rubric:
            lines += ["", *rubric]
        else:
            lines += [
                "",
                "(no rubric — set axes with "
                'create {"path": "quest/edit", "id": "<N>", "meta": {"rubric_objectives": []}}',
            ]
        return "\n".join(lines)

    def _render_served(self, ref: Ref, args: dict[str, Any] | None) -> str:
        """``view='served'`` — the served-by listing: every live ref with
        an inbound ``serves`` edge to this quest, one row each with a
        ``fulltext`` flag (a body chunk, ``ord >= 0`` — the read that
        used to need prod-psql, gr503059), plus a count line.
        ``args={'has_fulltext': True|False}`` filters the listing."""
        want_ft: bool | None = None
        if isinstance(args, dict) and "has_fulltext" in args:
            raw = args["has_fulltext"]
            if not isinstance(raw, bool):
                raise BadInput(
                    f"has_fulltext must be a boolean, got {raw!r}",
                    next='"has_fulltext": true keeps only refs with body chunks',
                )
            want_ft = raw
        links = self.store.links_for(ref.id, direction="in", relation="serves")
        servers = self.store.fetch_refs_by_ids({int(ln.src_ref_id) for ln in links})
        live = [s for s in servers.values() if s.retired_at is None]
        live.sort(key=lambda s: (s.kind, s.id))
        ft = self.store.chunks.ref_ids_with_chunks([s.id for s in live])
        shown = (
            [s for s in live if (s.id in ft) == want_ft]
            if want_ft is not None
            else live
        )
        n_ft = sum(1 for s in shown if s.id in ft)
        lines = [
            f"# served — quest {ref.id}: {len(shown)} serving "
            f"({n_ft} with fulltext" + (", filtered)" if want_ft is not None else ")")
        ]
        for s in shown[:_SERVED_ROW_CAP]:
            handle = handle_registry.try_format(s.kind, s.id) or f"{s.kind}:{s.id}"
            title = (s.title or "").splitlines()[0][:70] if s.title else ""
            flag = "yes" if s.id in ft else "no"
            lines.append(f"  {handle} {title}  fulltext={flag}")
        hidden = len(shown) - _SERVED_ROW_CAP
        if hidden > 0:
            lines.append(
                f"  … +{hidden} more — narrow with args={{'has_fulltext': true|false}}"
            )
        return "\n".join(lines)

    def _render_replay(self, ref: Ref, args: dict[str, Any] | None) -> str:
        """``view='replay'`` — the optimisation-benchmark read of the
        quest's measured history (gr608711): per-axis top-5% coverage +
        hit rate of the LLM proposer's picks vs a seeded random baseline,
        best-so-far/regret, duplicate rate, frontier coverage — the same
        report ``precis quest replay``/``scripts/quest-replay`` prints.
        ``args={'trials': N, 'seed': N, 'top_frac': F}`` tune the baseline
        (defaults 200 / 1 / 0.05). Read-only."""
        from precis.quest import replay as replay_mod

        trials, seed, top_frac = 200, 1, 0.05
        if isinstance(args, dict):
            for key, default in (("trials", 200), ("seed", 1)):
                if key in args:
                    raw = args[key]
                    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                        raise BadInput(
                            f"args['{key}'] must be a non-negative int, got {raw!r}",
                            next=f"{render_verb('get', 'quest', id=ref.id, view='replay', args={key: default})}",
                        )
                    if key == "trials":
                        trials = raw
                    else:
                        seed = raw
            if "top_frac" in args:
                raw = args["top_frac"]
                if (
                    isinstance(raw, bool)
                    or not isinstance(raw, (int, float))
                    or not 0 < float(raw) <= 1
                ):
                    raise BadInput(
                        f"args['top_frac'] must be a fraction in (0, 1], got {raw!r}",
                        next='"top_frac": 0.05 (the top 5%)',
                    )
                top_frac = float(raw)
        report = replay_mod.quest_replay(
            self.store, ref.id, top_frac=top_frac, trials=trials, seed=seed
        )
        if report is None:  # _resolve_live_ref already fetched it — defensive
            raise NotFound(
                f"quest {ref.id} not found",
                next='search {"t": "quest", "q": "..."} for the quest, then '
                'get {"path": "quest/get", "id": "<id>", "view": "replay"}',
            )
        return replay_mod.render_replay(report)

    def _render_measures(self, ref: Ref) -> str:
        """`view='measures'` — the quest's number table: the best live value of
        every measurand over everything serving it (``Store.best_measure``,
        ``serves`` at any depth), one line per ``(measurand, reference,
        normalization, currency, price_year, categorical-condition
        partition)`` group,
        in the measurand's display unit, with the
        run's conditions, current review state and the paper. Groups never mix:
        a per-area and a per-mass yield, RHE and SHE potentials, EUR and USD
        costs (unconverted currencies never rank against each other, gr510555
        S1), or FE toward NH3 and toward NO2, are separate lines."""
        from precis.handlers import _measure_render as render
        from precis.utils import handle_registry

        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        groups = self.store.best_measure(None, serving=ref.id)
        if not groups:
            return (
                f"# measures — quest {ref.id}: {head}\n\n"
                "no live measures from anything serving this quest yet "
                "(rows are left out when ambiguous, escalated, anchor-lost, "
                "distrusted, ML-predicted (origin=ml_prediction) or rejected "
                "by their newest current review; "
                'search {"t": "measure", "status": "all"} shows them)'
            )
        lines = [
            f"# measures — quest {ref.id}: {head}",
            f"{len(groups)} group(s): best live value per measurand, reference "
            "and normalization (never compared across groups)",
            "",
        ]
        money = self.store.money_tables()
        for g in groups:
            part = " · ".join(f"{k}={v}" for k, v in (g.get("by") or {}).items())
            label = (
                f"{g['measurand']}"
                + (f" vs {g['reference']}" if g["reference"] else "")
                + (f" [{g['normalization']}]" if g["normalization"] else "")
                + (
                    f" · {g['currency']}"
                    + (f"({g['price_year']})" if g.get("price_year") else "")
                    if g.get("currency")
                    else ""
                )
                + (f" · {part}" if part else "")
            )
            best = g["best"]
            if best is None:
                lines.append(
                    f"{label}: {g['n']} row(s), no best — set higher_is_better on "
                    "the measurand taxon (or rank with best_measure(sense=))"
                )
                continue
            lines.append(
                " | ".join(
                    [
                        f"{label}: {render.value_text(best, money=money)}",
                        render.subject_label(best),
                        render.conditions_text(best["conditions"], money=money),
                        str(best["tier"] or "tier unknown"),
                        render.paper_handle(best),
                        handle_registry.format_handle("measure", int(best["id"])),
                        f"{g['sense']} is better, n={g['n']}",
                        f"review={best['review_state']}",
                    ]
                )
            )
        return "\n".join(lines)

    def _render_frontier(
        self,
        ref: Ref,
        *,
        trusted: bool = False,
        sort: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """Page the Pareto bands or the trusted view's evidence ladder.

        The bands are rows for the table lens (gr592637): ``band`` is a
        column, so ``args={'where': {'band': 'pass'}}`` or a ``sort`` across
        bands works, the footer names the call that continues the page, and
        hidden rows keep their aggregates. When any frontier or dominated
        candidate carries a ``barrier_assurance`` flag (td700775), the
        frontier splits into two preserved headings — ``PASS-only Pareto
        set`` and ``PASS+WARN Pareto set`` — with each candidate in exactly
        one band, so totals never count a pass candidate twice.
        """
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        meta = ref.meta or {}
        body = meta.get(_weave_tick.QUEST_BODY_META_KEY)
        if body == _weave_tick.QUEST_BODY_INQUIRY:
            return Response(
                body=(
                    f"# frontier — quest {ref.id}: {head}\n\n"
                    "this is an inquiry — it reads, reasons, and synthesises; it "
                    "has no proposals and no Pareto frontier (see view='synthesis' "
                    "for its directions and served evidence)."
                )
            )
        # bootstrap-roadmap-quest AC7: the roadmap body has no frontier
        # either — its measured state is the capability ledger (a
        # per-axis demand-vs-supply table, not a Pareto set of candidate
        # materials). A literal equality per body, not a catch-all for
        # non-materials bodies: a future body must opt in here explicitly.
        if body == _weave_tick.QUEST_BODY_ROADMAP:
            return Response(
                body=(
                    f"# frontier — quest {ref.id}: {head}\n\n"
                    "this is a roadmap — it has no candidate materials and no "
                    "Pareto frontier; the body has no frontier at all. Its "
                    "measured state is the capability ledger (see view='tree' "
                    "for the table, or view='synthesis' for the graph's "
                    "directions and served evidence)."
                )
            )
        from precis.quest import frontier as frontier_mod
        from precis.quest import protocol as protocol_mod

        raw_fr = frontier_mod.quest_frontier(self.store, ref.id)
        axis = (args or {}).get("axis")
        if axis is not None:
            if not isinstance(axis, str) or not axis.strip():
                raise BadInput(
                    "frontier axis must be a non-empty measure name",
                    next='use "axis": "barrier"',
                )
            return _axis_handle_response(ref.id, raw_fr, axis, args or {})
        if (args or {}).get("class") is not None:
            raise BadInput(
                "frontier class requires an axis",
                next="use args={'axis': 'barrier', 'class': 'trusted'}",
            )
        sort_spec, lens_sort = _split_sort(raw_fr, sort)
        fr = _shape_fr(raw_fr, trusted=trusted, sort=sort_spec)
        lines = [
            f"# frontier — quest {ref.id}: {head}",
            _objective_line(raw_fr, meta),
            *protocol_mod.protocol_lines(self.store, ref.id),
        ]
        note = _view_args_line(trusted=trusted, sort=sort_spec)
        if note:
            lines.append(note)
        ladder = trusted and not fr.frontier and bool(raw_fr.provisional)
        provisional = {pc.candidate.ref_id: pc for pc in fr.provisional}
        blockers: dict[int, str] = {}
        if ladder:
            rungs = frontier_mod.evidence_ladder(raw_fr, top_n=len(raw_fr.provisional))
            provisional = {r.provisional.candidate.ref_id: r.provisional for r in rungs}
            blockers = {r.provisional.candidate.ref_id: r.blocker for r in rungs}
        # td700775's assurance bands as lens groups: the PASS-only set and
        # the PASS+WARN set keep both preserved headings, but each candidate
        # lands in exactly one group — pass candidates are NOT repeated in
        # the frontier group — so the lens total and the hidden-row
        # aggregates never count a candidate twice (review td700771).
        if any(c.flags.get("barrier_assurance") for c in (*fr.frontier, *fr.dominated)):
            pass_ids = {c.ref_id for c in fr.pass_frontier}
            dominated_band = [c for c in fr.dominated if c.ref_id not in pass_ids]
            band_groups: list[tuple[str, list[Any], str]] = [
                ("pass", list(fr.pass_frontier), "PASS-only Pareto set"),
                (
                    "frontier",
                    [c for c in fr.frontier if c.ref_id not in pass_ids],
                    "PASS+WARN Pareto set",
                ),
            ]
        else:
            dominated_band = list(fr.dominated)
            band_groups = [
                ("frontier", list(fr.frontier), "Pareto frontier — current best")
            ]
        groups = [
            *band_groups,
            ("dominated", dominated_band, "dominated — explored + beaten"),
            (
                "provisional",
                [pc.candidate for pc in provisional.values()],
                "evidence ladder — provisional candidates, closest to trusted"
                if ladder
                else "provisional (measured, unconfirmed)",
            ),
            ("awaiting", fr.unevaluated, "awaiting a sim"),
        ]
        headings = {band: f"── {label} ({len(cs)}) ──" for band, cs, label in groups}
        if not fr.frontier and not ladder and not (args or {}).get("columns"):
            lines.append(headings["frontier"])
            if raw_fr.frontier:
                lines.append(
                    f"  ({len(raw_fr.frontier)} frontier candidate(s) "
                    'failed the trusted filter — drop "trusted": true)'
                )
            elif raw_fr.provisional or raw_fr.dominated or raw_fr.unevaluated:
                lines.extend(_frontier_empty_lines(raw_fr))
            else:
                lines.append("no candidate structures serve this quest yet.")
        rows: list[dict[str, Any]] = []
        keys = {key for key, _ in raw_fr.objectives}
        # Reserved row columns; a measure key with one of these names is
        # shadowed (e.g. a measure named `engine` never reaches the row).
        row_columns = ["band", "handle", "name", "trusted", "blocker", "engine"]
        for band, candidates, _ in groups:
            for c in candidates:
                pc = provisional.get(c.ref_id)
                measures = pc.measures if pc else c.measures
                keys.update(measures)
                verdict = frontier_mod.candidate_trusted(c)
                rows.append(
                    {
                        **measures,
                        "band": band,
                        "handle": c.handle,
                        "name": c.name,
                        "trusted": {True: "yes", False: "no", None: "?"}[verdict],
                        "blocker": blockers.get(c.ref_id)
                        or ("; ".join(pc.reasons) if pc else ""),
                        "engine": c.flags.get("barrier_engine"),
                        "_ref_id": c.ref_id,
                        "_untrusted": sorted(pc.untrusted_keys) if pc else [],
                        "_assurance": frontier_mod.assurance_note(c),
                        "_marker": " ★ provisional-frontier"
                        if pc and pc.on_frontier
                        else "",
                    }
                )
        measure_columns = sorted(keys.difference(row_columns))
        columns = [*row_columns, *measure_columns]
        lens_args = _lens_args(args, lens_sort)
        spec = parse_lens_args(
            lens_args,
            columns=columns,
            default_limit=_LADDER_PAGE if ladder else DEFAULT_LIMIT,
        )
        graduated = {
            c.ref_id
            for c in (*fr.frontier, *fr.dominated)
            if any(
                str(tag) == "needs-experiment" for tag in self.store.tags_for(c.ref_id)
            )
        }

        def render(page: list[dict[str, Any]], cols: list[str]) -> str:
            out: list[str] = []
            last = None
            for row in page:
                band = row["band"]
                if band != last:
                    out.append(headings[band])
                    last = band
                if spec.columns is not None:
                    out.append(
                        "  "
                        + " ".join(
                            f"{col}={row.get(col) if row.get(col) is not None else '—'}"
                            + (" ⚠untrusted" if col in row["_untrusted"] else "")
                            for col in cols
                        )
                    )
                    continue
                values = " ".join(
                    f"{key}={row[key]:g}"
                    + (" ⚠untrusted" if key in row["_untrusted"] else "")
                    for key in measure_columns
                    if key in row
                )
                line = f"  {row['handle']} {row['name']}"
                if band != "awaiting":
                    line += f" — {values or '(no measures)'}"
                if row["engine"] is not None:
                    line += f" · engine={row['engine']}"
                elif "barrier" in row:
                    line += " · engine=—"
                line += row["_marker"]
                if band in {"pass", "frontier", "dominated"}:
                    if row["_ref_id"] in graduated:
                        line += " ★ needs-experiment"
                    if row["_assurance"]:
                        line += f" — {row['_assurance']}"
                if row["blocker"]:
                    line += (
                        f" — clear: {row['blocker']}"
                        if ladder
                        else f" [{row['blocker']}]"
                    )
                out.append(line)
            return "\n".join(out)

        return lens_response(
            rows,
            spec,
            columns=columns,
            render=render,
            header="\n".join(lines) + "\n\n",
            call=_lens_call(
                ref.id, "frontier", trusted=trusted, sort=sort if sort_spec else None
            ),
            row_unit="candidates",
        )

    def _render_leaderboard(
        self,
        ref: Ref,
        *,
        trusted: bool = False,
        sort: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """`view='leaderboard'` — the by-total design leaderboard as a TOON table.

        One row per candidate design (identity · objective vector · Pareto band ·
        graduation flag), sorted best-first per band — by the primary
        objective, or by ``args={'sort': '<measure>'}`` on its declared
        sense (gr592277). ``args={'trusted': true}`` is the
        ``where={'trusted': 'yes'}`` alias routed through the table lens
        (gr592637): the rows stay unfiltered, so the footer keeps the
        unfiltered total and the excluded rows' ``trusted`` histogram. This
        is the LLM-legible counterpart of ``view='frontier'`` (which is the
        banded human summary); both render the same
        :func:`quest_frontier`, so there is no second ranking to drift.
        """
        from precis.format import render_agent_table
        from precis.quest import frontier as frontier_mod

        raw_fr = frontier_mod.quest_frontier(self.store, ref.id)
        sort_spec, lens_sort = _split_sort(raw_fr, sort)
        had_candidates = bool(
            raw_fr.frontier
            or raw_fr.dominated
            or raw_fr.provisional
            or raw_fr.unevaluated
        )
        # The lens expresses args={'trusted': true} as where={'trusted':
        # 'yes'} (same rows) — the rows are NOT pre-filtered, so a trusted
        # page keeps the unfiltered total and the excluded rows' aggregates
        # in its footer (gr592637 review).
        fr = _shape_fr(raw_fr, trusted=False, sort=None)
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        obj_line = _objective_line(raw_fr, ref.meta or {})
        graduated = {
            c.ref_id
            for c in (*fr.frontier, *fr.dominated, *fr.unevaluated)
            if any(str(t) == "needs-experiment" for t in self.store.tags_for(c.ref_id))
        }
        rows, schema = frontier_mod.leaderboard(fr, graduated=graduated, sort=sort_spec)
        from precis.quest import protocol as protocol_mod

        protocol = protocol_mod.protocol_lines(self.store, ref.id)
        # A TOON cell has no title-attribute equivalent for the glyph's own
        # word, so the legend is printed once here rather than repeated
        # per row.
        tier_legend = " · ".join(
            f"{glyph} {tier}" for tier, glyph in frontier_mod.TIER_GLYPH.items()
        )
        proto_block = "\n".join(protocol) + "\n" if protocol else ""
        note = _view_args_line(trusted=trusted, sort=sort_spec)
        filter_block = note + "\n" if note else ""
        spec = parse_lens_args(
            _lens_args(args, lens_sort),
            columns=schema,
            where_alias={"trusted": "yes"} if trusted else None,
        )

        def render(page: list[dict[str, Any]], cols: list[str]) -> str:
            if page:
                return render_agent_table(
                    [
                        {c: frontier_mod.leaderboard_display(r, c) for c in cols}
                        for r in page
                    ],
                    schema=cols,
                )
            if not rows:
                return "no candidate structures serve this quest yet."
            if spec.where == {"trusted": "yes"}:
                return "no candidates pass the trusted filter."
            return "no rows match."

        empty_note = ""
        if not had_candidates:
            empty_note = "no candidate structures serve this quest yet.\n"
        return lens_response(
            rows,
            spec,
            columns=schema,
            render=render,
            call=_lens_call(
                ref.id, "leaderboard", trusted=False, sort=sort if sort_spec else None
            ),
            row_unit="designs",
            header=(
                f"# leaderboard — quest {ref.id}: {head}\n{obj_line}\n"
                f"{proto_block}tier: {tier_legend}\n{filter_block}{empty_note}\n"
            ),
        )

    def _render_results(
        self,
        ref: Ref,
        *,
        budget: int = _DEFAULT_VIEW_BUDGET,
        fmt: str = "toon",
        trusted: bool = False,
        sort: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> Response:
        """`view='results'` — the lineage-ordered results table
        (:mod:`precis.quest.results_table`): one row per candidate across
        every Pareto band, dopant/site/co-adsorbate + trust/blocker columns.
        Renders a TOON table (LLM-legible, same ``toon.dump`` helper
        :func:`_render_leaderboard` uses); ``args={'format': 'text'}``
        swaps it for the fixed-width text table the tick prompt itself
        embeds — "what would the tick see right now". The text copy is
        opt-in since gr592661: printing both doubled the payload inside
        the 24 kB response cap, starving the rows.

        ``args={'trusted': true}`` keeps only rows whose ``trusted``
        column reads ``yes`` — an affirmative trust verdict with no
        unconfirmed flags (:func:`precis.quest.frontier.candidate_trusted`)
        — and ``args={'sort': '<measure>'}`` orders the rows best-first by
        any carried measure on its declared objective sense, unmeasured
        last (gr592277). The ``assurance`` column carries the
        barrier-assurance verdict (``PASS``/``WARN``/``FAIL``, ``-`` when
        unstamped) as its own filterable column, so the trusted filter
        and the trust column stay the same tri-state.

        The TOON table is a table lens (:mod:`precis.format.table_lens`,
        gr592637): ``args={'where': {col: value|[set]|{'min','max'}},
        'sort': '-col', 'columns': [...], 'limit': N, 'cursor': token}``;
        the footer carries the matched/total counts, aggregates of the
        rows left out and the literal next call, so every row stays
        reachable. ``trusted: true`` is shorthand for
        ``where={'trusted': 'yes'}``. The ``format='text'`` copy keeps the
        tick's token ``budget`` (default 2500; ``args={'budget': N}``),
        dropping rows from the lineage tail but never the newest ten
        (gr345353)."""
        from precis.format import render_agent_table
        from precis.quest import frontier as frontier_mod
        from precis.quest.results_table import (
            RESULTS_TRUST_NOTE,
            build_results_rows,
            display_cell,
            fit_rows_to_budget,
            render_results_table,
            results_columns,
        )

        fr = frontier_mod.quest_frontier(self.store, ref.id)
        sort_spec, lens_sort = _split_sort(fr, sort)
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        rows = build_results_rows(self.store, ref.id, fr=fr, sort=sort_spec)
        # The declared objectives (energy by default) extend the fixed base
        # columns — a completed relax result must be visible here, not only
        # in the logbook (gr567692). An environment-space quest also keeps
        # its run-point objective columns (the fallback rows rank on them)
        # and gains env_limiting/env_footing while any row carries the env
        # stamps.
        schema = list(
            results_columns(
                fr.objectives,
                run_point_objectives=fr.run_point_objectives,
                env=any(
                    r.get("env_footing") not in (None, "", "-")
                    or r.get("env_limiting") not in (None, "", "-")
                    for r in rows
                ),
            )
        )
        args_note = _view_args_line(trusted=trusted and fmt == "text", sort=sort_spec)
        args_block = args_note + "\n" if args_note else ""
        spec = parse_lens_args(
            _lens_args(args, lens_sort),
            columns=schema,
            where_alias=_results_where_alias(args, trusted=trusted),
        )
        if fmt != "text":

            def render(page: list[dict[str, Any]], cols: list[str]) -> str:
                if page:
                    # Format at render time: the rows carry stored numbers
                    # for the lens to filter/sort/aggregate (gr592637 review).
                    return render_agent_table(
                        [{c: display_cell(r, c) for c in cols} for r in page],
                        schema=cols,
                    )
                if spec.where == {"trusted": "yes"}:
                    return "no candidates pass the trusted filter."
                return (
                    "no rows match."
                    if rows
                    else "no candidate structures serve this quest yet."
                )

            return lens_response(
                rows,
                spec,
                columns=schema,
                render=render,
                call=_lens_call(
                    ref.id, "results", trusted=False, sort=sort if sort_spec else None
                ),
                header=(
                    f"# results — quest {ref.id}: {head}\n{args_block}"
                    + (
                        "filter: trusted only\n"
                        if spec.where.get("trusted") == "yes"
                        else ""
                    )
                    + f"{RESULTS_TRUST_NOTE}\n\n"
                ),
                row_unit="candidates",
            )
        if not rows:
            return Response(
                body=f"# results — quest {ref.id}: {head}\n\n"
                "no candidate structures serve this quest yet."
            )
        rows = [row for row in rows if _matches(row, spec.where)]
        if not rows:
            message = (
                "no candidates pass the trusted filter."
                if spec.where == {"trusted": "yes"}
                else "no rows match."
            )
            return Response(body=f"# results — quest {ref.id}: {head}\n\n{message}")
        # The text copy is measured against the plain fixed-width table —
        # ``fit_rows_to_budget``'s default render — not
        # ``render_results_table`` itself, which trims internally and would
        # hide drops from ``omitted``.
        kept, omitted = fit_rows_to_budget(rows, token_budget=budget, columns=schema)
        note = (
            f"\n(+{omitted} of {len(rows)} rows omitted for the {budget}-token "
            'budget — "budget": "<N>" widens it)'
            if omitted
            else ""
        )
        return Response(
            body=(
                f"# results — quest {ref.id}: {head}\n{args_block}\n"
                "## text table (as embedded in the tick prompt)\n"
                f"{RESULTS_TRUST_NOTE}\n"
                f"{render_results_table(kept, token_budget=budget, columns=schema)}"
                f"{note}"
            )
        )

    def _render_series(self, ref: Ref, *, budget: int = _DEFAULT_VIEW_BUDGET) -> str:
        """`view='series'` — the *controlled* comparisons among the
        candidates (:func:`precis.quest.results_table.build_series`): each
        block holds candidates that share a base and differ along exactly one
        parameter axis (dopant / n_dopant / site / co-adsorbate coverage), so
        the measure difference down a block is attributable to that axis.

        Nothing enumerates a grid — the agent owns which series to run
        (me692126 decision 4); this
        only names the series the data already contains, and says so plainly
        when there are none. Budgeted like ``view='results'``."""
        from precis.quest import frontier as frontier_mod
        from precis.quest.results_table import (
            build_results_rows,
            build_series,
            render_series,
        )

        fr = frontier_mod.quest_frontier(self.store, ref.id)
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        rows = build_results_rows(self.store, ref.id, fr=fr)
        if not rows:
            return (
                f"# series — quest {ref.id}: {head}\n\n"
                "no candidate structures serve this quest yet."
            )
        series = build_series(rows)
        body = render_series(series, token_budget=budget)
        return (
            f"# series — quest {ref.id}: {head}\n"
            f"({len(series)} controlled series over {len(rows)} candidates; "
            "a level's measures are comparable only where trusted=yes)\n\n"
            f"{body}"
        )

    def _render_dossier(self, ref: Ref) -> str:
        """Render the quest's deprecated pinned synthesis draft."""
        from precis.quest import dossier as dossier_mod

        did, _handle, text = dossier_mod.read_dossier(self.store, ref.id)
        head = ref.title.splitlines()[0] if ref.title else f"quest {ref.id}"
        if did is None:
            return (
                f"# dossier — quest {ref.id}: {head}\n\n"
                "(no dossier yet — a quest tick creates + fills it)"
            )
        dh = handle_registry.try_format("draft", did) or f"draft:{did}"
        return f"# dossier {dh} — quest {ref.id}: {head}\n\n{text}"

    # ── rendering ────────────────────────────────────────────────────

    def _log_entries(self, ref_id: int) -> list[ChunkRow]:
        """The logbook chunks (quest_log) in append order."""
        return [
            b
            for b in self.store.chunks.list_chunks_for_ref(ref_id)
            if b.chunk_kind == _LOG_KIND
        ]

    @staticmethod
    def _tote(entries: list[ChunkRow]) -> float:
        """Lifetime spend sunk into the quest — the sum of entry costs."""
        return sum(float((b.meta or {}).get("cost", 0) or 0) for b in entries)

    def _render_header(
        self, ref: Ref, tags: list[Tag], entries: list[ChunkRow]
    ) -> list[str]:
        """Header/meta/statement + logbook counts line — shared by the default
        digest (tail) and ``view='logbook'`` (full), so the two can't drift.
        """
        status = _status_of(tags) or "active"
        meta = ref.meta or {}
        lines = [f"# quest {ref.id}: {ref.title.splitlines()[0]}"]
        lines.append(f"striving: {status}")
        if ref.prio is not None:
            # The canonical striving weight (prio 1=hottest…10; slice 2's
            # reweighting flows this down the serves DAG). Set via PRIO: tag.
            lines.append(f"priority: {prio_display(ref.prio)}")
        if meta.get("horizon"):
            lines.append(f"horizon: {meta['horizon']}")
        if tags:
            lines.append("tags: " + " ".join(str(t) for t in tags))
        if "environment_space" in meta:
            lines.append("environment_space: " + json.dumps(meta["environment_space"]))
        # Full statement (title may carry criteria on later lines).
        rest = ref.title.split("\n", 1)
        if len(rest) > 1 and rest[1].strip():
            lines += ["", rest[1].rstrip()]
        if entries:
            deeds = sum(
                1 for b in entries if (b.meta or {}).get("entry_type") == "milestone"
            )
            tote = self._tote(entries)
            head = f"## logbook — {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}, {deeds} deed{'s' if deeds != 1 else ''}"
            if tote:
                head += f", tote {tote:g}"
            lines += ["", head]
        return lines

    @staticmethod
    def _render_log_entries(entries: list[ChunkRow]) -> list[str]:
        """Render a slice of logbook entries in the standard entry format
        (entry_type · timestamp · by · cost, then text) — used both by the
        default digest's tail and ``view='logbook'``'s full listing.
        """
        lines: list[str] = []
        for b in entries:
            bmeta = b.meta or {}
            etype = bmeta.get("entry_type", "note")
            by = bmeta.get("by", "?")
            # Full timestamp (date + UTC time to the minute, `Z` naming the
            # zone) — the logbook is the quest's append-only lab notebook,
            # so entries want a real clock, not just a date, to read as a
            # chronological record.
            stamp = (
                _utc_aware(b.created_at).strftime("%Y-%m-%d %H:%MZ")
                if b.created_at
                else "?"
            )
            cost = bmeta.get("cost")
            cost_s = f" cost={cost:g}" if cost else ""
            lines.append(f"\n### {etype} · {stamp} · {by}{cost_s}")
            lines.append(b.text)
        return lines

    def _render_one(self, ref: Ref, tags: list[Tag]) -> str:
        entries = self._log_entries(ref.id)
        lines = self._render_header(ref, tags, entries)
        if entries:
            tail = entries[-_TAIL_SIZE:]
            lines += self._render_log_entries(tail)
            remaining = len(entries) - len(tail)
            if remaining > 0:
                lines.append(
                    f"\n… {remaining} more entries — view='logbook' for the "
                    "complete lab notebook."
                )
        return "\n".join(lines)

    def _render_logbook(self, ref: Ref, args: dict[str, Any] | None) -> str:
        """`view='logbook'` — the append-only lab notebook, paged
        newest-first (gr537834).

        ``args={'since': …, 'until': …, 'limit': N}`` bounds the window:
        the time bounds take an ISO timestamp or a compact ``'7d'``-style
        duration (``until`` exclusive, matching the search contract);
        ``limit`` sizes the page (default :data:`_LOGBOOK_PAGE`). When the
        window holds older entries than the page shows, the trailer's
        ``next:`` names the call that shows them — the same view with
        ``until`` pinned at the page's oldest shown entry.

        ``args={'q': '…'}`` (gr592279) swaps the newest-first page for the
        entries *matching* a query — the same ranked retrieval
        ``search(kind='quest', scope='qu<N>', q='…')`` runs, windowed the
        same way and rendered with each entry's ``ql<cid>`` handle.

        ``args={'signal': '…'}`` (gr592952) keeps only entries whose meta
        carries that ``signal`` value — e.g. ``'lit-search'`` windows the
        lit-search lines out of a crowded notebook. It composes with
        ``since``/``until``/``limit`` and the same paging.
        """
        args = args if isinstance(args, dict) else {}
        q_raw = args.get("q")
        q_text = str(q_raw).strip() if q_raw is not None else ""
        if q_raw is not None and not q_text:
            raise BadInput(
                "args={'q': …} on view='logbook' is empty",
                next="args={'q': 'words to find'} — or drop it for the paged listing",
            )
        signal_raw = args.get("signal")
        signal = str(signal_raw).strip() if signal_raw is not None else ""
        if signal_raw is not None and not signal:
            raise BadInput(
                '"signal": "<signal>" on view=\'logbook\' is empty',
                next='"signal": "lit-search" — or drop it for all entries',
            )
        now = datetime.now(UTC)
        since_dt = _logbook_bound(args.get("since"), "since", now=now)
        until_dt = _logbook_bound(args.get("until"), "until", now=now)
        limit = _logbook_limit(args.get("limit"))
        tags = self.store.tags_for(ref.id)
        entries = self._log_entries(ref.id)

        def _in_window(b: ChunkRow) -> bool:
            if b.created_at is None:
                # no clock to bound against — only the unbounded read sees it
                return since_dt is None and until_dt is None
            ts = _utc_aware(b.created_at)
            return (since_dt is None or ts >= since_dt) and (
                until_dt is None or ts < until_dt
            )

        window = [b for b in entries if _in_window(b)]
        if signal:
            window = [b for b in window if (b.meta or {}).get("signal") == signal]
        lines = self._render_header(ref, tags, entries)
        spec: list[str] = []
        if since_dt is not None:
            spec.append(f"since {_iso_z(since_dt)}")
        if until_dt is not None:
            spec.append(f"until {_iso_z(until_dt)}")
        if signal:
            spec.append(f"signal {signal}")
        spec.append(f"limit {limit}")
        if q_text:
            in_window = {b.id for b in window}
            # Fetch the whole ranked pool, not just ``limit`` — out-of-window
            # matches would otherwise crowd the window's own hits out of it.
            matched = [
                b
                for b, _s in self._logbook_hits(
                    ref.id, q_text, limit=max(len(entries), 1)
                )
                if b.id in in_window
            ]
            shown = matched[:limit]
            lead = f"{len(shown)} of {len(matched)} entries match"
            if len(matched) < len(window):
                lead += f" ({len(window)} in window)"
            lines.append(f"\nwindow: {lead} · {' · '.join(spec)}")
            for b in shown:
                lines.append(f"\n{self._logbook_entry_head(b)}")
                lines.append(b.text)
            if len(matched) > len(shown):
                lines.append(
                    f"\n… {len(matched) - len(shown)} more matching "
                    'entries — raise "limit": "<N>"'
                )
            return "\n".join(lines)
        shown = window[-limit:]
        lead = (
            f"newest {len(shown)} of {len(window)} entries"
            if len(shown) < len(window)
            else f"all {len(window)} entries"
        )
        lines.append(f"\nwindow: {lead} · {' · '.join(spec)}")
        lines += self._render_log_entries(shown)
        if len(shown) < len(window) and shown[0].created_at is not None:
            older = len(window) - len(shown)
            call_args: dict[str, Any] = {}
            if since_dt is not None:
                # Echo the resolved instant, not the caller's relative
                # form — a '7d' re-anchors on every call and the page
                # would drift under the reader.
                call_args["since"] = _iso_z(since_dt)
            call_args["until"] = _iso_z(_utc_aware(shown[0].created_at))
            if signal:
                call_args["signal"] = signal
            if "limit" in args:
                call_args["limit"] = limit
            lines.append(
                f"\nnext: {render_verb('get', 'quest', id=ref.id, view='logbook', args=call_args)}"
                f" — {older} older entr{'y' if older == 1 else 'ies'}"
            )
        return "\n".join(lines)

    def _render_pourbaix(self, ref: Ref) -> str:
        """`view='pourbaix'` — the resting-state surface-Pourbaix validity
        map per candidate structure (surface-Pourbaix slice 2,
        :mod:`precis.quest.pourbaix_map`): the stored ``surface_coverage_scan``
        sweeps folded into validity regions + two-band boundaries, bulk
        verdict as a labelled uncertain overlay. Candidates without scans
        are listed as "no anchors"."""
        from precis.quest import pourbaix_map

        return pourbaix_map.render_quest_maps(
            ref, pourbaix_map.quest_maps(self.store, ref)
        )

    def _render_literature(self, ref: Ref, args: dict[str, Any] | None) -> Response:
        """`view='literature'` — what arrived in this quest's service inside
        a window (gr592952): the inbound ``serves`` links whose
        ``links.created_at`` falls in ``[since, until)`` (``until``
        exclusive), newest first — the weekly "what literature arrived"
        read that ``view='links'`` (no ages) and the logbook (no per-ref
        door) couldn't answer.

        ``args={'since': …, 'until': …}`` take an ISO timestamp or a
        compact ``'7d'`` duration (either bound optional); ``args={'kinds':
        'paper'|'finding'}`` narrows the serving ref's kind — absent, the
        view defaults to both literature kinds (a structure or concept in
        the quest's service is not a literature arrival, so the default
        never means every serves-source kind). Each row shows the handle,
        kind, title (60 chars), ``linked_at`` (UTC), the ref's own
        ``created_at`` and ``found_by`` — the lit-search query that
        surfaced it: the edge's ``meta.found_by`` when present (edges
        linked since gr592952), else the newest ``signal: lit-search``
        logbook line naming the ref's handle, else ``-``. The summary line
        counts how many of the linked refs were *newly acquired* in the
        window (ref ``created_at`` inside it).

        Paged :data:`_LITERATURE_PAGE` rows; when the window holds more,
        the trailer's ``next:`` repeats the resolved bounds (never the
        caller's relative spelling, which would re-anchor) plus the offset.
        A page that outgrows the result budget (multibyte titles/queries,
        or the context cap) is row-fitted: it cuts at a whole-row boundary
        and the trailer's offset resumes at the first omitted row, so the
        rest of the window stays reachable (review td702287).
        """
        args = args if isinstance(args, dict) else {}
        now = datetime.now(UTC)
        since_dt = _logbook_bound(args.get("since"), "since", now=now)
        until_dt = _logbook_bound(args.get("until"), "until", now=now) or now
        kind_raw = args.get("kinds")
        kinds = _LITERATURE_KINDS
        if kind_raw is not None:
            kind = str(kind_raw).strip().lower()
            if kind not in _LITERATURE_KINDS:
                raise BadInput(
                    f"\"kinds\": {json.dumps(kind_raw, ensure_ascii=False, default=str)}: view='literature' "
                    f"accepts {sorted(_LITERATURE_KINDS)}",
                    next='get {"path": "quest/get", "id": "<N>", "view": "literature"} '
                    "— or drop kinds for papers and findings",
                )
            kinds = (kind,)
        offset = _literature_offset(args.get("offset"))

        rows = self.store.serves_links_in_window(
            ref.id, since_dt, until_dt, kinds=kinds
        )
        # Read only the successful handles, ahead of any rejection or
        # source-count clauses. Later entries supersede earlier provenance.
        legacy_queries: dict[str, str] = {}
        for entry in self._log_entries(ref.id):
            if (entry.meta or {}).get("signal") != "lit-search":
                continue
            match = _LIT_SEARCH_LINKED_RE.match(entry.text.strip())
            if match is not None:
                query, linked = match.groups()
                for item in linked.split(","):
                    # ``[pa1]`` since gr690465, bare ``pa1`` before — the
                    # lookup key is the un-bracketed handle.
                    handle = item.strip().split(" ", 1)[0].strip("[]")
                    if handle:
                        legacy_queries[handle] = query

        def _found_by(link: Any, handle: str) -> str:
            found = (link.meta or {}).get("found_by")
            if isinstance(found, str) and found.strip():
                return found.strip()
            return legacy_queries.get(handle, "-")

        def _in_acquired_window(served: Ref) -> bool:
            ts = _utc_aware(served.created_at)
            return (since_dt is None or ts >= since_dt) and ts < until_dt

        acquired = sum(1 for _ln, served in rows if _in_acquired_window(served))
        spec: list[str] = []
        if since_dt is not None:
            spec.append(f"since {_iso_z(since_dt)}")
        spec.append(f"until {_iso_z(until_dt)}")
        if kind_raw is not None:
            spec.append(f"kind {kinds[0]}")
        spec.append("newest first")

        def page_body(shown: int) -> str:
            """The page body carrying exactly ``shown`` arrival rows (``1``
            to the page size) — the indivisible unit ``budget_fit`` cuts
            on. The summary counts the whole window; the ``next:`` offset
            recomputes to ``offset + shown`` so a byte-fitted page resumes
            exactly at the first row the cut omitted."""
            lines = [f"# quest {ref.id}: {ref.title.splitlines()[0]}"]
            lines.append(
                f"\nliterature: {len(rows)} linked, {acquired} of them "
                f"newly acquired in the window · {' · '.join(spec)}"
            )
            for link, served in rows[offset : offset + shown]:
                handle = (
                    handle_registry.try_format(served.kind, served.id)
                    or f"{served.kind}:{served.id}"
                )
                title = served.title[:60].split("\n", 1)[0]
                lines.append(
                    f"- {handle} · {served.kind} · {title} · "
                    f"linked {_iso_z(link.created_at)} · "
                    f"created {_utc_aware(served.created_at).date().isoformat()} · "
                    f'found by "{_found_by(link, handle)}"'
                )
            remaining = len(rows) - offset - shown
            if remaining > 0:
                call_args: dict[str, Any] = {}
                if since_dt is not None:
                    call_args["since"] = _iso_z(since_dt)
                call_args["until"] = _iso_z(until_dt)
                if kind_raw is not None:
                    call_args["kinds"] = kinds[0]
                call_args["offset"] = offset + shown
                lines.append(
                    f"\nnext: {render_verb('get', 'quest', id=ref.id, view='literature', args=call_args)}"
                    f" — {remaining} more linked ref{'s' if remaining != 1 else ''} "
                    "in the window"
                )
            return "\n".join(lines)

        page = rows[offset : offset + _LITERATURE_PAGE]
        body = page_body(len(page))
        return Response(
            body=body,
            result_count=len(page),
            budget_fit=_literature_view_fit(
                page_body, full_body=body, page_rows=len(page), ref=ref
            ),
        )

    def _render_tree(
        self, ref: Ref, *, depth: int = 0, visited: set[int] | None = None
    ) -> str:
        """Roll up the quest: servers grouped by kind + deed ledger + tote.

        Walks the inbound ``serves`` edges (who is in this quest's service),
        groups servers by kind, and recurses one level into sub-quests so a
        striving DAG renders as a tree. ``visited`` kills cycles; ``depth``
        caps sub-quest expansion.
        """
        visited = visited if visited is not None else set()
        visited.add(ref.id)
        indent = "  " * depth
        tags = self.store.tags_for(ref.id)
        status = _status_of(tags) or "active"
        prio = f" prio={prio_display(ref.prio)}" if ref.prio is not None else ""
        handle = handle_registry.try_format(self.kind, ref.id) or f"quest:{ref.id}"
        lines = [f"{indent}◆ {handle} [{status}]{prio} {ref.title.splitlines()[0]}"]

        # Servers, grouped by kind. Inbound `serves` = nodes in this quest's
        # service (one row per edge; not stored mirrored — links_for's inverse
        # rewrite surfaces it from this end).
        server_links = self.store.links_for(ref.id, direction="in", relation="serves")
        server_ids = [ln.src_ref_id for ln in server_links]
        servers = self.store.fetch_refs_by_ids(set(server_ids))
        by_kind: dict[str, list[Ref]] = {}
        sub_quests: list[Ref] = []
        live_servers: list[Ref] = []
        _seen: set[int] = set()
        for sid in server_ids:
            s = servers.get(sid)
            if s is None or s.retired_at is not None or sid in _seen:
                continue
            _seen.add(sid)
            live_servers.append(s)
            if s.kind == "quest":
                sub_quests.append(s)
            else:
                by_kind.setdefault(s.kind, []).append(s)

        # Sub-quests recurse (the striving ladder) — unless we'd cycle or bust
        # the depth cap, in which case render a leaf pointer.
        for sq in sub_quests:
            if sq.id in visited or depth + 1 >= _MAX_TREE_DEPTH:
                sqh = handle_registry.try_format("quest", sq.id) or f"quest:{sq.id}"
                lines.append(f"{indent}  ◆ {sqh} {sq.title.splitlines()[0]} …")
                continue
            lines.append(self._render_tree(sq, depth=depth + 1, visited=visited))

        # Other servers, one group per kind.
        for kind in sorted(by_kind):
            refs = by_kind[kind]
            lines.append(f"{indent}  {kind} ({len(refs)}) serving:")
            for s in refs[:_MAX_TREE_SERVERS_PER_KIND]:
                sh = handle_registry.try_format(s.kind, s.id) or f"{s.kind}:{s.id}"
                title = (s.title or "").splitlines()[0] if s.title else ""
                lines.append(f"{indent}    ▸ {sh} {title[:70]}")
            hidden = len(refs) - _MAX_TREE_SERVERS_PER_KIND
            if hidden > 0:
                lines.append(
                    f"{indent}    … +{hidden} more — "
                    f"{render_verb('get', self.kind, id=ref.id, view='links')}"
                )

        # Deed ledger + tote (top-level only — a rollup, not per-node noise).
        if depth == 0:
            entries = self._log_entries(ref.id)
            deeds = [
                b for b in entries if (b.meta or {}).get("entry_type") == "milestone"
            ]
            tote = self._tote(entries)
            open_hyps = sum(
                1 for b in entries if (b.meta or {}).get("entry_type") == "hypothesis"
            )
            lines += ["", "── ledger ──"]
            lines.append(
                f"{len(entries)} logbook entr{'y' if len(entries) == 1 else 'ies'} · "
                f"{len(deeds)} deed{'s' if len(deeds) != 1 else ''} · "
                f"{open_hyps} hypothes{'is' if open_hyps == 1 else 'es'} · "
                f"tote {tote:g}"
            )
            for b in deeds[-8:]:
                stamp = b.created_at.date().isoformat() if b.created_at else "?"
                lines.append(f"  ✦ {stamp}  {b.text.splitlines()[0][:80]}")
            # bootstrap-roadmap-quest AC6: a roadmap ROOT renders its
            # capability ledger (demand · best supply · closing rung · state
            # per axis) — the same derived table the tick pins into the
            # dossier. Computed over the capability servers already in hand;
            # a non-roadmap quest pays nothing here.
            lines += self._render_capability_ledger(ref, live_servers)
            # Health (momentum + alignment floor) + gaps — the striving's own
            # exploration queue (slice 3, precis.quest.gaps).
            lines += self._render_health_and_gaps(ref, live_servers)
            if not server_ids:
                lines.append(
                    render_next_section(
                        [
                            (
                                f"{render_verb('link', 'todo', id='<todo-id>', target=handle, rel='serves')}",
                                "put a project/goal in this quest's service",
                            ),
                            (
                                f"{render_verb('put', self.kind, id=ref.id, text='…', entry='observation')}",
                                "record a logbook entry",
                            ),
                        ]
                    )
                )
        return "\n".join(lines)

    def _render_capability_ledger(self, ref: Ref, live_servers: list[Ref]) -> list[str]:
        """The capability ledger block for a roadmap-body quest (empty for
        every other body — no ledger, no lines)."""
        meta = ref.meta or {}
        if meta.get(_weave_tick.QUEST_BODY_META_KEY) != _weave_tick.QUEST_BODY_ROADMAP:
            return []
        from precis.quest import roadmap_ledger as ledger

        capabilities = [r for r in live_servers if ledger.is_capability_quest(r)][
            : ledger.LEDGER_MAX_CAPABILITIES
        ]
        rows = ledger.compute_ledger_for(self.store, capabilities)
        return ["", "── capability ledger ──", ledger.render_ledger_markdown(rows)]

    # ── slice 3: health (momentum + alignment) + gaps ────────────────

    def _render_health_and_gaps(self, ref: Ref, live_servers: list[Ref]) -> list[str]:
        """Momentum + alignment-floor + the gap list, for the tree/gaps views."""
        from precis.quest import gaps as gapmod

        out: list[str] = []
        health = gapmod.quest_health(self.store, ref.id, servers=live_servers)
        m = health.momentum
        out += ["", "── health ──"]
        momentum = (
            f"momentum: {m.label} · {m.recent_entries} recent log · "
            f"{m.recent_server_events} server event"
            f"{'' if m.recent_server_events == 1 else 's'}/{gapmod.MOMENTUM_WINDOW_DAYS}d"
        )
        if m.open_todo_servers:
            momentum += (
                f" · {m.open_todo_servers} open todo"
                f"{'' if m.open_todo_servers == 1 else 's'}"
            )
        if m.blocked_todo_servers:
            momentum += f" · {m.blocked_todo_servers} blocked (child-failed)"
        out.append(momentum)
        if health.alignment_checked:
            if health.alignment_flags:
                out.append(
                    f"alignment: {len(health.alignment_flags)} of "
                    f"{health.alignment_checked} embedded servers drifting off-aim:"
                )
                for fl in health.alignment_flags[:6]:
                    out.append(f"  ~ {fl.handle} cos={fl.cosine:.2f} {fl.title}")
            else:
                out.append(
                    f"alignment: all {health.alignment_checked} embedded servers on-aim"
                )

        gap_list = gapmod.quest_gaps(self.store, ref.id, servers=live_servers)
        if gap_list:
            out += ["", f"── gaps ({len(gap_list)}) — the exploration queue ──"]
            for g in gap_list:
                where = f"  [{g.handle}]" if g.handle else ""
                out.append(f"  ▫ {g.kind}: {g.detail}{where}")
        return out

    def _render_gaps_only(self, ref: Ref) -> str:
        """`view='gaps'` on one quest — its health + focused exploration queue."""
        from precis.quest import gaps as gapmod

        live = gapmod._live_servers(self.store, ref.id)
        handle = handle_registry.try_format(self.kind, ref.id) or f"quest:{ref.id}"
        lines = [f"# gaps — {handle}: {ref.title.splitlines()[0]}"]
        lines += self._render_health_and_gaps(ref, live)
        if not gapmod.quest_gaps(self.store, ref.id, servers=live):
            lines += ["", "no gaps — this striving is well-supported."]
        return "\n".join(lines)

    def _render_gaps_dashboard(self) -> Response:
        """`id='/gaps'` — the exploration queue across every active quest.

        Lifecycle-active quests stay visible during quiet periods. The same
        momentum calculation as the per-quest view also surfaces open ends on
        live quests with recent progress even when their lifecycle tag differs.
        """
        from precis.quest import gaps as gapmod

        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT r.ref_id, EXISTS ("
                "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
                "WHERE rt.ref_id = r.ref_id "
                "AND t.namespace = 'STATUS' AND t.value = 'active'"
                ") FROM refs r "
                "WHERE r.kind = 'quest' AND r.retired_at IS NULL "
                "ORDER BY COALESCE(r.prio, 5) ASC, r.ref_id ASC"
            ).fetchall()
        lines = ["# gaps across active quests — the exploration queue", ""]
        counts: list[int] = []
        for ref_id, active_status in rows:
            qid = int(ref_id)
            live = gapmod._live_servers(self.store, qid)
            m = gapmod.quest_momentum(self.store, qid, servers=live)
            if not active_status and m.label != "active":
                continue
            ref = self._resolve_live_ref(qid)
            gs = gapmod.quest_gaps(self.store, qid, servers=live)
            count = len(gs)
            counts.append(count)
            handle = handle_registry.try_format("quest", qid) or f"quest:{qid}"
            plural = "" if count == 1 else "s"
            lines.append(
                f"◆ {handle} [{m.label}] {ref.title.splitlines()[0]} "
                f"— {count} gap{plural}"
            )
            for g in gs[:4]:
                where = f"  [{g.handle}]" if g.handle else ""
                lines.append(f"    ▫ {g.kind}: {g.detail[:80]}{where}")
        if not counts:
            return Response(body="no active quests — nothing to surface gaps for.")
        total = sum(counts)
        qn = "" if len(counts) == 1 else "s"
        gn = "" if total == 1 else "s"
        lines.insert(1, f"{len(counts)} active quest{qn} · {total} gap{gn} total")
        return Response(body="\n".join(lines))

    def _roots_forest(
        self,
        *,
        q: str | None = None,
        sort: str | None = None,
        page: int = 1,
        mode: str | None = None,
        chunk_scope: str | None = None,
        exclude_ref_ids: list[int] | None = None,
        include_ref_ids: list[int] | None = None,
        extras: dict[str, Any] | None = None,
    ) -> Response:
        """``view='roots'`` argument gate (gr634363).

        The forest is the whole live ``serves`` DAG — a fixed shape.
        Every narrowing knob (q=/tags=/status=/link=/sort=, the ref-id
        channels, a page past 1) would silently no-op here, so each is
        refused with the working call rather than dropped — the same
        rule the scoped logbook search applies above.
        """
        unapplied = sorted(
            k
            for k, v in {
                "q": q,
                "sort": sort,
                "mode": mode,
                "chunk_scope": chunk_scope,
                "exclude_ref_ids": exclude_ref_ids,
                "include_ref_ids": include_ref_ids,
                **(extras or {}),
            }.items()
            if v not in (None, "", [], {})
        )
        if unapplied:
            verb = "is" if len(unapplied) == 1 else "are"
            raise BadInput(
                f"{unapplied} {verb} not applied by view='roots' — "
                "the forest is the whole live serves DAG",
                next='search {"t": "quest", "view": "roots"}',
            )
        try:
            page_n = int(page)
        except (TypeError, ValueError):
            page_n = 0
        if page_n != 1:
            raise BadInput(
                f"page={page!r} is not applied by view='roots' — "
                "the forest renders whole",
                next='search {"t": "quest", "view": "roots"}',
            )
        return self._render_roots_forest()

    def _render_roots_forest(self) -> Response:
        """The forest behind ``view='roots'`` / ``id='/roots'`` (gr634363).

        A quest is a *root* iff it serves no other LIVE quest (no
        outbound ``serves`` edge landing on one) — the rule the web
        ``/refs/quest`` index already applies
        (:func:`precis_web.routes.refs._quest_index`). One row per live
        quest, indented under each live quest it serves, so a single
        call lists the top-level strivings AND the ladder beneath them;
        a sub-quest serving two parents renders under both (a DAG, not
        a tree). A visited-set threaded down each root-to-node path
        keeps a ``serves`` cycle finite; a cycle reachable from no root
        promotes its members to fallback roots so bad data stays
        visible rather than vanishing from the page.
        """
        # The forest is the whole live serves DAG — page through every
        # live quest by id (a bare limit=500 silently dropped quest 501+
        # and misread children whose live parents fell outside the
        # fetched page as roots).
        refs: list[Ref] = []
        id_floor = 0
        while True:
            page = self.store.list_refs(kind="quest", id_min=id_floor, limit=500)
            if not page:
                break
            refs.extend(page)
            id_floor = max(r.id for r in page) + 1
        if not refs:
            body = "no live quests"
            body += render_next_section(
                [
                    (
                        f"{render_verb('put', self.kind, text='a striving worth a career')}",
                        "mint the first quest",
                    ),
                ]
            )
            return Response(body=body, result_count=0)
        live_ids = {r.id for r in refs}
        ref_by_id = {r.id: r for r in refs}
        statuses = {
            r.id: _status_of(self.store.tags_for(r.id)) or "active" for r in refs
        }
        # children[parent] = the live quests serving it. A quest that is
        # nobody's child has no outbound serves edge into a live quest —
        # it is a root. Inbound-first (same map the web index builds):
        # outbound is derived as the inverse instead of a second
        # per-quest query.
        children: dict[int, list[int]] = {}
        has_parent: set[int] = set()
        for r in refs:
            links = self.store.links_for(r.id, direction="in", relation="serves")
            kids = sorted({ln.src_ref_id for ln in links} & live_ids)
            if kids:
                children[r.id] = kids
                has_parent.update(kids)

        def sort_key(qid: int) -> tuple[int, float, int]:
            prio = ref_by_id[qid].prio
            return (
                0 if statuses[qid] == "active" else 1,
                float(prio) if prio is not None else float("inf"),
                qid,
            )

        rendered: set[int] = set()
        lines: list[str] = []

        def render_node(qid: int, path: frozenset[int], depth: int) -> None:
            r = ref_by_id[qid]
            rendered.add(qid)
            handle = handle_registry.try_format("quest", qid) or f"quest:{qid}"
            prio = f" prio={prio_display(r.prio)}" if r.prio is not None else ""
            title = (r.title or "").splitlines()[0]
            indent = "  " * depth
            lines.append(f"{indent}◆ {handle} [{statuses[qid]}]{prio} {title}")
            here = path | {qid}
            kids = sorted(
                (k for k in children.get(qid, []) if k not in here), key=sort_key
            )
            if depth + 1 >= _MAX_TREE_DEPTH:
                for kid in kids:
                    # The "…" row still renders the quest — mark it, or
                    # the orphan pass below promotes a merely deep
                    # acyclic chain to fallback roots and reports a
                    # serves cycle that does not exist.
                    rendered.add(kid)
                    kh = handle_registry.try_format("quest", kid) or f"quest:{kid}"
                    ktitle = (ref_by_id[kid].title or "").splitlines()[0]
                    lines.append(f"{indent}  ◆ {kh} {ktitle} …")
                return
            for kid in kids:
                render_node(kid, here, depth + 1)

        root_ids = sorted((r.id for r in refs if r.id not in has_parent), key=sort_key)
        for rid in root_ids:
            render_node(rid, frozenset(), 0)
        # A serves-cycle with no outside parent is reachable from no
        # root — promote its members so the bad data stays visible.
        orphans = sorted(live_ids - rendered, key=sort_key)
        for oid in orphans:
            render_node(oid, frozenset(), 0)

        rn = "" if len(root_ids) == 1 else "s"
        qn = "" if len(refs) == 1 else "s"
        header = f"# {len(root_ids)} quest root{rn} · {len(refs)} live quest{qn}"
        if orphans:
            on = "" if len(orphans) == 1 else "s"
            header += (
                f" · {len(orphans)} quest{on} unreachable from any root (serves cycle)"
            )
        body = "\n".join([header, "", *lines])
        body += render_next_section(
            [
                (
                    'get {"path": "quest/get", "id": "qu<id>", "view": "tree"}',
                    "roll up one root's servers + deed ledger",
                ),
                (
                    'get {"path": "quest/get", "id": "/gaps"}',
                    "the exploration queue across active quests",
                ),
            ]
        )
        return Response(
            body=body, result_count=len(rendered), result_ids=sorted(rendered)
        )

    def _render_create_ack(self, ref_id: int) -> Response:
        # Capture the id so the ``_create`` override can apply a create-time
        # ``PRIO:`` to the prio column after the base transaction commits.
        self._last_created_id = ref_id
        handle = handle_registry.try_format(self.kind, ref_id) or f"id={ref_id}"
        status = _status_of(self.store.tags_for(ref_id)) or "active"
        body = f"created quest {handle} (STATUS:{status})."
        body += render_next_section(
            [
                (
                    f"{render_verb('link', 'todo', id='<todo-id>', target=handle, rel='serves')}",
                    "put a project/goal in its service",
                ),
                (
                    f"{render_verb('put', self.kind, id=ref_id, text='…', entry='hypothesis')}",
                    "add a logbook entry",
                ),
                (
                    f"{render_verb('get', self.kind, id=ref_id, view='tree')}",
                    "roll up its servers + deed ledger",
                ),
            ]
        )
        return Response(body=body, ref_id=ref_id)


__all__ = ["QuestHandler"]
