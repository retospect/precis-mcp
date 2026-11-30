"""Quest Pareto frontier — the non-dominated candidate materials.

Every candidate a quest tries is a `structure` that ``serves`` it, carrying
relax **measures** (energy, max force, …). "Do better" = push the
**Pareto frontier** of those measures against the quest's objective vector
(rubric). Read-time computation of that frontier: non-dominated = *current
best*, dominated = *explored-and-beaten*, **provisional** =
*measured-but-unconfirmed* (untrusted barrier, or no converged relax yet —
see :class:`ProvisionalCandidate`), un-evaluated = *awaiting a sim*.

The objective vector (which measures, minimise or maximise) is the machine
reading of the quest's prose rubric — an open question. Defaults to
**minimise energy**, overridable per quest via ``meta.rubric_objectives =
[{"key": "energy", "sense": "min"}, …]``.

A quest may additionally declare a **composite** objective — a weighted sum
of other measures, human-set at seed time: ``meta.rubric_composite =
{"key": "score", "weights": {"barrier": 1.0, "U_L_abs": 0.5}}``.
:func:`_apply_rubric_composite` computes it onto each candidate at
frontier-assembly time (only when every weighted component is present, no
partial sums), so ``rubric_objectives`` can reference the composite's
``key`` like any other measure.
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import TYPE_CHECKING, Any, cast

from precis.quest.correction_policy import same_correction_policy
from precis.quest.pourbaix_map import U_RHE_WINDOW

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)

#: Energy-degeneracy tripwire tolerance (eV) — sub-DFT-noise convergence gap,
#: see :func:`_flag_energy_twins`.
_ENERGY_TWIN_EPS = 0.002

#: A surface elementary-step barrier above this magnitude (eV) is nonphysical,
#: not just "large" — the qu164903 audit's corner saga saw 12-14 eV readings
#: rank alongside sub-eV ones. N2's total dissociation energy (~9.8 eV) is
#: about the strongest bond scale a catalysis step could plausibly touch, so
#: 8.0 eV sits comfortably below every real artifact seen and above every
#: real barrier. Lives here (rather than :mod:`precis.quest.compute`, which
#: imports it) so :func:`_candidate_from_structure` can apply the SAME
#: ceiling at read time to a legacy row that predates
#: :func:`compute._flag_absurd_barrier` ever having run (gr356741) — one
#: number, two call sites, never duplicated.
_BARRIER_ABSURD_EV = 8.0

#: Default objective when a quest declares no rubric: the lowest-energy
#: (most stable) converged candidate wins.
DEFAULT_OBJECTIVES: tuple[tuple[str, str], ...] = (("energy", "min"),)

#: The environment-optimizer ranking pair (slab-environment-optimizer spec,
#: ruling me568266 + decision F 2026-11-13): a quest declaring
#: ``meta.environment_space`` ranks each slab at its own ``env_best`` —
#: ``env_best_J`` is the rubric's pick there, ``env_pareto_fraction`` the
#: share of the box that is viable and selective, a guard so a slab that
#: wins at one corner only cannot beat one that wins broadly. The fraction
#: is optional: a slab whose producer has not written it still ranks,
#: scored worst on that axis.
ENV_OBJECTIVES: tuple[tuple[str, str], ...] = (
    ("env_best_J", "max"),
    ("env_pareto_fraction", "max"),
)

#: The env objective a producer may not have written yet — optional on the
#: env front in EVERY automatic split, graduation's ``strict=True``
#: included: the ranking rule makes the fraction optional whenever
#: automatic env ranking applies, so a converged PASS slab with a valid J
#: and no fraction still confirms (and can graduate) instead of sinking to
#: provisional on a worst-case placeholder (review td659951).
_ENV_OPTIONAL: frozenset[str] = frozenset({"env_pareto_fraction"})

#: The provisional reason every run-point fallback row carries: the
#: optimizer has not produced env_best for the slab, so it is ranked at its
#: run point and never compared against the env-ranked cohort
#: (:func:`_run_point_split`).
_RUN_POINT_REASON = "no env_best yet: ranked at its run point"

_VALID_SENSES = frozenset({"min", "max"})


@dataclass(frozen=True)
class Candidate:
    """A candidate material + the measures of its best converged relax."""

    ref_id: int
    handle: str
    name: str
    measures: dict[str, float]
    converged: bool
    #: The candidate's point in the quest's named param space (``meta.params``,
    #: §7.8). Rides along for a later optimizer advisor; never a ranking measure.
    params: dict[str, Any] = field(default_factory=dict)
    #: Non-ranking diagnostic flags stamped by harvest (e.g. the pathway
    #: quality verdict — ``barrier_trusted``/``barrier_neb_failed``/
    #: ``barrier_desorbed``, see :func:`precis.quest.compute._pathway_quality`).
    #: An untrusted barrier is excluded from ``measures`` entirely (it must
    #: not rank or dominate — "noise should be excluded from ranking"); its
    #: raw value survives here as ``barrier_untrusted_value`` purely for
    #: display (:func:`leaderboard`). Rides along for the leaderboard's
    #: quality column and :func:`precis.quest.graduate.graduate_frontier`'s
    #: belt-and-suspenders gate; never a measure.
    flags: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProvisionalCandidate:
    """A candidate with at least one measured-but-unconfirmed objective value.

    An untrusted barrier, or one harvested with no converged relax, must
    not render indistinguishable from "never tried" — surfaced here,
    clearly marked, without touching the strict trust semantics
    :mod:`precis.quest.graduate` gates on (still reads
    ``candidate.flags['barrier_trusted'] is True`` unchanged).

    Wraps the underlying :class:`Candidate` **unmodified** —
    ``candidate.measures``/``.flags`` are exactly what :func:`pareto_split`
    saw (an untrusted barrier stays absent from ``candidate.measures``,
    excluded from real ranking). ``measures`` here is a *separate* merged
    view for provisional display/ranking only: trusted values where
    present, backfilled from ``flags[f"{key}_untrusted_value"]``
    (stashed by :func:`_candidate_from_structure`) — ``untrusted_keys``
    names which came from that backfill. ``reasons`` is a short
    human-readable list of why it isn't confirmed (derived from the same
    flags/warnings). ``on_frontier`` marks membership in the *provisional*
    Pareto frontier (:func:`_provisional_split`) — a separate,
    non-authoritative split over confirmed + provisional candidates; the
    confirmed ``FrontierResult.frontier`` is unaffected either way.
    """

    candidate: Candidate
    measures: dict[str, float]
    untrusted_keys: frozenset[str]
    reasons: list[str]
    on_frontier: bool = False


@dataclass(frozen=True)
class FrontierResult:
    objectives: list[tuple[str, str]]
    frontier: list[Candidate] = field(default_factory=list)  # non-dominated
    dominated: list[Candidate] = field(default_factory=list)  # explored + beaten
    #: Measured-but-unconfirmed (untrusted value, or no converged relax) —
    #: additive field (§Cycle — untrusted-barrier visibility): pulled OUT of
    #: ``unevaluated`` so "awaiting a sim" means genuinely never measured.
    #: Every existing caller that only reads ``objectives``/``frontier``/
    #: ``dominated``/``unevaluated`` keeps working unchanged; a caller that
    #: wants the newly-surfaced candidates reads this list too.
    provisional: list[ProvisionalCandidate] = field(default_factory=list)
    unevaluated: list[Candidate] = field(default_factory=list)  # no measures yet
    #: Objective keys the split treated as optional (``rubric_objectives``
    #: items flagged ``"optional": true``) — additive, so a renderer can say
    #: WHICH required axis an unevaluated-but-converged candidate lacks
    #: instead of "(none converged yet)" (gr345354).
    optional: frozenset[str] = frozenset()
    #: The quest's run-point objectives when the environment-space ranking
    #: rule applied (:func:`quest_frontier` — non-empty iff the quest
    #: declared ``meta.environment_space`` and the caller passed no
    #: explicit objectives). A renderer needs them for the run-point
    #: fallback cohort's columns: ``objectives`` is then
    #: :data:`ENV_OBJECTIVES`, which names none of them.
    run_point_objectives: list[tuple[str, str]] = field(default_factory=list)
    #: Strict PASS-only set, alongside the working PASS+WARN frontier.
    pass_frontier: list[Candidate] = field(default_factory=list)


def assurance_note(c: Candidate) -> str:
    """Carry the approximation marker and its cause across frontier readers."""
    if c.flags.get("barrier_assurance") == "WARN":
        return "≈ WARN: " + ", ".join(c.flags.get("barrier_assurance_reasons") or [])
    return str(c.flags.get("barrier_assurance") or "")


def _warn_barrier(flags: Mapping[str, Any]) -> bool:
    """Only an explicitly verified WARN stamp can relax the binary rank gate."""
    return (
        flags.get("barrier_assurance") == "WARN"
        and not any(
            flags.get(k)
            for k in (
                "barrier_absurd",
                "barrier_neb_failed",
                "barrier_desorbed",
                "barrier_wrong_site",
                "barrier_twin_disagreement",
                "barrier_trust_note",
            )
        )
        and flags.get("barrier_seed_blocker")
        in (None, "seeds:1-independent", "engine:stale")
    )


#: Quest hub v2 / Cycle C J4 — the Pareto-scatter axis choice. A starter pick
#: (Reto, 2026-07-25). Kinetics cutover: this pair is now only the
#: **fallback** a quest falls back to when it declares fewer than two
#: rubric objectives (:func:`plot_axes_for`) — a quest with >= 2 declared
#: objectives plots its own first two instead, so a catalyst quest's
#: scatter shows its real headline trade-off (log_tof vs ``atom_cost``)
#: rather than this starter pick.
#:
#: X = "highest barrier" → the autocatpath rate-limiting barrier
#: :func:`compute._autocatpath_measures_from_job` stamps onto a candidate's own
#: ``meta`` (harvested by :func:`_candidate_from_structure` above as the
#: ``"barrier"`` measure) — an exact match, no substitution needed.
#:
#: Y = "highest intermediate energy" → no separate "intermediate" concept
#: exists on a candidate yet (a quest's candidates ARE the structures, one
#: `structure` server per candidate material/intermediate — see the module
#: docstring), so the closest available measure is the candidate's own
#: relaxed ``"energy"`` (from ``struct_runs``, the default quest objective —
#: see :data:`DEFAULT_OBJECTIVES`): a candidate's relax energy literally IS
#: that intermediate's energy.
PARETO_X_MEASURE = "barrier"
PARETO_X_LABEL = "Barrier (eV)"
PARETO_Y_MEASURE = "energy"
PARETO_Y_LABEL = "Relaxed energy (eV)"

#: Human-readable axis labels for measures the scatter/PNG twin might plot —
#: read by :func:`plot_axes_for` for a quest's own declared axes (an unknown
#: key falls back to the bare key itself, so a future measure never crashes
#: the label lookup, just shows unpretty).
_AXIS_LABELS: dict[str, str] = {
    "log_tof": "log₁₀ TOF (site⁻¹ s⁻¹)",
    "atom_cost": "log₁₀ atom cost ($/kg)",
    "barrier": "Barrier (eV)",
    "energy": "Relaxed energy (eV)",
    "selectivity_margin": "Selectivity margin (eV)",
    "poison_margin": "Poison margin (eV)",
    "U_L_abs": "|U_L| (V vs RHE)",
    "U_L": "U_L (V vs RHE)",
    "U_opt": "U_opt (V vs RHE)",
    "span": "Energetic span (eV)",
    "span_at_Uopt": "Energetic span at U_opt (eV)",
    "P_side": "Side-product probability",
    "trap_margin": "Trap margin (eV)",
    "log_tof_p5": "log₁₀ TOF, 5th pct",
    "log_tof_p95": "log₁₀ TOF, 95th pct",
    "window_area_VpH": "Operating window (V·pH)",
    "window_fraction": "Operating window fraction",
    "shapley_sumsq_raw": "Shapley Σφ² (raw)",
    "shapley_ipr": "Effective bottlenecks (IPR)",
    "ridge_churn": "Ridge churn",
    "her_margin_at_Uopt": "HER margin at U_opt (eV)",
    "reset_window_area": "Guaranteed-reset window (V·pH)",
    "reset_window_fraction": "Guaranteed-reset window fraction",
    "env_best_J": "env_best J (eV)",
    "env_pareto_fraction": "env Pareto fraction",
    "bep_flux_share": "BEP-priced flux share",
    "q_over_k": "Q/K (overall reaction)",
    "mari": "Most-abundant surface intermediate",
    "poisoned": "Poisoned surface",
    "surface_holders": "Species holding the surface",
    "kinetics_method": "Kinetics rung",
}


def axis_label_for(key: str) -> str:
    return _AXIS_LABELS.get(key, key)


#: Precise per-axis descriptions for the quest hub's Pareto scatter — read by
#: :func:`axis_description_for` and rendered in a `<details>` block under the
#: scatter (:func:`precis_web.routes.refs._quest_detail`). Chemistry-verified
#: against the code that stamps each measure (:mod:`precis.quest.compute`) —
#: do not soften or paraphrase these without re-checking the source.
_AXIS_DESCRIPTIONS: dict[str, str] = {
    "barrier": (
        "Largest single-step activation energy on the root→product route: "
        "for each chemical step, E(transition state) − E(the intermediate "
        "that step starts from), and the axis shows the biggest of those. "
        "It is not the height above the clean slab — that is the energetic "
        "span. Barriers come from climbing-image NEB at U = 0 and do not "
        "shift with potential under the computational hydrogen electrode. "
        "eV, lower is better. Nulled when the route's barrier is blocked by "
        "a trust check."
    ),
    "span": (
        "Energetic span (Kozuch–Shaik): the tallest climb from any "
        "intermediate to any later transition state along the route, "
        "measured from the lowest preceding intermediate. It can exceed "
        "every single-step barrier when a deep well precedes a high "
        "transition state. eV, lower is better."
    ),
    "span_at_Uopt": (
        "The energetic span after shifting every state by n_H·eU at the "
        "candidate's own U_opt (barriers are not shifted). Each candidate "
        "is read at a different potential. eV, lower is better."
    ),
    "log_tof": (
        "log₁₀ of the steady-state turnover frequency per top-layer site "
        "from mean-field microkinetics (Eyring rates for surface steps, "
        "Hertz–Knudsen for adsorption) at 298.15 K and the configured "
        "pressures, solved on the U = 0 V vs RHE free energies. Present "
        "only when the kinetics solve is trusted (finite positive TOF, "
        "bracket agrees). Higher is better."
    ),
    "U_L": (
        "Limiting potential: U_L = −max ΔG over the proton-electron steps "
        "at U = 0, the potential (V vs RHE) at which every such step is "
        "downhill; negative for a reduction. Thermodynamic only: it says "
        "nothing about barriers."
    ),
    "U_L_abs": (
        "|U_L|, the limiting potential's magnitude — the thermodynamic "
        "overpotential proxy (V vs RHE). Lower is better. U_L = −max ΔG "
        "over the proton-electron steps at U = 0; barriers are not "
        "included."
    ),
    "U_opt": (
        "The potential (V vs RHE) that minimises the energetic span, "
        "closed form from the crossings of the potential-shifted state and "
        "transition-state lines, bounded to the swept window "
        "(−1.0…+0.5 V): beyond it is gas evolution, so an optimum out "
        "there ranks at the nearest edge (flag U_opt_bounded)."
    ),
    "P_side": (
        "Probability the route diverts to a side product: 1 − ∏ over forks "
        "of exp(−Ea_main/kT) / Σ exp(−Ea_i/kT) at 298.15 K, over chemical "
        "(potential-independent) barriers. Null when any fork lacks a "
        "barrier. Lower is better."
    ),
    "energy": (
        "Relaxed total energy of the candidate slab from its converged "
        "relax run, on the calculator's own zero (eV). Not comparable "
        "across compositions: swapping a dopant atom moves it by that "
        "atom's own energy."
    ),
    "atom_cost": (
        "log₁₀ of the catalyst's raw-material cost in $/kg from element "
        "prices. Lower is better."
    ),
    "selectivity_margin": (
        "Smallest (side Ea − main Ea) over the route's forks, eV; positive "
        "disfavours side products. Higher is better."
    ),
    "trap_margin": (
        "Best-route span minus the highest escape barrier from any "
        "off-route state, eV; negative means a kinetic trap deeper than "
        "the route. Higher is better."
    ),
    "poison_margin": (
        "Worst screened poison's adsorption free energy relative to the "
        "substrate's, eV; negative means the poison outcompetes the "
        "reactant. Higher is better."
    ),
    "log_tof_p5": (
        "log₁₀ TOF, 5th percentile: the low end of the Monte-Carlo 5–95% "
        "band the kinetics solve samples from the route's own barrier "
        "uncertainty, present only alongside a trusted log_tof. Higher "
        "is better."
    ),
    "log_tof_p95": (
        "log₁₀ TOF, 95th percentile: the high end of the Monte-Carlo 5–95% "
        "band the kinetics solve samples from the route's own barrier "
        "uncertainty, present only alongside a trusted log_tof. Higher "
        "is better."
    ),
    "window_area_VpH": (
        "Area of the honest operating window (V·pH): the surface-Pourbaix "
        "resting-termination mask at the assumed state, intersected with "
        "every staircase rung's viable region (a rung is viable where its "
        "ΔG(U) ≤ ε) and the HER-selectivity mask. Computed by "
        "staircase_masks.operating_window over the candidate's own anchors "
        "and routes; absent while either is missing. Higher is better."
    ),
    "window_fraction": (
        "The operating window as a fraction of the swept (U_RHE, pH) grid — "
        "window_area_VpH normalised to the grid. Higher is better."
    ),
    "shapley_sumsq_raw": (
        "Area-weighted sum over the grid of the per-point squared Shapley "
        "vector (Σᵢφᵢ²·cell area, V·pH): how concentrated the lost window "
        "is on one or a few rungs — 'big and concentrated is the worst of "
        "all' (SPSO §8.4). Not a plain field sum, which would just return "
        "the lost-window map."
    ),
    "shapley_ipr": (
        "Effective number of bottlenecks: the area-weighted mean inverse "
        "participation ratio of the per-point Shapley vector, "
        "(Σᵢφᵢ)²/Σᵢφᵢ². 1 = one rung owns the lost window (a clean "
        "bottleneck diagnosis); ~N = the blame is shared across rungs. "
        "Lower is better."
    ),
    "ridge_churn": (
        "Fraction of grid cells whose dominant (max-Shapley) rung differs "
        "from a dominant-holding neighbour — the ridge-density fragility "
        "scalar; tie and no-loss cells are excluded. Lower is better."
    ),
    "her_margin_at_Uopt": (
        "limiting ΔG(HER) − limiting ΔG(main route) at the operating "
        "window's U centroid — the same sign convention as "
        "staircase_masks.her_mask's margin: positive means the main "
        "route's limiting step beats hydrogen evolution (e.g. NORR wins "
        "over HER). Higher is better."
    ),
    "reset_window_area": (
        "Area of the guaranteed-reset window (V·pH): the operating "
        "window intersected with the slice-7 reset_ok mask — every "
        "staircase edge downhill by its priced overdrive margin "
        "(overdrive η, BEP fit, or measured NEB barrier per edge), "
        "launched from the far edge of each rung's propagated σ (the "
        "§6.3 pessimistic series composition). Stamped beside "
        "window_area_VpH, never blended into it. Higher is better."
    ),
    "reset_window_fraction": (
        "The guaranteed-reset window as a fraction of the swept "
        "(U_RHE, pH) grid — reset_window_area normalised. Higher is "
        "better."
    ),
    "env_best_J": (
        "The bottleneck objective J (eV) at the slab's own best "
        "environment point — the rubric's pick from the stored-point "
        "evaluator (the minimum over its environment terms, kinetics at "
        "the run U, never a joint optimum). Higher is better."
    ),
    "env_pareto_fraction": (
        "The share of the box that is viable and selective — the "
        "fraction of the environment box where the slab passes the "
        "physical and trust masks; its denominator is the producer's "
        "sampled sweep box. Higher is better."
    ),
    "bep_flux_share": (
        "The share of the net step flux (target production) that runs "
        "through steps whose barrier was BEP-priced rather than measured by "
        "NEB. Above 0.5 the TOF depends on predicted barriers and the "
        "solve is untrusted (its log₁₀ TOF is left off the ranked "
        "measures); this share itself is always kept. 0–1, lower means "
        "more of the rate rests on measured barriers."
    ),
    "q_over_k": (
        "Q/K of the overall reaction at the solved conditions: the "
        "reaction quotient over the equilibrium constant. 1 is equilibrium, "
        "≪ 1 is driven forward; a TOF at Q/K near 1 is a net of "
        "forward and reverse flux."
    ),
    "mari": (
        "Most-abundant surface intermediate (MARI): the species with the "
        "largest steady-state coverage in the kinetics record, other than "
        "the vacancy, written token@site-class. Categorical — colours and "
        "filters the plot, never an axis."
    ),
    "poisoned": (
        "Whether the mean-field solve found the surface poisoned: yes when "
        "its diagnosis is a poisoned surface, no when the solve converged "
        "cleanly, unknown otherwise. Categorical — colours and filters "
        "the plot, never an axis."
    ),
    "surface_holders": (
        "The species covering the sites when the surface is poisoned "
        "(the mean-field diagnosis's covering list). Present only on a "
        "poisoned solve. Categorical — colours and filters the plot, "
        "never an axis."
    ),
    "kinetics_method": (
        "The kinetics rung that supplied the ranked TOF: chain (the "
        "reaction-chain rate), mf (mean-field steady state) or kmc "
        "(lattice kinetic Monte Carlo). Categorical — colours and "
        "filters the plot, never an axis."
    ),
}


def axis_description_for(key: str) -> str:
    """A precise, chemistry-verified prose description of what ``key``
    measures, or ``""`` for an unknown key (never a fabricated guess)."""
    return _AXIS_DESCRIPTIONS.get(key, "")


#: Categorical (string-valued) kinetics measures: they live on a candidate's
#: ``flags``, colour and filter the Pareto plot, and never reach x or y
#: (gr553414). Order is the picker's order.
CATEGORICAL_KEYS: tuple[str, ...] = (
    "kinetics_method",
    "poisoned",
    "mari",
    "surface_holders",
)

#: Picker families in the gripe's order (gr553414), then a catch-all. Exact
#: keys first; prefix rules (``window_*``, ``shapley_*``, ``*_retries`` …)
#: in :func:`axis_family_for`.
AXIS_FAMILIES: tuple[str, ...] = (
    "Kinetics",
    "Thermodynamics / electrochem",
    "Barriers",
    "Selectivity",
    "Structure / cost",
    "Diagnostics",
    "Other",
)
_FAMILY_KEYS: dict[str, frozenset[str]] = {
    "Kinetics": frozenset(
        {
            "tof",
            "log_tof",
            "log_tof_p5",
            "log_tof_p95",
            "bep_flux_share",
            "q_over_k",
            "mari",
            "poisoned",
            "surface_holders",
            "kinetics_method",
            "ea_app",
        }
    ),
    "Thermodynamics / electrochem": frozenset(
        {
            "U_L",
            "U_L_abs",
            "U_opt",
            "span",
            "span_at_Uopt",
            "her_margin_at_Uopt",
            "reset_window_area",
            "reset_window_fraction",
            "env_best_J",
            "env_pareto_fraction",
        }
    ),
    "Barriers": frozenset({"barrier", "adsorption_barrier"}),
    "Selectivity": frozenset(
        {"selectivity_margin", "trap_margin", "poison_margin", "P_side"}
    ),
    "Structure / cost": frozenset(
        {"energy", "atom_cost", "max_force", "max_disp", "n_steps"}
    ),
    "Diagnostics": frozenset({"ridge_churn", "barrier_marginal_count"}),
}
#: (prefix, family) rules for keys not named above.
_FAMILY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("window_", "Thermodynamics / electrochem"),
    ("order_", "Kinetics"),
    ("optimum_", "Kinetics"),
    ("shapley_", "Diagnostics"),
)


def axis_family_for(key: str) -> str:
    """The picker family of ``key`` (one of :data:`AXIS_FAMILIES`)."""
    for family, keys in _FAMILY_KEYS.items():
        if key in keys:
            return family
    for prefix, family in _FAMILY_PREFIXES:
        if key.startswith(prefix):
            return family
    if key.endswith("_retries"):
        return "Diagnostics"
    return "Other"


def grouped_axis_keys(
    counts: dict[str, int],
) -> list[tuple[str, list[tuple[str, str, int]]]]:
    """``[(family, [(key, label, count), ...])]`` over the NUMERIC keys of
    ``counts`` (categorical keys never reach x or y — see
    :func:`categorical_axis_keys`), families in :data:`AXIS_FAMILIES` order,
    empty families dropped, keys sorted within a family."""
    by_family: dict[str, list[tuple[str, str, int]]] = {f: [] for f in AXIS_FAMILIES}
    for key in sorted(counts):
        if key in CATEGORICAL_KEYS:
            continue
        by_family[axis_family_for(key)].append((key, axis_label_for(key), counts[key]))
    return [(f, rows) for f, rows in by_family.items() if rows]


def categorical_axis_keys(
    counts: dict[str, int],
) -> list[tuple[str, str, int]]:
    """``[(key, label, count)]`` for the categorical keys with >= 1
    candidate, in :data:`CATEGORICAL_KEYS` order."""
    return [
        (k, axis_label_for(k), counts[k]) for k in CATEGORICAL_KEYS if counts.get(k)
    ]


#: Flag-held numeric diagnostics that stay out of ranking (``measures`` is
#: what ranks) yet are selectable and plottable on the Pareto picker.
PLOT_ONLY_KEYS: tuple[str, ...] = ("adsorption_barrier",)


def _lift_plot_only(
    measures: dict[str, float], flags: dict[str, Any]
) -> dict[str, float]:
    extra = {
        k: float(v)
        for k in PLOT_ONLY_KEYS
        if k not in measures
        and isinstance(v := flags.get(k), (int, float))
        and not isinstance(v, bool)
    }
    return {**measures, **extra} if extra else measures


def with_plot_only_measures(
    candidates: Sequence[Candidate],
    provisional: Sequence[ProvisionalCandidate] = (),
) -> tuple[list[Candidate], list[ProvisionalCandidate]]:
    """Copies of the bands with :data:`PLOT_ONLY_KEYS` lifted from flags
    into ``measures`` — for the picker and scatter only; call it AFTER
    ranking so these diagnostics never rank or dominate."""
    cands = [
        replace(c, measures=_lift_plot_only(c.measures, c.flags)) for c in candidates
    ]
    provs = [
        replace(pc, measures=_lift_plot_only(pc.measures, pc.candidate.flags))
        for pc in provisional
    ]
    return cands, provs


#: Discrete palette for a categorical colour axis (Okabe–Ito, colourblind
#: safe). A value past the ninth cycles; the legend lists every value.
_CATEGORY_PALETTE: tuple[str, ...] = (
    "#0072b2",
    "#e69f00",
    "#009e73",
    "#cc79a7",
    "#d55e00",
    "#56b4e9",
    "#f0e442",
    "#000000",
    "#999999",
)


def _cat_value(flags: dict[str, Any], key: str) -> str | None:
    v = flags.get(key)
    return v if isinstance(v, str) and v else None


def categorical_value_counts(
    candidates: Sequence[Candidate],
    provisional: Sequence[ProvisionalCandidate] = (),
) -> dict[str, dict[str, int]]:
    """``{categorical key: {value: candidates carrying it}}`` over every
    band (the provisional wrapper's own candidate included); a key nobody
    carries is absent."""
    out: dict[str, dict[str, int]] = {}
    for c in (*candidates, *(pc.candidate for pc in provisional)):
        for key in CATEGORICAL_KEYS:
            v = _cat_value(c.flags, key)
            if v is not None:
                vals = out.setdefault(key, {})
                vals[v] = vals.get(v, 0) + 1
    return out


def parse_categorical_filter(
    raw: str | None, value_counts: dict[str, dict[str, int]]
) -> tuple[str, str] | None:
    """``"key=value"`` -> ``(key, value)`` when ``key`` is categorical and
    some candidate carries ``value``; anything else is no filter."""
    if not raw or "=" not in raw:
        return None
    key, _, value = raw.partition("=")
    if value in value_counts.get(key, {}):
        return key, value
    return None


#: Shared conditions footnote for the axis-description block — the
#: computational hydrogen electrode's shift rule + the "trusted values only"
#: point that applies to every plotted measure, not repeated per-axis.
AXIS_CONDITIONS_NOTE = (
    "All energies are Gibbs free energies at 298.15 K on the RHE scale "
    "under the computational hydrogen electrode: state energies shift by "
    "n_H·eU, barriers do not. Points show trusted values only."
)


def better_arrow_for(axis: str, sense: str | None) -> str:
    """A short "which way is better" suffix for an axis label, or ``""``.

    ``sense`` is the declared objective sense (``"min"``/``"max"``) for the
    measure plotted on ``axis`` (``"x"``/``"y"``) — ``None``/unknown (the
    plotted axis isn't a declared rubric objective at all) means no
    direction is known, so the suffix is empty rather than a guess. The x
    axis reads left-to-right as printed (``← better`` / ``better →``); the y
    axis plots higher values higher up on screen (:func:`build_frontier_
    scatter`'s ``_cy`` flip), so a **min**-sense measure's better direction
    is *downward* (``↓ better``) and a **max**-sense measure's is *upward*
    (``↑ better``) — optunacy-style hint for the quest hub scatter and its
    PNG twin (:mod:`precis.quest.figures`)."""
    if sense not in _VALID_SENSES:
        return ""
    if axis == "x":
        return "← better" if sense == "min" else "better →"
    return "↓ better" if sense == "min" else "↑ better"


#: Matplotlib's "viridis" colormap, sampled at 9 evenly-spaced stops —
#: perceptually-uniform, colorblind-safe, the same ramp optunacy uses for its
#: z-axis coloring. :func:`viridis_color` linearly interpolates between the
#: two nearest stops rather than pulling in matplotlib at read time (this
#: module has no other matplotlib dependency — the PNG twin does, in
#: :mod:`precis.quest.figures`).
_VIRIDIS_STOPS: tuple[str, ...] = (
    "#440154",
    "#472d7b",
    "#3b528b",
    "#2c728e",
    "#21918c",
    "#28ae80",
    "#5ec962",
    "#addc30",
    "#fde725",
)


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def viridis_color(t: float) -> str:
    """``#rrggbb`` for ``t`` clamped to ``[0, 1]`` — linear interpolation
    between the two nearest :data:`_VIRIDIS_STOPS`."""
    t = min(1.0, max(0.0, t))
    n = len(_VIRIDIS_STOPS) - 1
    pos = t * n
    i = min(int(pos), n - 1)
    frac = pos - i
    r0, g0, b0 = _hex_to_rgb(_VIRIDIS_STOPS[i])
    r1, g1, b1 = _hex_to_rgb(_VIRIDIS_STOPS[i + 1])
    r = round(r0 + (r1 - r0) * frac)
    g = round(g0 + (g1 - g0) * frac)
    b = round(b0 + (b1 - b0) * frac)
    return f"#{r:02x}{g:02x}{b:02x}"


def pareto_axes(
    quest_meta: dict[str, Any] | None,
    objectives: list[tuple[str, str]],
    x: str | None,
    y: str | None,
) -> tuple[str, str, str, str]:
    """``(x_key, y_key, x_label, y_label)`` — an explicit ``x=``/``y=`` pair
    honored over :func:`~precis.quest.frontier.plot_axes_for`'s quest-default
    pick. Both or neither must be given; each must be one of the quest's
    resolved rubric objective keys (a ``ValueError`` naming the keys
    otherwise)."""
    if x is None and y is None:
        return plot_axes_for(quest_meta, objectives)
    keys = [k for k, _s in objectives]
    if x is None or y is None:
        raise ValueError(
            f"x and y must be passed together (got x={x!r}, y={y!r}); "
            f"rubric objective keys: {keys}"
        )
    bad = sorted({str(a) for a in (x, y) if a not in keys})
    if bad:
        raise ValueError(
            f"unknown objective axis(es) {bad}; rubric objective keys: {keys}"
        )
    if x == y:
        raise ValueError(
            f"x and y must be different axes, both were {x!r}; rubric objective keys: {keys}"
        )
    return x, y, axis_label_for(x), axis_label_for(y)


def plot_axes_for(
    quest_meta: dict[str, Any] | None, objectives: list[tuple[str, str]]
) -> tuple[str, str, str, str]:
    """``(x_key, y_key, x_label, y_label)`` — the quest's own Pareto-scatter axes.

    Kinetics cutover: a quest that declares >= 2 ``rubric_objectives`` plots
    its own first two (a catalyst quest orders log_tof/``atom_cost``
    first — the headline activity/cost trade-off) instead of the fixed hub-v2
    starter pick (:data:`PARETO_X_MEASURE`/:data:`PARETO_Y_MEASURE`), which
    remains the fallback for every quest that declares fewer than two (the
    single-objective default, or a hand-built quest with no
    ``rubric_objectives`` at all) — unaffected by this change.

    ``quest_meta`` (the quest ref's raw ``meta``, not required to be
    parsed) is consulted alongside the already-resolved ``objectives``
    (:func:`_objectives_for`'s output) so a quest whose raw
    ``rubric_objectives`` names >= 2 axes but had one dropped by that
    function's defensive parse (a malformed key/sense) still falls back
    cleanly rather than indexing past a shorter resolved list.
    """
    raw = (quest_meta or {}).get("rubric_objectives")
    declared_two_plus = isinstance(raw, list) and len(raw) >= 2
    if declared_two_plus and len(objectives) >= 2:
        x_key, y_key = objectives[0][0], objectives[1][0]
    else:
        x_key, y_key = PARETO_X_MEASURE, PARETO_Y_MEASURE
    return x_key, y_key, axis_label_for(x_key), axis_label_for(y_key)


#: Minimum plottable candidates (both axis measures present) before the
#: scatter is worth drawing — below this a two-point line/point cloud with
#: no real shape isn't more legible than the text frontier already below it.
_SCATTER_MIN_POINTS = 2

#: Default SVG geometry (px) — a `viewBox` this size, `pad` reserved on every
#: edge for axis labels/breathing room around the outermost points. Sized to
#: render ~1:1 inside the hub template's `max-w-3xl` wrapper so the in-viewBox
#: font sizes land at their nominal px on screen.
_SVG_WIDTH = 760.0
_SVG_HEIGHT = 440.0
_SVG_PAD = 36.0

#: Fraction of the data span added as padding on each side of the axis range,
#: so the extreme points never sit flush against the plot border.
_RANGE_PAD_FRACTION = 0.1

#: Tick count the nice-step search aims for on each axis — the actual count
#: varies (round steps rarely divide the range evenly) but stays close.
#: Per-axis: the canvas is wider than tall, so x affords more ticks.
_AXIS_TICK_TARGET = 5
_AXIS_TICK_TARGET_X = 8
_AXIS_TICK_TARGET_Y = 6

#: Contour underlay (optunacy-style filled bands + iso-lines under the
#: markers, :func:`_contour_underlay`) — geometry knobs. The minimum-input
#: floor exists because an IDW field interpolated from a handful of points
#: is fiction, not signal; below it the underlay is silently omitted.
_CONTOUR_MIN_POINTS = 5
_CONTOUR_GRID_NX = 60
_CONTOUR_GRID_NY = 40
_CONTOUR_IDW_POWER = 2.0
#: Target count for the nice-step level search (same 1/2/5 ladder as the
#: axis ticks) — bands = levels + the two half-open outer bands.
_CONTOUR_LEVEL_TARGET = 8


def _nice_ticks(lo: float, hi: float, target: int = _AXIS_TICK_TARGET) -> list[float]:
    """Round tick values inside ``[lo, hi]`` on a 1/2/5×10ᵏ step.

    The classic nice-numbers walk: pick the smallest step from the
    {1, 2, 5}·10ᵏ ladder that yields at most ``target`` intervals over the
    span, then emit every multiple of it inside the range. A degenerate span
    (``hi <= lo``) returns the single value — the flat-line case
    :func:`build_frontier_scatter` already guards its scaling for.
    """
    span = hi - lo
    if span <= 0:
        return [lo]
    raw = span / max(target - 1, 1)
    mag = 10.0 ** math.floor(math.log10(raw))
    step = 10.0 * mag
    for mult in (1.0, 2.0, 5.0):
        if mult * mag >= raw:
            step = mult * mag
            break
    first = math.ceil(lo / step) * step
    ticks: list[float] = []
    v = first
    while v <= hi + step * 1e-9:
        ticks.append(round(v, 10))
        v += step
    return ticks


@dataclass(frozen=True)
class FrontierScatter:
    """A plottable Pareto scatter — geometry pre-computed, template-ready.

    ``points`` are plain dicts (not a dataclass) since the caller may stamp
    an ``open_url`` onto each before handing them to Jinja; every point
    already carries pixel-space ``cx``/``cy`` so the template does no math.
    ``x_ticks``/``y_ticks`` are likewise pre-projected axis ticks
    (``{"value", "pos", "label"}`` with ``pos`` in pixel space — an x for
    x-ticks, a y for y-ticks), and ``pad`` is the plot-area inset the
    template draws the axis lines on.
    """

    points: list[dict[str, Any]]
    x_label: str
    y_label: str
    x_min: float
    x_max: float
    y_min: float
    y_max: float
    width: float = _SVG_WIDTH
    height: float = _SVG_HEIGHT
    pad: float = _SVG_PAD
    x_ticks: list[dict[str, Any]] = field(default_factory=list)
    y_ticks: list[dict[str, Any]] = field(default_factory=list)
    #: "which way is better" suffixes (:func:`better_arrow_for`) for the
    #: plotted x/y axis — empty when the plotted measure isn't one of the
    #: quest's declared rubric objectives (no known direction).
    x_better: str = ""
    y_better: str = ""
    #: Optional z-axis (color) dimension — optunacy-style Viridis ramp
    #: (:func:`viridis_color`). ``z_key`` is the plotted measure name (also
    #: doubling as the "z is active" flag — ``None`` when no ``z_measure``
    #: was given, or none of the plottable points carried a value for it);
    #: ``z_stops`` mirrors :data:`_VIRIDIS_STOPS` for the template's CSS
    #: gradient colorbar, empty when z isn't active.
    z_key: str | None = None
    z_label: str = ""
    z_min: float | None = None
    z_max: float | None = None
    z_stops: list[str] = field(default_factory=list)
    #: Optional filled-contour underlay (:func:`_contour_underlay`) — drawn
    #: beneath the gridlines/markers when z-coloring is active. ``contour_bands``
    #: are ``{"path", "color"}`` filled band polygons (evenodd — holes are
    #: extra subpaths); ``contour_lines`` are bare iso-line path strings.
    #: Both empty when z is off, the caller opted out, or too few trusted
    #: points carry a z value to interpolate honestly.
    contour_bands: list[dict[str, str]] = field(default_factory=list)
    contour_lines: list[str] = field(default_factory=list)
    #: Filter-threshold guides (:func:`build_frontier_scatter`'s
    #: ``barrier_max``/``log_tof_min``) — ``{"x1","y1","x2","y2","label"}``
    #: in pixel space, drawn as dashed indicator lines where a filtered
    #: measure's bound lands on the axis that plots it. Empty when no
    #: filter is active or the filtered measure isn't a plotted axis.
    filter_lines: list[dict[str, Any]] = field(default_factory=list)
    #: Categorical colour axis (``build_frontier_scatter``'s ``cat_measure``):
    #: the flag key (``None`` when off or no plottable point carries a
    #: value), its label, and the legend ``{"value","color","count"}``
    #: rows over the plotted points.
    cat_key: str | None = None
    cat_label: str = ""
    cat_legend: list[dict[str, Any]] = field(default_factory=list)


def _svg_path(px: Any, py: Any, *, close: bool) -> str:
    """One SVG subpath (``M … L … [Z]``) over parallel pixel-coordinate
    sequences, vertices rounded to 0.1 px to keep the payload small."""
    verts = " L ".join(f"{x:.1f} {y:.1f}" for x, y in zip(px, py, strict=True))
    return f"M {verts} Z" if close else f"M {verts}"


def _idw_field(
    pts: Sequence[tuple[float, float, float]],
    grid_x: Any,
    grid_y: Any,
    *,
    x_range: float,
    y_range: float,
) -> Any:
    """Inverse-distance-weighted z over ``(grid_x, grid_y)`` coordinate
    arrays (power :data:`_CONTOUR_IDW_POWER`; distances normalised per axis
    so a wide-range x doesn't drown y). Split from :func:`_contour_underlay`
    so the interpolation itself is pinned by exact-value unit tests — the
    contoured output alone can't distinguish a mirrored/mis-weighted field
    from a correct one (mutation-pass finding on the original ship)."""
    import numpy as np

    xs = np.array([p[0] for p in pts], dtype=float)
    ys = np.array([p[1] for p in pts], dtype=float)
    zs = np.array([p[2] for p in pts], dtype=float)
    dx = (np.asarray(grid_x)[..., None] - xs) / x_range
    dy = (np.asarray(grid_y)[..., None] - ys) / y_range
    d2 = np.maximum(dx * dx + dy * dy, 1e-12)
    w = d2 ** (-_CONTOUR_IDW_POWER / 2.0)
    return (w * zs).sum(axis=-1) / w.sum(axis=-1)


def _contour_underlay(
    pts: Sequence[tuple[float, float, float]],
    *,
    x_lo: float,
    x_hi: float,
    y_lo: float,
    y_hi: float,
    z_min: float,
    z_max: float,
    to_px: Callable[[Any, Any], tuple[Any, Any]],
) -> tuple[list[dict[str, str]], list[str]]:
    """``(bands, lines)`` — an optunacy-style filled-contour underlay for the
    Pareto scatter, or ``([], [])`` when the field can't be built honestly.

    ``pts`` are **trusted** data-space ``(x, y, z)`` triples (caller
    excludes any point whose plotted or z measure is an untrusted
    provisional backfill — mustn't warp the field even where its marker is
    drawn). The z field is inverse-distance-weighted (power
    :data:`_CONTOUR_IDW_POWER`, per-axis normalised distances) onto a
    :data:`_CONTOUR_GRID_NX`×:data:`_CONTOUR_GRID_NY` grid over the padded
    axis range, contoured by ``contourpy`` (matplotlib's engine, lazily
    imported so this module stays matplotlib-free at import time). Levels
    use the same 1/2/5 nice-step ladder as axis ticks; band fills sample
    :func:`viridis_color` at each band's midpoint over the SAME z
    normalisation the markers use, so background/markers/colorbar share one
    scale. Degenerate inputs (fewer than :data:`_CONTOUR_MIN_POINTS`
    points, a flat z span, or a collapsed axis) return ``([], [])`` rather
    than a fabricated field.

    ``to_px`` maps data-space coordinate arrays to pixel space (the
    caller's vectorised ``_cx``/``_cy`` projection).
    """
    if len(pts) < _CONTOUR_MIN_POINTS:
        return [], []
    z_span = z_max - z_min
    x_range = x_hi - x_lo
    y_range = y_hi - y_lo
    if z_span <= 0 or x_range <= 0 or y_range <= 0:
        return [], []
    try:
        import numpy as np
        from contourpy import FillType, LineType, contour_generator
    except ImportError:  # pragma: no cover — contourpy rides with matplotlib
        return [], []

    gx = np.linspace(x_lo, x_hi, _CONTOUR_GRID_NX)
    gy = np.linspace(y_lo, y_hi, _CONTOUR_GRID_NY)
    grid_x, grid_y = np.meshgrid(gx, gy)
    grid_z = _idw_field(pts, grid_x, grid_y, x_range=x_range, y_range=y_range)

    levels = [
        t
        for t in _nice_ticks(z_min, z_max, target=_CONTOUR_LEVEL_TARGET)
        if z_min < t < z_max
    ]
    # Band edges span the interpolated field's own range (IDW stays inside
    # [z_min, z_max], but clamp anyway so every cell lands in some band).
    edges = [min(z_min, float(grid_z.min())), *levels, max(z_max, float(grid_z.max()))]

    gen = contour_generator(
        x=grid_x,
        y=grid_y,
        z=grid_z,
        fill_type=FillType.OuterOffset,
        line_type=LineType.Separate,
    )
    bands: list[dict[str, str]] = []
    for lower, upper in pairwise(edges):
        if upper <= lower:
            continue
        # `filled`/`lines` return type is a union over every fill/line mode;
        # the generator above is pinned to OuterOffset/Separate — cast to
        # that shape rather than re-narrowing per element.
        points_list, offsets_list = cast(
            "tuple[list[Any], list[Any]]", gen.filled(lower, upper)
        )
        subpaths: list[str] = []
        for poly, offsets in zip(points_list, offsets_list, strict=True):
            px, py = to_px(poly[:, 0], poly[:, 1])
            for j in range(len(offsets) - 1):
                ring = slice(offsets[j], offsets[j + 1])
                subpaths.append(_svg_path(px[ring], py[ring], close=True))
        if subpaths:
            mid = (lower + upper) / 2.0
            color = viridis_color((mid - z_min) / z_span)
            bands.append({"path": " ".join(subpaths), "color": color})
    lines: list[str] = []
    for level in levels:
        for seg in cast("list[Any]", gen.lines(level)):
            px, py = to_px(seg[:, 0], seg[:, 1])
            lines.append(_svg_path(px, py, close=False))
    return bands, lines


def _rate_value(measures: dict[str, float]) -> float | None:
    """``atom_cost - log_tof`` (log10 $ per unit TOF) as the raw number when
    both measures are present, else ``None`` (never a fabricated partial)."""
    ac = measures.get("atom_cost")
    lt = measures.get("log_tof")
    if isinstance(ac, bool) or not isinstance(ac, (int, float)):
        return None
    if isinstance(lt, bool) or not isinstance(lt, (int, float)):
        return None
    return float(ac) - float(lt)


def _rate_readout(measures: dict[str, float]) -> str | None:
    """``atom_cost - log_tof`` (log10 $ per unit TOF) when both measures are
    present, else ``None`` (never a fabricated partial). Read as: 100x more
    active (higher log_tof) buys 100x less catalyst mass for the same
    dollar spend — the single number that answers "is dear-but-active worth
    it". The formatted read of :func:`_rate_value`; the leaderboard's
    ``$/rate`` column carries the raw value instead (the table lens
    aggregates it), and :func:`build_frontier_scatter` puts this string in
    the hover tooltip."""
    v = _rate_value(measures)
    return None if v is None else f"{v:g}"


def _raw_measure(v: Any) -> float | None:
    """A measure as the stored float — never a display rounding: the table
    lens filters, sorts and aggregates the cell values themselves
    (gr592637 review). ``None`` when unmeasured."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _extra_objective_measures(
    measures: dict[str, float],
    objectives: Sequence[tuple[str, str]],
    plotted: tuple[str, str],
) -> list[dict[str, str]]:
    """The candidate's value for every declared objective OTHER than the
    two currently plotted — ``{"key", "label", "value"}`` per entry, in
    declared order, skipping any objective this candidate has no value
    for (never a fabricated ``"—"`` — the tooltip just omits it)."""
    out: list[dict[str, str]] = []
    for key, _sense in objectives:
        if key in plotted:
            continue
        v = measures.get(key)
        if isinstance(v, (int, float)):
            out.append({"key": key, "label": axis_label_for(key), "value": f"{v:g}"})
    return out


def _filter_reasons(
    measures: dict[str, float],
    barrier_max: float | None,
    log_tof_min: float | None,
    flags: dict[str, Any] | None = None,
    cat_filter: tuple[str, str] | None = None,
) -> list[str]:
    """Which active visual-filter bounds ``measures`` violates (gr636179).

    The same pair the pathway explorer's "Visual filters" box cuts on —
    ``barrier_max`` flags a step-barrier above the eV threshold,
    ``log_tof_min`` flags a turnover below the floor — applied to the
    quest's Pareto scatter. Explorer-parity rule: a MISSING filtered
    measure keeps the point visible (the explorer leaves unknown-barrier
    and no-rate steps drawn); the filter cuts on a real value, never on
    an absence.
    """
    out: list[str] = []
    b = measures.get("barrier")
    if barrier_max is not None and isinstance(b, (int, float)) and b > barrier_max:
        out.append(f"barrier {b:g} eV > {barrier_max:g} eV")
    t = measures.get("log_tof")
    if log_tof_min is not None and isinstance(t, (int, float)) and t < log_tof_min:
        out.append(f"log₁₀ TOF {t:g} < {log_tof_min:g}")
    if cat_filter is not None:
        key, want = cat_filter
        have = _cat_value(flags or {}, key)
        # a candidate with no value for the key stays visible (same
        # absence rule as the numeric bounds)
        if have is not None and have != want:
            out.append(f"{axis_label_for(key)} {have} ≠ {want}")
    return out


def _measure_indicators(
    measures: dict[str, float], shown: set[str]
) -> list[dict[str, str]]:
    """The candidate's barrier/log₁₀-TOF values for the hover card when not
    already displayed (a plotted axis, the colour axis, or a declared
    objective's ``extra_measures`` line) — the same quantities the visual
    filters cut on, shown as per-point indicators (gr636179)."""
    out: list[dict[str, str]] = []
    for key in ("barrier", "log_tof"):
        if key in shown:
            continue
        v = measures.get(key)
        if isinstance(v, (int, float)):
            out.append({"key": key, "label": axis_label_for(key), "value": f"{v:g}"})
    return out


def _format_param_value(v: Any) -> str:
    """A param's display string for the hover-tooltip param list — ``%.4g``
    for a real number (never a fabricated precision), ``str()`` for
    everything else (a bool stays ``True``/``False``, not ``1``/``0``)."""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        return f"{v:.4g}"
    return str(v)


def _param_rows(params: dict[str, Any]) -> list[dict[str, str]]:
    """``[{"key", "value"}, ...]`` over ``params`` in dict order — the
    candidate's point in quest param space, surfaced in the hover tooltip
    (optunacy-style rich card: identity, coordinates, parameters, other
    objectives). Empty when the candidate carries no ``params``."""
    return [{"key": k, "value": _format_param_value(v)} for k, v in params.items()]


def _union_viewport(
    lo: float,
    hi: float,
    viewport: dict[str, tuple[float, float]] | None,
    measure: str,
) -> tuple[float, float]:
    """``[lo, hi]`` unioned with ``viewport[measure]`` when present + well-
    formed, else ``(lo, hi)`` unchanged — see :func:`build_frontier_scatter`'s
    ``viewport`` param."""
    if not viewport:
        return lo, hi
    entry = viewport.get(measure)
    if not isinstance(entry, (tuple, list)) or len(entry) != 2:
        return lo, hi
    try:
        vlo, vhi = float(entry[0]), float(entry[1])
    except (TypeError, ValueError):
        return lo, hi
    if not (math.isfinite(vlo) and math.isfinite(vhi)) or vlo > vhi:
        return lo, hi
    return min(lo, vlo), max(hi, vhi)


def build_frontier_scatter(
    candidates: Sequence[Candidate],
    *,
    provisional: Sequence[ProvisionalCandidate] = (),
    x_measure: str = PARETO_X_MEASURE,
    y_measure: str = PARETO_Y_MEASURE,
    x_label: str = PARETO_X_LABEL,
    y_label: str = PARETO_Y_LABEL,
    open_url_for: Callable[[Candidate], str] | None = None,
    frontier_ref_ids: frozenset[int] | set[int] | None = None,
    width: float = _SVG_WIDTH,
    height: float = _SVG_HEIGHT,
    pad: float = _SVG_PAD,
    viewport: dict[str, tuple[float, float]] | None = None,
    objectives: Sequence[tuple[str, str]] = (),
    z_measure: str | None = None,
    z_label: str = "",
    contour: bool = True,
    barrier_max: float | None = None,
    log_tof_min: float | None = None,
    cat_measure: str | None = None,
    cat_filter: tuple[str, str] | None = None,
) -> FrontierScatter | None:
    """Extract + scale an (x, y) scatter over ``candidates``, or ``None``.

    Pure geometry: no store, no Jinja. A candidate is plottable only when
    *both* axis measures are present (mirrors ``_dominates``'s "missing a
    measure ⇒ not comparable" rule); fewer than :data:`_SCATTER_MIN_POINTS`
    plottable candidates (confirmed + provisional) returns ``None`` (caller
    falls back to the text-only frontier). An all-equal axis substitutes a
    span of ``1.0`` (guards viewBox divide-by-zero) — points plot along a
    flat line.

    ``provisional`` (default empty) plots :class:`ProvisionalCandidate`'s
    merged (trusted + recovered-untrusted) values alongside confirmed
    points on the SAME axis range, stamped ``band='provisional'`` (vs.
    ``'confirmed'``) plus ``untrusted``/``on_frontier`` so the template
    renders them distinct (hollow/dashed, frontier star) in one geometry
    pass.

    ``frontier_ref_ids`` (optional) stamps ``on_frontier`` on confirmed
    points too — the marker grammar (shape=frontier membership,
    fill=trust, colour=band) then covers both bands with one vocabulary.

    ``viewport`` (optional, ``{measure: (lo, hi)}`` from
    ``quest.meta.frontier_viewport``) unions the data-derived range with
    the stored one for a named axis (:func:`_union_viewport`), so the axis
    doesn't re-scale tick-to-tick inside a range a human already widened. A
    malformed entry (not a 2-tuple, non-numeric, ``lo > hi``) leaves the
    data-derived range untouched.

    ``objectives`` (optional, the quest's full objective vector) stamps
    each point's ``extra_measures`` (other declared objectives it has a
    value for) plus a ``rate_readout`` ($/rate, :func:`_rate_readout`,
    ``None`` if not computable) for the hover tooltip. Default empty: no
    extra fields.

    ``z_measure``/``z_label`` (optional, the quest hub's ``?fz=`` picker)
    add a colour-mapped third dimension: any plottable point with a numeric
    ``z_measure`` value gets ``point["z"]`` + ``point["color"]``
    (:func:`viridis_color`, normalised over the same min/max as the axes,
    degenerate span → ``1.0``); a point without one gets neither key.
    ``FrontierScatter.z_key`` stays ``None`` (z-coloring fully opt-in) if no
    plottable point carries a value.

    ``contour`` (default on, meaningful only with z-coloring) adds the
    filled-contour underlay (:func:`_contour_underlay`: IDW-interpolated z
    field, Viridis bands + iso-lines on the markers' own z scale) —
    interpolated from TRUSTED points only (an untrusted-backfill
    provisional point still gets its dashed marker but must not warp the
    field). Too few trusted inputs, a flat z span, or ``contour=False`` ⇒
    ``contour_bands``/``contour_lines`` stay empty.

    ``barrier_max``/``log_tof_min`` (optional, the quest hub's ``?fbar=`` /
    ``?ftof=`` visual filters — the same barrier-threshold/turnover-floor
    pair the pathway explorer's "Visual filters" box uses, gr636179) mark
    each point violating a bound with ``filtered=True`` +
    ``filter_reasons``; the template dims such points rather than hiding
    them, and a candidate missing the filtered measure stays visible
    (:func:`_filter_reasons`, explorer-parity). Each point also carries
    ``indicators`` — its barrier/log₁₀-TOF values when they aren't
    already displayed on an axis or as a declared objective
    (:func:`_measure_indicators`) — and a bound whose measure is itself a
    plotted axis lands in ``filter_lines`` as a dashed guide.

    ``cat_measure`` (a :data:`CATEGORICAL_KEYS` key, the quest hub's
    ``?fz=``) colours points by that flag's value from a discrete palette
    (``FrontierScatter.cat_legend`` lists value/colour/count; a point
    without a value keeps the default marker); it takes the place of
    ``z_measure``, which is ignored when both are given. ``cat_filter``
    (``(key, value)``, the ``?fcat=`` control) dims points whose value for
    the key differs — composing with ``barrier_max``/``log_tof_min`` in one
    ``filter_reasons`` list; a point missing the key stays visible.
    """
    if x_measure in CATEGORICAL_KEYS or y_measure in CATEGORICAL_KEYS:
        return None  # categorical measures never reach x or y
    plottable = [
        c
        for c in candidates
        if c.measures.get(x_measure) is not None
        and c.measures.get(y_measure) is not None
    ]
    plottable_provisional = [
        pc
        for pc in provisional
        if pc.measures.get(x_measure) is not None
        and pc.measures.get(y_measure) is not None
    ]
    if len(plottable) + len(plottable_provisional) < _SCATTER_MIN_POINTS:
        return None

    xs = [c.measures[x_measure] for c in plottable] + [
        pc.measures[x_measure] for pc in plottable_provisional
    ]
    ys = [c.measures[y_measure] for c in plottable] + [
        pc.measures[y_measure] for pc in plottable_provisional
    ]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)

    x_span = (x_max - x_min) or 1.0
    y_span = (y_max - y_min) or 1.0
    x_lo = x_min - x_span * _RANGE_PAD_FRACTION
    x_hi = x_max + x_span * _RANGE_PAD_FRACTION
    y_lo = y_min - y_span * _RANGE_PAD_FRACTION
    y_hi = y_max + y_span * _RANGE_PAD_FRACTION
    x_lo, x_hi = _union_viewport(x_lo, x_hi, viewport, x_measure)
    y_lo, y_hi = _union_viewport(y_lo, y_hi, viewport, y_measure)
    x_range = (x_hi - x_lo) or 1.0
    y_range = (y_hi - y_lo) or 1.0

    plot_w = width - 2 * pad
    plot_h = height - 2 * pad

    def _cx(v: float) -> float:
        return pad + (v - x_lo) / x_range * plot_w

    def _cy(v: float) -> float:
        # SVG y grows downward; flip so the higher value plots higher up.
        return pad + (1.0 - (v - y_lo) / y_range) * plot_h

    # z-axis (color) — collected over the SAME plottable pool as x/y, keyed
    # by ref_id so the point-building loops below can stamp a value/color
    # without a second measures lookup. See the docstring's z_measure note.
    if cat_measure not in CATEGORICAL_KEYS:
        cat_measure = None
    if cat_measure:
        z_measure = None
    z_values: dict[int, float] = {}
    if z_measure:
        for c in plottable:
            zv = c.measures.get(z_measure)
            if isinstance(zv, (int, float)):
                z_values[c.ref_id] = float(zv)
        for pc in plottable_provisional:
            zv = pc.measures.get(z_measure)
            if isinstance(zv, (int, float)):
                z_values[pc.candidate.ref_id] = float(zv)
    z_key: str | None = None
    z_min: float | None = None
    z_max: float | None = None
    z_stops: list[str] = []
    z_span = 1.0
    if z_measure and z_values:
        z_key = z_measure
        z_min = min(z_values.values())
        z_max = max(z_values.values())
        z_span = (z_max - z_min) or 1.0
        z_stops = list(_VIRIDIS_STOPS)

    # Contour underlay — trusted (x, y, z) triples only (see docstring), on
    # the SAME z_min/z_max normalisation the marker colors above use.
    contour_bands: list[dict[str, str]] = []
    contour_lines: list[str] = []
    if contour and z_measure and z_key and z_min is not None and z_max is not None:
        contour_pts: list[tuple[float, float, float]] = []
        for c in plottable:
            zv = c.measures.get(z_measure)
            if isinstance(zv, (int, float)):
                contour_pts.append(
                    (c.measures[x_measure], c.measures[y_measure], float(zv))
                )
        for pc in plottable_provisional:
            zv = pc.measures.get(z_measure)
            if isinstance(zv, (int, float)) and not (
                {x_measure, y_measure, z_measure} & pc.untrusted_keys
            ):
                contour_pts.append(
                    (pc.measures[x_measure], pc.measures[y_measure], float(zv))
                )

        def _to_px(vx: Any, vy: Any) -> tuple[Any, Any]:
            return (
                pad + (vx - x_lo) / x_range * plot_w,
                pad + (1.0 - (vy - y_lo) / y_range) * plot_h,
            )

        contour_bands, contour_lines = _contour_underlay(
            contour_pts,
            x_lo=x_lo,
            x_hi=x_hi,
            y_lo=y_lo,
            y_hi=y_hi,
            z_min=z_min,
            z_max=z_max,
            to_px=_to_px,
        )

    cat_colors: dict[str, str] = {}
    cat_counts: dict[str, int] = {}
    if cat_measure:
        pool = [c.flags for c in plottable] + [
            pc.candidate.flags for pc in plottable_provisional
        ]
        for fl in pool:
            v = _cat_value(fl, cat_measure)
            if v is not None:
                cat_counts[v] = cat_counts.get(v, 0) + 1
        for i, v in enumerate(sorted(cat_counts)):
            cat_colors[v] = _CATEGORY_PALETTE[i % len(_CATEGORY_PALETTE)]

    obj_sense = {k: s for k, s in objectives}
    x_better = better_arrow_for("x", obj_sense.get(x_measure))
    y_better = better_arrow_for("y", obj_sense.get(y_measure))

    # Visual filters (gr636179) — threshold guides drawn where a filtered
    # measure's bound lands on the axis plotting it ("them as indicators"),
    # plus the measures each point's hover card must NOT repeat because
    # they already display elsewhere on it.
    filter_lines: list[dict[str, Any]] = []
    for measure, bound, cmp_sym in (
        ("barrier", barrier_max, "≤"),
        ("log_tof", log_tof_min, "≥"),
    ):
        if bound is None:
            continue
        label = f"{axis_label_for(measure)} {cmp_sym} {bound:g}"
        if measure == x_measure and x_lo <= bound <= x_hi:
            px = round(_cx(bound), 2)
            filter_lines.append(
                {"x1": px, "x2": px, "y1": pad, "y2": height - pad, "label": label}
            )
        if measure == y_measure and y_lo <= bound <= y_hi:
            py = round(_cy(bound), 2)
            filter_lines.append(
                {"x1": pad, "x2": width - pad, "y1": py, "y2": py, "label": label}
            )
    shown_keys = {x_measure, y_measure} | {k for k, _ in objectives}
    if z_measure:
        shown_keys.add(z_measure)

    plotted = (x_measure, y_measure)
    points: list[dict[str, Any]] = []
    for c in plottable:
        x = c.measures[x_measure]
        y = c.measures[y_measure]
        filter_reasons = _filter_reasons(
            c.measures, barrier_max, log_tof_min, c.flags, cat_filter
        )
        point: dict[str, Any] = {
            "ref_id": c.ref_id,
            "handle": c.handle,
            "name": c.name,
            "x": x,
            "y": y,
            "converged": c.converged,
            "band": "confirmed",
            "assurance": c.flags.get("barrier_assurance"),
            "assurance_note": assurance_note(c),
            "on_frontier": bool(frontier_ref_ids and c.ref_id in frontier_ref_ids),
            "cx": round(_cx(x), 2),
            "cy": round(_cy(y), 2),
            "extra_measures": _extra_objective_measures(
                c.measures, objectives, plotted
            ),
            "indicators": _measure_indicators(c.measures, shown_keys),
            "filtered": bool(filter_reasons),
            "filter_reasons": filter_reasons,
            "rate_readout": _rate_readout(c.measures),
            "params": _param_rows(c.params),
        }
        if c.ref_id in z_values and z_min is not None:
            point["z"] = z_values[c.ref_id]
            point["color"] = viridis_color((z_values[c.ref_id] - z_min) / z_span)
        if cat_measure and (cv := _cat_value(c.flags, cat_measure)) is not None:
            point["cat"] = cv
            point["color"] = cat_colors[cv]
        if open_url_for is not None:
            point["open_url"] = open_url_for(c)
        points.append(point)

    for pc in plottable_provisional:
        c = pc.candidate
        x = pc.measures[x_measure]
        y = pc.measures[y_measure]
        filter_reasons = _filter_reasons(
            pc.measures, barrier_max, log_tof_min, c.flags, cat_filter
        )
        ppoint: dict[str, Any] = {
            "ref_id": c.ref_id,
            "handle": c.handle,
            "name": c.name,
            "x": x,
            "y": y,
            "converged": c.converged,
            "band": "provisional",
            "untrusted": x_measure in pc.untrusted_keys
            or y_measure in pc.untrusted_keys,
            "on_frontier": pc.on_frontier,
            "reasons": list(pc.reasons),
            "cx": round(_cx(x), 2),
            "cy": round(_cy(y), 2),
            "extra_measures": _extra_objective_measures(
                pc.measures, objectives, plotted
            ),
            "indicators": _measure_indicators(pc.measures, shown_keys),
            "filtered": bool(filter_reasons),
            "filter_reasons": filter_reasons,
            "rate_readout": _rate_readout(pc.measures),
            "params": _param_rows(c.params),
        }
        if c.ref_id in z_values and z_min is not None:
            ppoint["z"] = z_values[c.ref_id]
            ppoint["color"] = viridis_color((z_values[c.ref_id] - z_min) / z_span)
        if cat_measure and (cv := _cat_value(c.flags, cat_measure)) is not None:
            ppoint["cat"] = cv
            ppoint["color"] = cat_colors[cv]
        if open_url_for is not None:
            ppoint["open_url"] = open_url_for(c)
        points.append(ppoint)

    x_ticks = [
        {"value": v, "pos": round(_cx(v), 2), "label": f"{v:g}"}
        for v in _nice_ticks(x_lo, x_hi, target=_AXIS_TICK_TARGET_X)
    ]
    y_ticks = [
        {"value": v, "pos": round(_cy(v), 2), "label": f"{v:g}"}
        for v in _nice_ticks(y_lo, y_hi, target=_AXIS_TICK_TARGET_Y)
    ]

    return FrontierScatter(
        points=points,
        x_label=x_label,
        y_label=y_label,
        x_min=x_min,
        x_max=x_max,
        y_min=y_min,
        y_max=y_max,
        width=width,
        height=height,
        pad=pad,
        x_ticks=x_ticks,
        y_ticks=y_ticks,
        x_better=x_better,
        y_better=y_better,
        z_key=z_key,
        z_label=z_label if z_key else "",
        z_min=z_min,
        z_max=z_max,
        z_stops=z_stops,
        contour_bands=contour_bands,
        contour_lines=contour_lines,
        filter_lines=filter_lines,
        cat_key=cat_measure if cat_counts else None,
        cat_label=axis_label_for(cat_measure) if cat_measure and cat_counts else "",
        cat_legend=[
            {"value": v, "color": cat_colors[v], "count": cat_counts[v]}
            for v in sorted(cat_counts)
        ],
    )


def _dominates_measures(
    a: dict[str, float],
    b: dict[str, float],
    objectives: list[tuple[str, str]],
    optional: frozenset[str] = frozenset(),
) -> bool:
    """True when measures dict ``a`` Pareto-dominates ``b`` over ``objectives``.

    ``a`` dominates ``b`` iff it is no worse on every objective and strictly
    better on at least one. Missing a *required* measure on either side → not
    comparable (returns False), so a partially-measured point never dominates.
    A missing **optional** objective (:func:`_optional_objectives_for`) is
    scored as the worst possible value on that axis (``+inf`` for ``min``,
    ``-inf`` for ``max``): the candidate stays comparable, anyone with a real
    value beats it there, and two candidates both lacking it tie on it. That
    is what lets a neb-tier candidate whose selectivity the engine could not
    yet compute (``P_side`` blocked by pruned competitor barriers) converge
    on the frontier on its trusted axes — and be promoted to the verify tier
    that measures the missing one — instead of deadlocking as unevaluated.
    Shared by :func:`_dominates` (real ``Candidate.measures``) and
    :func:`_provisional_split` (a provisional candidate's merged trusted +
    recovered-untrusted view) — same rule, two measure sources.
    """
    strictly_better = False
    for key, sense in objectives:
        av = a.get(key)
        bv = b.get(key)
        if key in optional:
            worst = float("inf") if sense == "min" else float("-inf")
            av = worst if av is None else av
            bv = worst if bv is None else bv
        if av is None or bv is None:
            return False
        if sense == "min":
            if av > bv:
                return False
            if av < bv:
                strictly_better = True
        else:  # max
            if av < bv:
                return False
            if av > bv:
                strictly_better = True
    return strictly_better


def _dominates(
    a: Candidate,
    b: Candidate,
    objectives: list[tuple[str, str]],
    optional: frozenset[str] = frozenset(),
) -> bool:
    """True when ``a`` Pareto-dominates ``b`` over ``objectives`` (see
    :func:`_dominates_measures` for the rule)."""
    return _dominates_measures(a.measures, b.measures, objectives, optional)


def pareto_split(
    candidates: list[Candidate],
    objectives: list[tuple[str, str]],
    *,
    optional: frozenset[str] = frozenset(),
) -> FrontierResult:
    """Partition ``candidates`` into frontier / dominated / unevaluated.

    A candidate is *evaluated* when it converged and carries every objective
    not in ``optional``; a missing optional axis scores worst in the
    domination rule (:func:`_dominates_measures`) rather than excluding the
    candidate. Callers that want the strict all-axes split (graduation, the
    generic non-quest reuse) simply pass no ``optional``.
    """
    keys = [k for k, _ in objectives if k not in optional]
    evaluated = [
        c
        for c in candidates
        if c.converged
        and c.flags.get("barrier_assurance") != "FAIL"
        and all(c.measures.get(k) is not None for k in keys)
    ]
    unevaluated = [c for c in candidates if c not in evaluated]

    frontier: list[Candidate] = []
    dominated: list[Candidate] = []
    for c in evaluated:
        if any(
            _dominates(o, c, objectives, optional)
            for o in evaluated
            if o.ref_id != c.ref_id
        ):
            dominated.append(c)
        else:
            frontier.append(c)
    return FrontierResult(
        objectives=objectives,
        frontier=frontier,
        dominated=dominated,
        unevaluated=unevaluated,
        optional=optional,
        pass_frontier=[
            c
            for c in evaluated
            if c.flags.get("barrier_assurance") != "WARN"
            and not any(
                _dominates(o, c, objectives, optional)
                for o in evaluated
                if o.ref_id != c.ref_id and o.flags.get("barrier_assurance") != "WARN"
            )
        ],
    )


#: Default sense for the SPSO operating-window measures
#: (:mod:`precis.quest.window_objectives`) when a rubric item omits
#: ``sense`` — the generic "min" fallback would silently minimise the
#: window. ``shapley_sumsq_raw`` has no natural direction and keeps "min".
_DEFAULT_SENSE: dict[str, str] = {
    "window_area_VpH": "max",
    "window_fraction": "max",
    "her_margin_at_Uopt": "max",
    "shapley_ipr": "min",
    "ridge_churn": "min",
    "reset_window_area": "max",
    "reset_window_fraction": "max",
    "env_best_J": "max",
    "env_pareto_fraction": "max",
}

#: Window measures are optional unless the rubric item says
#: ``"optional": false``: a candidate without anchors or a 0.25.0 pathway
#: stamps them as None, and a required axis would strand it in "awaiting"
#: (the P_side deadlock class, see :func:`_optional_objectives_for`).
_DEFAULT_OPTIONAL: frozenset[str] = frozenset(
    {
        "window_area_VpH",
        "window_fraction",
        "shapley_sumsq_raw",
        "shapley_ipr",
        "ridge_churn",
        "her_margin_at_Uopt",
        "reset_window_area",
        "reset_window_fraction",
        # The env measure a producer may not have written yet (a slab
        # without env_pareto_fraction still ranks, scored worst there) —
        # same standing as the window measures above.
        "env_pareto_fraction",
    }
)


def _objectives_for(store: Store, quest_id: int) -> list[tuple[str, str]]:
    ref = store.get_ref(kind="quest", id=quest_id)
    raw = (ref.meta or {}).get("rubric_objectives") if ref else None
    out: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            sense = (
                str(item.get("sense") or _DEFAULT_SENSE.get(key, "min")).strip().lower()
            )
            if key and sense in _VALID_SENSES:
                out.append((key, sense))
    return out or list(DEFAULT_OBJECTIVES)


def _optional_objectives_for(store: Store, quest_id: int) -> frozenset[str]:
    """Keys of the quest's ``rubric_objectives`` items flagged
    ``"optional": true`` — axes a candidate may lack and still be evaluated
    (scored worst there, see :func:`_dominates_measures`). Human-set rubric
    data like the objectives themselves. The canonical use is ``P_side``: the
    screening/neb tiers cannot always compute a branch fraction (competitor
    barriers pruned by best_first, single-seed estimates), and only the
    verify tier fills it in — which :func:`precis.quest.compute.promote_tiers`
    dispatches for trusted-barrier candidates. Without this flag a quest
    ranking on ``P_side`` never converges a single point and the ladder
    deadlocks (qu164903, 2026-09-16).
    """
    ref = store.get_ref(kind="quest", id=quest_id)
    raw = (ref.meta or {}).get("rubric_objectives") if ref else None
    out: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            flag = item.get("optional")
            if flag is None:
                flag = key in _DEFAULT_OPTIONAL
            if key and flag:
                out.add(key)
    return frozenset(out)


def _rubric_composite_for(store: Store, quest_id: int) -> dict[str, Any] | None:
    """The quest's declared composite objective, or ``None`` (feature off).

    ``meta.rubric_composite = {"key": "<name>", "weights": {"<measure>":
    <float>, ...}}`` — a **human-set rubric field** (decided: "the agent may not tune its
    own objective"). Written only by :func:`precis.quest.catalyst_seed.
    seed_catalyst_quest` at seed time; no quest-tick or LLM code path writes
    or modifies it (verified: the tick's only quest-meta writes are
    ``ticks_since_experiment`` and the weave-body marker — neither touches
    this key). Malformed/empty shapes (no ``key``, no usable numeric
    weights) are treated as absent rather than raising, matching
    :func:`_objectives_for`'s defensive parse.
    """
    ref = store.get_ref(kind="quest", id=quest_id)
    raw = (ref.meta or {}).get("rubric_composite") if ref else None
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("key") or "").strip()
    raw_weights = raw.get("weights")
    if not key or not isinstance(raw_weights, dict):
        return None
    weights = {k: v for k, v in ((k, _numeric(v)) for k, v in raw_weights.items())}
    weights = {k: v for k, v in weights.items() if v is not None}
    if not weights:
        return None
    return {"key": key, "weights": weights}


def _apply_rubric_composite(
    candidates: Sequence[Candidate], composite: dict[str, Any] | None
) -> None:
    """Stamp the quest's declared composite measure onto each candidate that
    has EVERY weighted component — in place, mutating ``Candidate.measures``
    (a plain dict field on an otherwise frozen dataclass) so the composite is
    referenceable from ``rubric_objectives`` like any other measure.

    A candidate missing any one component gets no partial sum and no
    fabricated value — it simply has no ``key`` measure, so it ranks
    ``unevaluated`` on any objective that names it, exactly like a missing
    measure today (:func:`pareto_split`'s existing "missing a declared
    objective" path).
    """
    if not composite:
        return
    key = composite["key"]
    weights: dict[str, float] = composite["weights"]
    for c in candidates:
        total = 0.0
        for mkey, w in weights.items():
            v = c.measures.get(mkey)
            if v is None:
                break
            total += w * v
        else:
            c.measures[key] = total


#: struct_runs columns that are bookkeeping, not measures — never rank on these
#: (``converged`` is a bool and ``status``/``fidelity``/``model``/``created_at``
#: are non-numeric, so ``_numeric`` already filters them; these are the numeric
#: ones we must exclude by name).
_RUN_NON_MEASURE: frozenset[str] = frozenset({"id", "ref_id", "on_version"})

#: structure.meta bookkeeping keys that are never a ranking measure —
#: ``version``/``label_hi`` are ``structure_save``'s own housekeeping and
#: ``quest_harvested_upto``/``quest_autocatpath_harvested_upto`` are the
#: idempotency bookmarks ``harvest_measures`` (compute.py) stamps onto the
#: candidate. ``label_hi``/``lattice``/``pbc`` are non-numeric already
#: (``_numeric`` filters them), so only the numeric ones need listing here.
#: ``barrier_neb_failed``/``barrier_desorbed``/``barrier_wrong_site`` are the
#: pathway-quality warning counts harvest_measures also stamps (``barrier_trusted``/
#: ``barrier_low_confidence`` are bools, already excluded by ``_numeric``) —
#: diagnostics for :func:`leaderboard`'s quality flag, never a rank measure.
#: ``adsorption_barrier`` is the tether's reseat barrier: a trust/annotation
#: signal (activated-adsorption sniff), likewise not a Pareto objective.
#: ``barrier_screen`` is the tier-ladder's superseded (parked/neb-tier)
#: barrier once a higher-fidelity (verify/coadsorbed-tier) one lands
#: (:func:`precis.quest.compute._canonicalize_barrier`) — calibration data
#: (the screen→verify delta), never a ranking axis.
_META_NON_MEASURE: frozenset[str] = frozenset(
    {
        "version",
        "quest_harvested_upto",
        "quest_autocatpath_harvested_upto",
        # correction-policy issues the harvest stamped (list of strings):
        # provenance prose for :func:`_provisional_reasons`, not a measure.
        "correction_policy_issues",
        # struct_neb lane (neb-structure-builder slice 4): the idempotency
        # bookmark and the harvested run's provenance id — both numeric,
        # both bookkeeping, never a rank measure.
        "quest_neb_harvested_upto",
        "neb_run_id",
        # ``neb_edge_fs_ref_id`` names the selected edge (a ref id —
        # numeric, would otherwise rank as a measure, same reason
        # ``bare_twin_ref`` is listed); ``barrier_independent_seeds`` is
        # the pooled-seed count both lanes stamp — bookkeeping, not a
        # Pareto axis.
        "neb_edge_fs_ref_id",
        # ``barrier_pathway_ref_id`` names the pathway the kept barrier was
        # harvested from (:func:`precis.quest.compute._kept_barrier_basis`)
        # — a ref id, so numeric and otherwise a bogus rank measure.
        "barrier_pathway_ref_id",
        "barrier_independent_seeds",
        "barrier_neb_failed",
        "barrier_desorbed",
        "barrier_wrong_site",
        "adsorption_barrier",
        "barrier_screen",
        # categorical kinetics context (strings; flags, not measures) —
        # bep_flux_share and q_over_k stay OUT of this set: plottable
        "mari",
        "poisoned",
        "surface_holders",
        "kinetics_method",
        # Bulk Pourbaix stamps (quest.pourbaix.harvest_pourbaix_candidate)
        # feed the ruled-out:pourbaix-dissolved gate, never Pareto axes.
        "pourbaix_verdict",
        "pourbaix_worst_in_window",
        "pourbaix_dG_eV_atom",
        "pourbaix_domain",
        "pourbaix_dissolved_everywhere",
        "pourbaix_verdict_source",
        "pourbaix_basis",
        "pourbaix_job_id",
        # dicts stamped at harvest (:func:`precis.quest.compute._network_basis`
        # / ``_network_basis_by_key``) — already dropped by ``_numeric``;
        # listed for clarity. Ride as flags
        # (:func:`apply_network_demotion`), never measures.
        "network_basis",
        "network_basis_by_key",
        # The append-only audit list ``put(kind='structure', mode='trust')``
        # stamps per trust-stamp correction (gr592893) — a list of dicts,
        # already dropped by ``_numeric``; listed for clarity.
        "trust_stamp_log",
        # substrate-variant provenance (me692729):
        # the bare candidate this one was derived from (a ref id — numeric,
        # so it would otherwise rank as a measure) and the substrate level
        # dict ({phase, x, a, U_step}).
        "bare_twin_ref",
        "substrate_level",
        # window-objectives diagnostics (quest.window_objectives, SPSO
        # slice 6): a name, a notes list and a {termination, trust,
        # footing} dict — all non-numeric already, listed for clarity;
        # they ride as flags, never measures.
        "bottleneck_rung",
        "window_notes",
        "validity_region_at_point",
        # surface-anchor harvest (quest.surface_anchors): a job id (numeric,
        # would otherwise rank as a measure), a hash, and dict/list stamps.
        "anchors_job_id",
        "anchor_key",
        "anchors_footing",
        "resting_termination_at_point",
        "needs_anchor_top",
        "theta0_check",
        "theta0_note",
        # The window-measures input fingerprint (window_objectives) — a
        # hash string, already dropped by ``_numeric``.
        "window_measures_input",
        # Slab-environment-optimizer stamps (quest.environment_stamps):
        # dicts/lists of evaluated points and cart intents — all
        # non-numeric already, listed for clarity; they ride as flags /
        # display context, never measures. The MEASURES beside them
        # (env_best_J, env_pareto_fraction) are numeric and rank.
        "env_best",
        "env_pareto",
        "env_next",
    }
)


def _numeric(v: Any) -> float | None:
    """A measure value, or None. ``bool`` is an ``int`` subclass but never a measure."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _run_computed_a_descriptor(run: Mapping[str, Any]) -> bool:
    """Did an ``electronic_analysis`` run row compute at least one
    descriptor? The same ``status == 'computed'`` envelope rule as the
    job's ``_descriptor_present`` and the view's verdict — a converged
    run whose families all came back ``unavailable`` is not evidence."""
    params = run.get("params") or {}
    desc = params.get("descriptors") or {}
    for key in ("bader", "dband", "pdos", "cohp"):
        block = desc.get(key)
        if not isinstance(block, dict):
            continue
        if block.get("status") == "computed" or any(
            isinstance(v, dict) and v.get("status") == "computed"
            for v in block.values()
        ):
            return True
    return False


def _candidate_from_structure(
    store: Store, s: Any, *, runs: list[Any] | None = None
) -> Candidate:
    """Build a :class:`Candidate` from a structure ref + its measures.

    Measures are gathered **generically** (not a fixed column list) so the
    frontier can rank on any named objective a quest declares (barrier,
    formation-energy, selectivity, …). Two sources:

    1. every numeric field of the best converged ``struct_runs`` row — today
       ``energy``/``max_force``/``max_disp``/``n_steps``, plus any future run
       scalar, no code change here;
    2. every numeric top-level key of ``structure.meta`` — the escape hatch a
       synthesis/harvest pass stamps computed measures onto. This is how the
       reaction **barrier** reaches the frontier: a autocatpath run over the
       candidate is harvested onto the candidate's own ``meta``, so the
       frontier reads a plain scalar — no autocatpath import, no graph
       recompute. Fill-only: never clobbers a real relax measure of the
       same name.

    ``meta.params`` (the candidate's point in the quest param space, §7.8) rides
    along for a later optimizer advisor; it is not a measure.

    ``runs`` lets a quest-wide caller pass the structure's
    :meth:`~precis.store.Store.structure_runs` rows fetched in one batch
    (:meth:`~precis.store.Store.structure_runs_many`) instead of one query
    per candidate (gr488208).
    """
    from precis.utils import handle_registry

    # Existing harvested rows predate assurance stamps. Replay only the
    # barrier's named source, never the latest (possibly barrierless) run.
    meta = getattr(s, "meta", None) or {}
    source = meta.get("barrier_pathway_ref_id")
    if (
        "barrier_assurance" not in meta
        and meta.get("barrier_seed_blocker") in ("seeds:1-independent", "engine:stale")
        and isinstance(source, int)
        and not isinstance(source, bool)
    ):
        from precis.quest.compute import _stamp_barrier_assurance

        try:
            pathway = store.fetch_refs_by_ids({source}).get(source)
            if pathway is not None and pathway.kind == "pathway":
                meta = dict(meta)
                _stamp_barrier_assurance(pathway.meta or {}, meta)
        except Exception:
            log.warning("assurance source unavailable for %s", s.id, exc_info=True)
    handle = handle_registry.try_format("structure", s.id) or f"structure:{s.id}"
    name = (s.title or "").splitlines()[0] if s.title else handle
    if runs is None:
        runs = store.structure_runs(s.id)
    # Best = the most recent converged run THAT CARRIES AN ENERGY
    # (structure_runs is newest-first). A rung-0 ``clean``/``geo`` pass —
    # recorded by every structure put/edit, no calculator, energy None — is
    # not a measurement: picking it here dropped the candidate's ``energy``
    # measure (and hence the candidate off the frontier) the moment a
    # site-symbolic edit landed after its ML relax (gr343666).
    best = next(
        (r for r in runs if r.get("converged") and r.get("energy") is not None),
        None,
    )
    converged = best is not None

    measures: dict[str, float] = {}
    if best is not None:
        for k, v in best.items():
            if k in _RUN_NON_MEASURE:
                continue
            fv = _numeric(v)
            if fv is not None:
                measures[k] = fv

    for k, v in meta.items():
        if k == "params" or k in _META_NON_MEASURE:
            continue
        # A directly-stamped untrusted-value stash (e.g. `log_tof_
        # untrusted_value`, kinetics contract) is flag-only display context
        # (see below), never a literal measure of its own — excluded here
        # so it doesn't ALSO land in `measures` under its raw stash name.
        if isinstance(k, str) and k.endswith(_UNTRUSTED_VALUE_SUFFIX):
            continue
        fv = _numeric(v)
        if fv is not None:
            measures.setdefault(k, fv)  # runs win on collision

    raw_params = meta.get("params")
    params = dict(raw_params) if isinstance(raw_params, dict) else {}
    # A struct_search-minted candidate (global structure search slice 1,
    # `structure/search.py`) carries
    # `meta.search` (algo/model/budget_used/iteration/rank/...) rather than
    # `meta.params` — surfaced here as a synthetic `origin` param row so the
    # rendered params table (`_param_rows`) distinguishes it from the
    # default LLM-proposal origin (no `origin` key at all), without adding a
    # dedicated column this generic table doesn't otherwise have. Fill-only,
    # same convention as the rest of this function: never overwrites an
    # explicit `origin` the proposer itself stamped into `meta.params`.
    search_meta = meta.get("search")
    if (
        isinstance(search_meta, dict)
        and "origin" not in params
        and search_meta.get("algo")
        and search_meta.get("rank") is not None
    ):
        params["origin"] = f"search:{search_meta['algo']}#{search_meta['rank']}"

    flags: dict[str, Any] = {}
    # gr592999: does this candidate carry orbital-level descriptors *on
    # the current geometry*? The ``electronic_analysis`` job's write-back
    # is the versioned ``last_electronic`` stamp — ``present`` requires a
    # run on THIS version that actually computed a descriptor (a
    # converged-but-all-unavailable run, or one describing a superseded
    # geometry, is absent — never assumed present). An electronic run
    # row that computed at least one descriptor on the current version
    # is direct evidence too (covers a stamp write lost to a version
    # race). A flag, not a measure — it must never rank.
    _el_version = int(meta.get("version") or 0)
    _last_el = meta.get("last_electronic")
    flags["mechanism_evidence"] = (
        "present"
        if (
            isinstance(_last_el, dict)
            and _last_el.get("run_id") is not None
            and bool(_last_el.get("present"))
            and int(_last_el.get("on_version") or -1) == _el_version
        )
        or any(
            r.get("fidelity") == "electronic"
            and r.get("converged")
            and int(r.get("on_version") or -1) == _el_version
            and (r.get("charges") or _run_computed_a_descriptor(r))
            for r in runs
        )
        else "absent"
    )
    # gr709908: a cheap-tier Hopfield–McMillan Tc estimate (structure
    # put mode='tc' → meta['last_tc']) is mechanism evidence too — it is
    # what turns an energy-only row into a λ/Tc one for the quest's
    # mechanism-rubric leg. Same versioned-stamp contract as
    # last_electronic: a stamp describing superseded geometry claims
    # nothing. The λ/ω_log/Tc numbers DO ride as measures — ranking on
    # them is the point (they are not in _META_NON_MEASURE: they live
    # inside the last_tc dict, and are copied out here only while
    # current). The verdict rides as the tc_verdict flag for the tick's
    # '· tc: <verdict>' trailer — a flag, never a rank measure.
    _last_tc = meta.get("last_tc")
    if (
        isinstance(_last_tc, dict)
        and int(_last_tc.get("on_version") or -1) == _el_version
        and _last_tc.get("lambda_ep") is not None
    ):
        flags["mechanism_evidence"] = "present"
        flags["tc_verdict"] = _last_tc.get("verdict")
        for _mk in ("lambda_ep", "omega_log_k", "tc_k"):
            _mv = _numeric(_last_tc.get(_mk))
            if _mv is not None:
                measures.setdefault(_mk, _mv)
    if "barrier_trusted" in meta:
        flags["barrier_trusted"] = bool(meta.get("barrier_trusted"))
    for key in (
        "barrier_assurance",
        "barrier_assurance_reasons",
        "barrier_absurd",
        "barrier_twin_disagreement",
    ):
        if key in meta:
            flags[key] = meta[key]
    from precis.utils import trust_gate as _trust_gate

    _absurd_ev = _trust_gate.thresholds_from([], None).absurd_ev
    if any(abs(measures[k]) > _absurd_ev for k in ("barrier", "span") if k in measures):
        # gr356741: a row that predates `compute._flag_absurd_barrier` ever
        # running carries no `barrier_trusted` key at all — apply the SAME
        # magnitude ceiling here, at read time (the compiled bound or the
        # ruling override, gr593140), so a preguard-era physically
        # impossible barrier/span (qu164903: ~73.7 eV) can't silently rank
        # as trusted merely because the harvest guard never ran on it. A
        # plausible-magnitude no-key row is untouched — "missing key =
        # unknown, rides through as trusted" stays intact for every other
        # candidate (compute.py's own "defensive: treated as unknown"
        # comment; see `TestAutocatpathHarvest::
        # test_missing_pathway_ref_stamps_no_trust_flags`).
        flags["barrier_trusted"] = False
        flags["barrier_trust_note"] = "absurd-magnitude-preguard"
    if "barrier_neb_failed" in meta:
        flags["barrier_neb_failed"] = meta.get("barrier_neb_failed")
    if "barrier_desorbed" in meta:
        flags["barrier_desorbed"] = meta.get("barrier_desorbed")
    if "barrier_wrong_site" in meta:
        flags["barrier_wrong_site"] = meta.get("barrier_wrong_site")
    # Structured trust-records path (catpath trust_schema == 1,
    # compute._pathway_quality_v1): SEPARATE from barrier_trusted above —
    # an unavailable selectivity (e.g. an off-route fork competitor) must
    # never poison the barrier verdict. Absent on a candidate harvested under
    # the regex fallback (no trust_schema on its pathway).
    if "selectivity_trusted" in meta:
        flags["selectivity_trusted"] = bool(meta.get("selectivity_trusted"))
    if "barrier_blocked_by" in meta:
        flags["barrier_blocked_by"] = meta.get("barrier_blocked_by")
    if "selectivity_blocked_by" in meta:
        flags["selectivity_blocked_by"] = meta.get("selectivity_blocked_by")
    # The seed-independence blocker + run provenance (gr522897): the
    # provisional reason names them so a refused gate points at the
    # diagnostic surface instead of reading bare "untrusted".
    if "barrier_seed_blocker" in meta:
        flags["barrier_seed_blocker"] = meta.get("barrier_seed_blocker")
    if "neb_run_id" in meta:
        flags["neb_run_id"] = meta.get("neb_run_id")
    if "barrier_marginal_count" in meta:
        flags["barrier_marginal_count"] = meta.get("barrier_marginal_count")
    if "barrier_trust_note" in meta:
        flags["barrier_trust_note"] = meta.get("barrier_trust_note")
    if "adsorption_barrier" in meta:
        flags["adsorption_barrier"] = meta.get("adsorption_barrier")
    if "barrier_screen" in meta:
        flags["barrier_screen"] = meta.get("barrier_screen")
    # Kinetics cutover: the trust gate + naming context the kinetics model
    # harvest stamps (same shape as `barrier_trusted` above) — a kinetics
    # run that fails or comes back untrustworthy sets `kinetics_trusted`
    # False + a `kinetics_note` reason, so `log_tof` never lands as a
    # ranking measure but still surfaces the candidate as `provisional`
    # (via the `*_untrusted_value` stash mechanism below) rather than
    # reading as never-tried. `drc_top` (the degree-of-rate-control-leading
    # elementary step) and `atom_cost_dearest` (the priciest element driving
    # `atom_cost`) are display-only naming context, never a measure.
    if "kinetics_trusted" in meta:
        flags["kinetics_trusted"] = bool(meta.get("kinetics_trusted"))
    for k in (
        "kinetics_note",
        "drc_top",
        "drc_note",
        "atom_cost_dearest",
        "correction_policy_issues",
        *CATEGORICAL_KEYS,
    ):
        if k in meta:
            flags[k] = meta.get(k)
    # Selectivity/poisoning naming context (catpath >= 0.5.2 harvests —
    # compute._AUTOCATPATH_SELECTIVITY_CONTEXT_KEYS): the most competitive
    # side product, the deepest kinetic-trap state, per-species poison
    # verdicts, and (>= 0.6.0) the scorecard's limiting axis + one-line
    # worst-problem statement. Strings/dicts, so the `_numeric` filter
    # already keeps them out of `measures`; surfaced as flags for the
    # leaderboard + tick prompt.
    for k in (
        "side_worst",
        "trap_worst",
        "poison_verdicts",
        "limiting_factor",
        "worst_problem",
    ):
        if k in meta:
            flags[k] = meta.get(k)
    # A kinetics-untrusted stash — a numeric value directly stamped onto
    # `meta` under the SAME `_UNTRUSTED_VALUE_SUFFIX` convention the
    # barrier-exclusion block below derives at read time (e.g.
    # `log_tof_untrusted_value`, kinetics contract). Copied into `flags`
    # (never `measures`) so :func:`_merge_provisional_measures` recovers it
    # for the provisional band exactly like a popped barrier value — and
    # excluded from the generic meta harvest below (`_META_NON_MEASURE`
    # can't list it by name since the base measure varies) so it never
    # ALSO lands as a bogus literal-named measure.
    for k, v in meta.items():
        if (
            isinstance(k, str)
            and k.endswith(_UNTRUSTED_VALUE_SUFFIX)
            and k not in flags
        ):
            fv = _numeric(v)
            if fv is not None:
                flags[k] = fv
    # The tier-ladder rung the candidate's CURRENT canonical `barrier` came
    # from (:func:`precis.quest.compute._canonicalize_barrier`) — read by
    # :mod:`precis.quest.graduate`'s verify-only gate; absent on a candidate
    # with no autocatpath barrier harvested yet.
    if "barrier_fidelity" in meta:
        flags["barrier_fidelity"] = meta.get("barrier_fidelity")
    # Which lane the canonical barrier came from (``autocatpath`` pathway vs
    # direct ``struct_neb``) — the network demotion scopes its
    # missing-basis rule to the pathway lane only (gr592668).
    if "barrier_source" in meta:
        flags["barrier_source"] = meta["barrier_source"]
    # The candidate's OWN tier-ladder rung (highest tier with a completed
    # run, :func:`precis.quest.compute._bump_tier_stamp` — distinct from
    # ``barrier_fidelity`` above, which tracks the ranked barrier specifically).
    # Display-only: the leaderboard's glyph column reads this
    # (:func:`leaderboard`); never a ranking measure (already excluded from
    # ``measures`` — ``_META_NON_MEASURE``/``_numeric`` filter the string).
    if "tier" in meta:
        flags["tier"] = meta.get("tier")
    # The reaction network the candidate's network-dependent measures were
    # taken on (:func:`precis.quest.compute._network_basis`): the latest
    # harvest's basis (display) + the per-measure map the demotion reads
    # (:func:`apply_network_demotion`, called by every ranking entry point).
    if isinstance(meta.get("network_basis"), dict):
        flags["network_basis"] = dict(meta["network_basis"])
    if isinstance(meta.get("network_basis_by_key"), dict):
        flags["network_basis_by_key"] = {
            k: dict(b)
            for k, b in meta["network_basis_by_key"].items()
            if isinstance(b, dict)
        }
    if "barrier" in measures:
        # The latest harvest or a sibling NEB edge may have a different
        # engine. Only the source of the kept barrier can name its engine.
        engine = None
        if "struct_neb" in (meta.get("barrier_source"), meta.get("barrier_fidelity")):
            from precis.quest.compute import _recorded_neb_edge

            edge = _recorded_neb_edge(meta) if meta.get("neb_run_id") else None
            if edge is not None:
                engine = edge.get("engine")
        else:
            engine = (
                flags.get("network_basis_by_key", {}).get("barrier", {}).get("version")
            )
        if isinstance(engine, str) and engine:
            flags["barrier_engine"] = engine
    # Window-objectives diagnostics (quest.window_objectives, SPSO slice 6):
    # "which slab model to trust" at the operating point, the limiting rung
    # there, and the harvest's missing-input notes — display context for the
    # leaderboard's validity column + the tick prompt, never measures.
    if isinstance(meta.get("validity_region_at_point"), dict):
        flags["validity_region_at_point"] = dict(meta["validity_region_at_point"])
    for k in ("bottleneck_rung", "window_notes"):
        if k in meta:
            flags[k] = meta[k]
    # Slab-environment-optimizer stamp (quest.environment_stamps): the
    # rubric's pick at this slab's own best environment point — display
    # context for the env_limiting/env_footing columns, never a measure
    # (the dict is already excluded from ``measures`` above).
    if isinstance(meta.get("env_best"), dict):
        flags["env_best"] = dict(meta["env_best"])

    _bound_u_opt(measures, flags)

    # gr592573: barrier-scoped stamps once carried a DIFFERENT pathway's
    # verdict — a barrierless later harvest re-wrote ``barrier_trusted``/
    # ``barrier_anchor``/``barrier_blocked_by`` while the canonical barrier
    # still came from the refused pathway (the harvest side is fixed in
    # compute; rows stamped before it persist). Surviving stamps that
    # contradict a trusted read demote here too: a live
    # ``barrier_seed_blocker`` is cleared ONLY by a barrier-carrying pass
    # (a blocker beside ``barrier_trusted=True`` is exactly the corrupted
    # shape); an explicit-null ``barrier_anchor`` on the autocatpath lane
    # is a refused credit (the anchor era only writes null on refusal —
    # pre-anchor rows carry no key at all, and the struct_neb lane's own
    # stamp is scoped out); and a ``barrier_fidelity``/``tier`` "neb"
    # barrier's credit anchor can never name fewer than the two
    # independent seeds its own gate requires — a sub-floor anchor set is
    # a borrowed one.
    anchor = meta.get("barrier_anchor")
    if "barrier_anchor" in meta:
        flags["barrier_anchor"] = anchor
    if "barrier_pathway_ref_id" in meta:
        flags["barrier_pathway_ref_id"] = meta["barrier_pathway_ref_id"]
    if flags.get("barrier_trusted") is not False:
        anchor_seeds = anchor.get("seeds") if isinstance(anchor, dict) else None
        rung = flags.get("barrier_fidelity") or flags.get("tier")
        if (
            flags.get("barrier_seed_blocker")
            or (
                meta.get("barrier_source") != "struct_neb"
                and "barrier_anchor" in meta
                and anchor is None
            )
            or (
                rung == "neb"
                and isinstance(anchor_seeds, list)
                and len({s for s in anchor_seeds}) < 2
            )
        ):
            flags["barrier_trusted"] = False
    # gr592670 (S4, defence in depth): the credit anchor must name the
    # pathway the barrier VALUE came from — ``barrier_pathway_ref_id``
    # (stamped alongside the kept barrier, gr592668). A manual stamp or
    # a partial harvest can still leave an anchor computed for a
    # DIFFERENT pathway beside this barrier: that anchor is not its
    # credit, so the verdict beside it isn't either. Both present and
    # differing → distrust (a missing stamp stays "unknown, rides
    # through" — the pre-provenance row and the struct_neb lane, whose
    # anchor names ``struct_neb:<run>`` while the ref is null, carry
    # nothing to cross-check). Runs OUTSIDE the ``is not False`` guard
    # above: an already-untrusted stamp can still sit beside a
    # mismatched anchor, and ``barrier_trust_note`` is the only surface
    # the provisional reason can name it through.
    src_ref = meta.get("barrier_pathway_ref_id")
    src_handle = (
        (handle_registry.try_format("pathway", src_ref) or f"pw{src_ref}")
        if isinstance(src_ref, int) and not isinstance(src_ref, bool)
        else None
    )
    anchor_pw = anchor.get("pathway") if isinstance(anchor, dict) else None
    if (
        src_handle is not None
        and isinstance(anchor_pw, str)
        and anchor_pw
        and anchor_pw != src_handle
    ):
        flags["barrier_trusted"] = False
        flags["barrier_trust_note"] = "anchor/source mismatch"

    # An untrusted barrier (its pathway had non-converged NEB edges / desorbed
    # or mis-bound adsorbates) is noise, not a measurement — exclude it (and
    # span, plus the CHE electro scalars U_L/U_L_abs/U_opt/span_at_Uopt,
    # which are onset potentials computed over the route's OWN span, so they
    # go bad with the same barrier) from ranking entirely so none of them can
    # dominate or be dominated; each falls to `unevaluated` via the existing
    # "missing a declared objective" path. The raw values survive in `flags`
    # so the leaderboard can still show what was measured, just marked
    # excluded. Gated on an EXPLICIT False — a missing key stays "unknown,
    # rides through" (compute.py's own "defensive: treated as unknown"
    # comment; `TestAutocatpathHarvest::test_missing_pathway_ref_stamps_no_
    # trust_flags` pins it), except the absurd-magnitude preguard fires
    # above and stamps an explicit False for exactly the qu164903-shaped
    # gap (gr356741): a no-key row whose barrier/span is nonphysical.
    if flags.get("barrier_assurance") == "FAIL":
        flags["barrier_trusted"] = False
    if (
        flags.get("barrier_assurance") == "PASS"
        and flags.get("barrier_trusted") is False
    ):
        flags["barrier_assurance"] = "FAIL"
    if flags.get("barrier_assurance") == "WARN" and not _warn_barrier(flags):
        flags["barrier_assurance"] = "FAIL"
        flags["barrier_trusted"] = False
    if flags.get("barrier_trusted") is False and not _warn_barrier(flags):
        excluded_barrier = measures.pop("barrier", None)
        measures.pop("span", None)
        if excluded_barrier is not None:
            flags["barrier_untrusted_value"] = excluded_barrier
        for k in ("U_L", "U_L_abs", "U_opt", "span_at_Uopt"):
            excluded = measures.pop(k, None)
            if excluded is not None:
                flags[f"{k}_untrusted_value"] = excluded

    # Selectivity/poisoning scalars are measured by comparing the route
    # against OTHER (possibly off-route) forks, so they must be excludable
    # independently of the barrier — the entire point of the separated
    # trust-records verdict (compute._pathway_quality_v1) is that a barrier
    # can be trusted while its selectivity is legitimately unavailable
    # (an off-route competitor's own trust failure), and that must NOT
    # exclude the barrier from ranking. Gate on `selectivity_trusted` when a
    # candidate's pathway carried it (trust_schema == 1); a candidate
    # harvested under the regex fallback never gets that key at all, so it
    # falls back to the SAME `barrier_trusted` gate the collapse always used
    # — byte-for-byte unchanged behaviour for every pre-trust-records
    # pathway.
    if "selectivity_trusted" in flags:
        selectivity_untrusted = flags.get("selectivity_trusted") is False
    else:
        selectivity_untrusted = flags.get("barrier_trusted") is False
    if selectivity_untrusted:
        for k in (
            "P_side",
            "selectivity_margin",
            "trap_margin",
            "poison_margin",
            # legacy 0.5.2-era keys — may still sit on candidates measured
            # pre-swap, before the engine-scorecard rename
            "side_span_margin",
            "trap_depth",
        ):
            excluded = measures.pop(k, None)
            if excluded is not None:
                flags[f"{k}_untrusted_value"] = excluded

    return Candidate(
        ref_id=s.id,
        handle=handle,
        name=name[:70],
        measures=measures,
        converged=converged,
        params=params,
        flags=flags,
    )


def _bound_u_opt(measures: dict[str, float], flags: dict[str, Any]) -> None:
    """Bound an engine ``U_opt`` to the swept potential window (gr489166).

    Along a reduction route the span is non-decreasing in U, so with no
    window the engine's span-minimising U slides off to any point of a
    half-line (pw483780: −4.24 V vs RHE) — deep in hydrogen evolution,
    where bubbles make it no operating point. Read-side, so candidates
    harvested before the bound rank on it too: ``U_opt`` is clamped to the
    nearest edge of :data:`precis.quest.pourbaix_map.U_RHE_WINDOW`,
    ``flags['U_opt_bounded']`` records it and ``flags['U_opt_unbounded']``
    keeps the engine's value. ``span_at_Uopt`` was taken at the unbounded
    point, not the edge, so it leaves ``measures`` for
    ``flags['span_at_Uopt_unbounded']`` rather than rank on a potential
    the window excludes.
    """
    u = measures.get("U_opt")
    if u is None:
        return
    lo, hi = U_RHE_WINDOW
    if lo <= u <= hi:
        return
    measures["U_opt"] = min(max(u, lo), hi)
    flags["U_opt_bounded"] = True
    flags["U_opt_unbounded"] = u
    span = measures.pop("span_at_Uopt", None)
    if span is not None:
        flags["span_at_Uopt_unbounded"] = span


#: Suffix :func:`_candidate_from_structure` stamps onto ``flags`` for every
#: measure it popped out of ``measures`` on an untrusted pathway (e.g.
#: ``flags['barrier_untrusted_value']``) — the raw value survives there
#: purely for display. :func:`_merge_provisional_measures` reads the same
#: suffix back off to build the provisional bucket's merged view.
_UNTRUSTED_VALUE_SUFFIX = "_untrusted_value"


def _merge_provisional_measures(
    c: Candidate,
) -> tuple[dict[str, float], frozenset[str]]:
    """A candidate's trusted measures, backfilled with any untrusted values
    :func:`_candidate_from_structure` stashed onto ``flags``.

    Returns ``(merged, untrusted_keys)`` — ``merged`` never overrides a
    trusted value (a key present in ``c.measures`` always wins), and
    ``untrusted_keys`` names exactly the keys that came from the backfill,
    so a caller (:func:`_provisional_split`, :func:`build_frontier_scatter`)
    can mark them "⚠untrusted" instead of presenting them as confirmed.
    """
    merged = dict(c.measures)
    untrusted_keys: set[str] = set()
    for flag_key, value in c.flags.items():
        if not isinstance(flag_key, str) or not flag_key.endswith(
            _UNTRUSTED_VALUE_SUFFIX
        ):
            continue
        base = flag_key[: -len(_UNTRUSTED_VALUE_SUFFIX)]
        if base in merged:
            continue  # a trusted value always wins
        fv = _numeric(value)
        if fv is None:
            continue
        merged[base] = fv
        untrusted_keys.add(base)
    return merged, frozenset(untrusted_keys)


#: The affirmative trust verdicts :func:`_candidate_from_structure` lifts off
#: a candidate's meta — the ``*_trusted`` stamps the harvest writes. A
#: flipped one marks the candidate untrusted; an absent one stays "unknown,
#: rides through" (the harvest's own convention — see the
#: ``barrier_trusted`` gating comment above), never affirmative.
_TRUST_FLAG_KEYS: tuple[str, ...] = (
    "barrier_trusted",
    "selectivity_trusted",
    "kinetics_trusted",
)


def candidate_trusted(c: Candidate) -> bool | None:
    """The candidate's trust verdict as a tri-state (gr592277).

    ``False`` when anything carries an unconfirmed mark: a flipped
    ``*_trusted`` verdict, an :func:`apply_network_demotion`
    ``network_stale`` flag, or a raw value in a ``*_untrusted_value``
    stash — even a non-objective one ("the trusted candidate" shows no
    unconfirmed numbers). ``True`` when at least one ``*_trusted`` stamp
    is affirmative and nothing is unconfirmed. ``None`` when the
    candidate carries no trust signal at all — the "unknown, rides
    through" rows: not *untrusted*, but not the affirmative "trusted AND
    best" the views' ``args={'trusted': true}`` filter keeps either.
    The results table's ``trusted`` column prints the three states
    ``yes`` / ``no`` / ``-``.
    """
    flags = c.flags
    if (
        flags.get("network_stale")
        or any(flags.get(k) is False for k in _TRUST_FLAG_KEYS)
        or any(
            isinstance(k, str) and k.endswith(_UNTRUSTED_VALUE_SUFFIX) for k in flags
        )
    ):
        return False
    if any(flags.get(k) is True for k in _TRUST_FLAG_KEYS):
        return True
    return None


#: Competitor-set measures: each ranks the main route against OTHER species
#: the reaction network contains, so its value depends on WHICH network was
#: built (a ``parked`` network has fewer competitors than ``coadsorbed``, so
#: its margins read optimistic). A margin from an older network must never
#: rank against one from the current network —
#: :func:`apply_network_demotion` moves them out of ``measures``.
#: ``barrier``/``span``/``U_L``/kinetics are main-route quantities and stay
#: (the harvest stamps their basis too, for provenance only): a newer network
#: can only add steps, which can only LOWER a main-route span, so an older
#: value is an upper bound — bias, not corruption. The competitor-set margins
#: have no such bound (more competitors can flip their sign).
NETWORK_DEPENDENT_KEYS: tuple[str, ...] = (
    "selectivity_margin",
    "trap_margin",
    "P_side",
    # env_best is the pick of a stored-point evaluation over BOTH the
    # network and its environment basis; the fraction is over the same
    # evidence. Either basis moving reprices them — demote on ANY
    # mismatch (slab-environment-optimizer spec).
    "env_best_J",
    "env_pareto_fraction",
)

#: The template the neb and verify tiers build
#: (:func:`precis.quest.compute._apply_tier_config`) — the reference network
#: whenever any candidate carries it. Screening stays on ``parked`` by
#: decision (R2, the closed pathway-nh3-network-completeness spec), so a
#: catpath bump must not make parked margins the reference until the neb
#: re-runs land.
_CURRENT_DISPATCH_TEMPLATE = "coadsorbed"


def _version_key(v: Any) -> tuple[int, ...]:
    """Sortable form of a dotted version string; unparseable/``None`` → ``()``,
    which sorts below every real version."""
    if not isinstance(v, str):
        return ()
    m = re.match(r"\d+(?:\.\d+)*", v.strip())
    return tuple(int(p) for p in m.group().split(".")) if m else ()


def same_network_basis(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two ``network_basis`` stamps were measured on the same reaction
    network by the same engine: equal ``version`` always, then equal digests
    when both carry one, else equal ``template``.

    The version is required even when the digests match (Reto,
    review-queue ``catalysis-selectivity-24``): catpath's digest hashes the
    network's topology only, so a release that keeps the steps but changes
    the energies (the item-19 gas and H* corrections) would otherwise rank
    old-engine margins against new-engine ones.

    Kinetics v2 (D1): ``environment_basis`` folds the gas environment in. A
    stamp WITHOUT the key predates the field and is compatible with any
    other (ruling, review of kin-s1: otherwise a partial re-harvest after
    deploy would demote every un-restamped margin). A key that is present
    must be non-null on both sides that carry it and equal when both do —
    a ``None`` basis (config not projectable) never compares, not even with
    ``None``.

    Kinetics v2 D11: ``tpd_basis`` names the applied ``tpd_corrected``
    offsets (``"none"`` without one); two stamps that both carry it compare
    only when equal, so a margin measured with an offset and one without
    never rank together.  A stamp without the key predates slice 9 and is
    compatible (the same legacy rule as ``environment_basis``).

    ``correction_policy`` (:mod:`precis.quest.correction_policy`) names the
    energy corrections applied; stamps that both carry it compare only when
    the policies are equal, a present ``None`` (unknown) never compares, and
    a stamp without the key is compatible
    (:func:`precis.quest.correction_policy.same_correction_policy`)."""
    if a.get("version") != b.get("version"):
        return False
    if not same_correction_policy(a, b):
        return False
    keyed = [s["environment_basis"] for s in (a, b) if "environment_basis" in s]
    if any(e is None for e in keyed) or len(set(keyed)) > 1:
        return False
    tpd = [s["tpd_basis"] for s in (a, b) if "tpd_basis" in s]
    if len(set(tpd)) > 1:
        return False
    da, db = a.get("digest"), b.get("digest")
    if da and db:
        return bool(da == db)
    return bool(a.get("template") == b.get("template"))


def _key_bases(c: Candidate) -> dict[str, dict[str, Any]]:
    """The candidate's stamped basis for every measure it carries a stamp
    for (``flags['network_basis_by_key']`` — the harvest stamps each
    network-dependent measure, not just :data:`NETWORK_DEPENDENT_KEYS`);
    empty for a legacy candidate."""
    by_key = c.flags.get("network_basis_by_key")
    if not isinstance(by_key, dict):
        return {}
    return {k: b for k, b in by_key.items() if isinstance(b, dict) and b}


def current_network_basis(
    cands: Sequence[Candidate], *, exclude: frozenset[str] = frozenset()
) -> dict[str, Any] | None:
    """The newest network basis among the stamped per-key bases across
    ``cands`` (``None`` when none carries one): the reference template
    (:data:`_CURRENT_DISPATCH_TEMPLATE`) first, then the highest engine
    version, then one that has a digest. Keys in ``exclude`` cannot vote."""
    bases = [b for c in cands for k, b in _key_bases(c).items() if k not in exclude]
    if not bases:
        return None
    return max(
        bases,
        key=lambda b: (
            b.get("template") == _CURRENT_DISPATCH_TEMPLATE,
            _version_key(b.get("version")),
            bool(b.get("digest")),
        ),
    )


def apply_network_demotion(
    cands: Sequence[Candidate],
    current: dict[str, Any] | None = None,
    *,
    exclude_from_reference: frozenset[str] = frozenset(),
    ignore_keys: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Like-with-like ranking, per measure: each stamped key whose basis
    (``network_basis_by_key[key]``) mismatches the current one (``current``,
    else derived from ``cands``) is dropped from ``measures`` — the raw
    value moves to ``flags['<key>_untrusted_value']`` (kept if already
    there), exactly like an untrusted measure, so it shows in the
    provisional band instead of ranking. The candidate then gets
    ``flags['network_stale'] = True``, ``flags['network_stale_keys']`` (the
    demoted keys, for the note/status views) and
    ``flags['network_stale_basis']`` (the first stale basis, for the reason
    text). A key with no stamped basis (legacy, pre-stamp candidate) is
    left alone — with one exception (gr592668): a ``barrier`` measure
    still riding with no basis on a candidate whose stamp map EXISTS (a
    stamping-era harvest wrote ``network_basis_by_key`` but never
    re-measured the barrier) is pre-stamp evidence, demoted whenever the
    current basis carries a version it cannot match — same as a
    stamped-old one. A ``struct_neb`` barrier carries no network basis by
    design (the neb lane's own engine token governs its staleness), and a
    candidate with no stamp map at all stays untouched legacy, like every
    other key.

    What counts as a mismatch is per key kind (gr510764): a competitor-set
    measure (:data:`NETWORK_DEPENDENT_KEYS`) demotes on ANY
    :func:`same_network_basis` failure, as before. Every other stamped key
    demotes only on an engine-version difference from ``current`` —
    read through :func:`precis.utils.trust_gate.engine_version_stale`
    (gr518351 ruling, 2026-10-26): a value minted on an OLDER engine is
    pending re-measurement (corrections reprice energies, so an old value
    has no bound), a NEWER one is not stale and keeps ranking — trust
    and restale ranking share the one comparison. A main-route
    span/barrier/U_L from the same engine on a wider network is still an
    upper bound (a newer network can only add steps, which can only lower
    it — bias, not corruption). Mutates ``cands``; returns the current
    basis used. Ignored keys neither select the reference nor take part in
    demotion, including the check for a pre-stamp barrier."""
    from precis.utils.trust_gate import engine_version_stale

    if current is None:
        current = current_network_basis(
            cands, exclude=exclude_from_reference | ignore_keys
        )
    if current is None:
        return None
    cur_v = current.get("version")
    for c in cands:
        stale_keys: list[str] = []
        bases = _key_bases(c)
        for k, basis in bases.items():
            if k in ignore_keys:
                continue
            if same_network_basis(basis, current):
                continue
            if k not in NETWORK_DEPENDENT_KEYS and not engine_version_stale(
                basis.get("version"), cur_v
            ):
                continue
            v = c.measures.pop(k, None)
            if v is not None:
                c.flags.setdefault(f"{k}{_UNTRUSTED_VALUE_SUFFIX}", v)
            stale_keys.append(k)
            c.flags.setdefault("network_stale_basis", basis)
        # An env-only basis map (an env_pareto_fraction stamp, say) says
        # nothing about whether the run-point barrier was re-measured —
        # env keys never count as "a stamping-era harvest" here, so a
        # legacy unstamped barrier beside them stays untouched (review
        # td659951: a fraction-only stamp could otherwise demote a slab
        # from frontier to provisional with no env-ranked candidate at
        # all).
        if (
            "barrier" in c.measures
            and "barrier" not in bases
            and isinstance(basis_map := c.flags.get("network_basis_by_key"), dict)
            and (
                not basis_map
                or bool(basis_map.keys() - ignore_keys - frozenset(_ENV_BASIS_KEYS))
            )
            and c.flags.get("barrier_fidelity") != "struct_neb"
            and c.flags.get("barrier_source") != "struct_neb"
            and engine_version_stale(None, cur_v)
        ):
            v = c.measures.pop("barrier", None)
            if v is not None:
                c.flags.setdefault(f"barrier{_UNTRUSTED_VALUE_SUFFIX}", v)
            stale_keys.append("barrier")
            c.flags.setdefault(
                "network_stale_basis",
                {"template": "pre-stamp", "version": None},
            )
        if stale_keys:
            c.flags["network_stale"] = True
            c.flags.setdefault("network_stale_keys", sorted(stale_keys))
    return current


def _provisional_reasons(
    c: Candidate, objective_keys: Sequence[str], merged: dict[str, float]
) -> list[str]:
    """Human-readable reasons a candidate isn't confirmed, derived from the
    SAME flags/warnings :func:`_candidate_from_structure` already stamped —
    no new trust logic, just prose over the existing verdict."""
    reasons: list[str] = []
    if c.flags.get("barrier_trusted") is False:
        n_neb = c.flags.get("barrier_neb_failed") or 0
        n_desorbed = c.flags.get("barrier_desorbed") or 0
        n_wrong_site = c.flags.get("barrier_wrong_site") or 0
        if n_neb:
            reasons.append("barrier untrusted: NEB not converged")
        if n_desorbed:
            reasons.append("barrier untrusted: adsorbate detached")
        if n_wrong_site:
            reasons.append("barrier untrusted: wrong binding site")
        # gr522897: name the blocker, not just the verdict — the
        # seed-independence synthetic and each ``blocked_by`` record id
        # (``{state|step}#s{seed}#{check}``, capped at 3), then point at
        # the surface carrying measured-vs-tolerance detail
        # (``view='neb'`` on the struct_neb run, else ``view='trust'``).
        detail: list[str] = []
        seed_blk = c.flags.get("barrier_seed_blocker")
        if seed_blk:
            detail.append(str(seed_blk))
        blocked_by = c.flags.get("barrier_blocked_by")
        if isinstance(blocked_by, list):
            for bid in blocked_by[:3]:
                s = str(bid)
                parts = s.rsplit("#", 2)
                detail.append(
                    s if len(parts) != 3 or ":" in s else f"{parts[2]} on {parts[0]}"
                )
        if detail:
            run_id = c.flags.get("neb_run_id")
            pointer = (
                f"see view='neb' args={{'run': {run_id}}}"
                if isinstance(run_id, int) and not isinstance(run_id, bool)
                else "see view='trust'"
            )
            reasons.append("barrier untrusted: " + ", ".join(detail) + f" — {pointer}")
        # A ``barrier_trust_note`` names WHY the verdict flipped when the
        # counters/blockers don't — a read-time demotion
        # (``absurd-magnitude-preguard`` gr356741, ``anchor/source
        # mismatch`` gr592670) or the harvest's own annotation (a
        # trust_schema the reader fell back on). Same shape as
        # ``kinetics_note`` below.
        note = c.flags.get("barrier_trust_note")
        if isinstance(note, str) and note:
            reasons.append(f"barrier untrusted: {note}")
        if not reasons:
            reasons.append("barrier untrusted")
    if c.flags.get("selectivity_trusted") is False:
        blockers = c.flags.get("selectivity_blocked_by")
        blockers = blockers if isinstance(blockers, list) else []
        named = [b for b in blockers if isinstance(b, dict)][:3]
        for b in named:
            competitor = b.get("competitor", "?")
            fork = b.get("fork", "?")
            route_note = "on-route" if b.get("on_route") else "off-route"
            record_ids = b.get("reasons")
            rid = ", ".join(record_ids) if isinstance(record_ids, list) else "?"
            reasons.append(
                f"selectivity unavailable: competitor {competitor} at fork "
                f"{fork}, {route_note} ({rid})"
            )
        if not named:
            reasons.append("selectivity unavailable")
    # gr559294: an untrusted kinetics solve names its reason — the
    # ``kinetics_note`` the harvest stamped (a classified negative TOF's
    # plain-words label, or the older trust reasons) — so a candidate
    # excluded from the front says why below it.
    if c.flags.get("kinetics_trusted") is False:
        note = c.flags.get("kinetics_note")
        reasons.append(
            f"kinetics untrusted: {note}"
            if isinstance(note, str) and note
            else "kinetics untrusted"
        )
    if c.flags.get("network_stale"):
        basis = c.flags.get("network_stale_basis")
        basis = basis if isinstance(basis, dict) else {}
        reasons.append(
            "measured on an older reaction network "
            f"({basis.get('template') or '?'}@{basis.get('version') or '?'})"
        )
    issues = c.flags.get("correction_policy_issues")
    if isinstance(issues, list) and issues:
        reasons.append(f"correction provenance: {issues[0]}")
    if not c.converged:
        reasons.append("no converged relax")
    missing = [k for k in objective_keys if k not in merged]
    if missing:
        reasons.append(f"missing {', '.join(missing)}")
    return reasons


def _provisional_split(
    confirmed: Sequence[Candidate],
    unevaluated: Sequence[Candidate],
    objectives: list[tuple[str, str]],
    optional: frozenset[str] = frozenset(),
) -> tuple[list[ProvisionalCandidate], list[Candidate]]:
    """Split ``unevaluated`` into the provisional bucket + the truly-
    unevaluated remainder, then mark which provisional candidates sit on the
    provisional Pareto frontier.

    A candidate qualifies as provisional when its merged view (trusted
    measures + untrusted values recovered from ``flags`` —
    :func:`_merge_provisional_measures`) carries a value for at least one
    declared objective; everything else (never measured at all, on this
    objective vector) stays truly unevaluated. The provisional frontier is
    then computed by re-running the SAME domination rule
    (:func:`_dominates_measures`) over ``confirmed`` (the real
    frontier+dominated candidates, unchanged) union the provisional
    candidates' merged views — so a confirmed, trustworthy measurement can
    still knock out a provisional one, and provisional candidates compete
    among themselves too. ``confirmed`` itself is never mutated or reordered;
    this is a second, non-authoritative split layered on top.
    """
    obj_keys = [k for k, _ in objectives]
    provisional: list[ProvisionalCandidate] = []
    still_unevaluated: list[Candidate] = []
    for c in unevaluated:
        merged, untrusted_keys = _merge_provisional_measures(c)
        if not any(k in merged for k in obj_keys):
            still_unevaluated.append(c)
            continue
        provisional.append(
            ProvisionalCandidate(
                candidate=c,
                measures=merged,
                untrusted_keys=untrusted_keys,
                reasons=_provisional_reasons(c, obj_keys, merged),
            )
        )

    pool: list[tuple[int, dict[str, float]]] = [
        (c.ref_id, c.measures) for c in confirmed
    ]
    pool += [
        (pc.candidate.ref_id, pc.measures)
        for pc in provisional
        if pc.candidate.flags.get("barrier_assurance") != "FAIL"
    ]

    def _is_dominated(ref_id: int, measures: dict[str, float]) -> bool:
        return any(
            other_id != ref_id
            and _dominates_measures(other_measures, measures, objectives, optional)
            for other_id, other_measures in pool
        )

    final: list[ProvisionalCandidate] = [
        replace(
            pc,
            on_frontier=(
                pc.candidate.flags.get("barrier_assurance") != "FAIL"
                and not _is_dominated(pc.candidate.ref_id, pc.measures)
            ),
        )
        for pc in provisional
    ]
    return final, still_unevaluated


#: :func:`evidence_ladder`'s last tie-break — a candidate measured at a
#: higher rung of the tier ladder (``flags['tier']``) has more evidence
#: behind it, so it sorts closer to trusted; an unstamped (pre-ladder or
#: opted-out) candidate ranks last.
_LADDER_TIER_RANK: dict[str, int] = {"verify": 0, "neb": 1, "screening": 2}


@dataclass(frozen=True)
class LadderRow:
    """One rung of :func:`evidence_ladder` — a provisional candidate plus
    the single blocker it must clear next on the way to trusted."""

    provisional: ProvisionalCandidate
    blocker: str


def evidence_ladder(fr: FrontierResult, *, top_n: int = 10) -> list[LadderRow]:
    """Rank ``fr.provisional`` closest-to-trusted first (gr592563).

    The answer to "which candidate are we most certain about" when NOTHING
    is trusted: the confirmed frontier is empty (today's qu164903 — every
    barrier and |U_L| carried untrusted) and the bare "no candidates pass"
    line leaves the reader to re-derive the order by hand. Closeness to
    trust is read off the SAME signals :func:`_provisional_reasons` already
    renders — a network-stale candidate (engine version vs current: all
    its values are demoted pending re-measurement) is furthest, then the
    count of failed checks (untrusted gates, missing objectives, no
    converged relax — the reasons list's own length), then position on the
    provisional frontier, then tier as a last tie-break. Each rung names
    exactly ONE blocker — the single check the candidate must clear next:
    the network re-measure for a stale row, else its first (highest-priority)
    reason. Pure over :class:`FrontierResult`, trivially testable; the
    handler renders the top ``top_n`` rungs and says how to widen.
    """

    def _rank(pc: ProvisionalCandidate) -> tuple[bool, int, bool, int, int]:
        c = pc.candidate
        return (
            bool(c.flags.get("network_stale")),
            len(pc.reasons) or len(pc.untrusted_keys),
            not pc.on_frontier,
            _LADDER_TIER_RANK.get(str(c.flags.get("tier") or ""), 3),
            c.ref_id,
        )

    def _blocker(pc: ProvisionalCandidate) -> str:
        c = pc.candidate
        if c.flags.get("network_stale"):
            stale = next((r for r in pc.reasons if "older reaction network" in r), None)
            if stale is not None:
                return stale
            keys = c.flags.get("network_stale_keys")
            named = (
                f" ({', '.join(str(k) for k in keys)})"
                if isinstance(keys, list) and keys
                else ""
            )
            return f"re-measure on the current engine/network{named}"
        if pc.reasons:
            return pc.reasons[0]
        return "awaiting an affirmative trust verdict"

    ranked = sorted(fr.provisional, key=_rank)
    return [LadderRow(provisional=pc, blocker=_blocker(pc)) for pc in ranked[:top_n]]


def _run_point_split(
    cohort: Sequence[Candidate],
    objectives: list[tuple[str, str]],
    optional: frozenset[str],
) -> tuple[list[ProvisionalCandidate], list[Candidate]]:
    """The run-point cohort of an environment-space quest — provisional or
    unevaluated, never ``frontier``/``dominated`` and never compared with
    the env-ranked cohort.

    A member qualifies as provisional when its merged view (trusted
    measures + untrusted values recovered from ``flags`` —
    :func:`_merge_provisional_measures`, the same rule
    :func:`_provisional_split` applies) carries a value for at least one
    run-point objective; each carries :data:`_RUN_POINT_REASON` and
    ``on_frontier`` marks its place on the cohort's OWN Pareto front over
    ``objectives`` — the way :func:`_provisional_split` marks a provisional
    front today, except the pool is the cohort alone (env-ranked slabs sit
    in a different comparison). A member with nothing measured stays truly
    unevaluated. Both bands carry the reason on the candidate flags so
    tables can render it alongside any assurance note.
    """
    obj_keys = [k for k, _ in objectives]
    provisional: list[ProvisionalCandidate] = []
    still_unevaluated: list[Candidate] = []
    for c in cohort:
        c.flags["run_point_reason"] = _RUN_POINT_REASON
        merged, untrusted_keys = _merge_provisional_measures(c)
        if not any(k in merged for k in obj_keys):
            still_unevaluated.append(c)
            continue
        provisional.append(
            ProvisionalCandidate(
                candidate=c,
                measures=merged,
                untrusted_keys=untrusted_keys,
                reasons=[
                    _RUN_POINT_REASON,
                    *_provisional_reasons(c, obj_keys, merged),
                ],
            )
        )

    # Both FAIL checks :func:`_provisional_split` applies, verbatim: a
    # failed-assurance slab is excluded from the domination pool (its
    # untrusted values must not knock eligible slabs off the front) and
    # can never be marked "would lead" itself (review td659951).
    pool = [
        (pc.candidate.ref_id, pc.measures)
        for pc in provisional
        if pc.candidate.flags.get("barrier_assurance") != "FAIL"
    ]

    def _is_dominated(ref_id: int, measures: dict[str, float]) -> bool:
        return any(
            other_id != ref_id
            and _dominates_measures(other_measures, measures, objectives, optional)
            for other_id, other_measures in pool
        )

    final = [
        replace(
            pc,
            on_frontier=(
                pc.candidate.flags.get("barrier_assurance") != "FAIL"
                and not _is_dominated(pc.candidate.ref_id, pc.measures)
            ),
        )
        for pc in provisional
    ]
    return final, still_unevaluated


#: The measure keys the env-footing check (:func:`_env_footing_demotion`)
#: compares stamped bases for — the two env measures
#: :mod:`precis.quest.environment_stamps` writes under one shared pathway
#: basis.
_ENV_BASIS_KEYS: tuple[str, ...] = ("env_best_J", "env_pareto_fraction")

#: The ``network_stale_basis`` marker an env measure demotes under when it
#: carries no stamped basis at all: env values have no legacy (the stamp
#: machinery shipped with the measures), so an unstamped one is
#: unprovenanced, never "pre-stamp evidence".
_UNSTAMPED_ENV_BASIS: dict[str, Any] = {"template": "unstamped", "version": None}


def _env_footing_key(b: dict[str, Any]) -> tuple[str, ...]:
    """The canonical identity of a stamped basis for env-footing
    comparison — every field :func:`same_network_basis` compares on, as a
    totally ordered tuple, so picking a reference never depends on
    candidate order. Two bases equal under this key are interchangeable
    references."""
    return tuple(
        str(b.get(k))
        for k in (
            "version",
            "template",
            "digest",
            "environment_basis",
            "tpd_basis",
            "correction_policy",
        )
    )


def _env_footing_demotion(cands: Sequence[Candidate]) -> dict[str, Any] | None:
    """Equal-footing check for the env cohort (slab-environment-optimizer
    spec, section me568512): env values compare only on equal network AND
    environment basis.

    :func:`apply_network_demotion` demotes against the pinned basis — a
    ``{"version", "template"}`` pair that carries no
    ``environment_basis``/``digest``/``tpd_basis`` — so two env
    evaluations stamped under different environment bases both survive it
    and would rank against each other. Here the reference is the basis
    held by the plurality of live ``env_best_J`` stamps (no recency order
    exists between two incompatible environment bases), ties broken by the
    :func:`current_network_basis` ordering and then the total
    :func:`_env_footing_key`. A stamped env measure whose basis fails
    :func:`same_network_basis` against the reference demotes exactly like
    a network-stale one — the slab then reads ``env_best_J``-less and
    falls back to the run-point cohort.

    Only ``env_best_J`` stamps vote: that measure alone defines the env
    cohort, so the reference must come from the slabs that will actually
    rank. A slab that carries only ``env_pareto_fraction`` never enters
    the env split, and its basis voting could out-vote a valid J — two
    fraction-only slabs on basis B would demote the quest's only rankable
    slab because its J sits on incompatible basis A, and the frontier
    would revert to run-point ranking (review td659951). The optional
    fraction is instead *validated* against the J-derived reference: a
    fraction stamped under an incompatible basis demotes off its slab
    (the slab keeps ranking, scored worst on that axis), never the other
    way round. Fractions on those slabs must also be mutually compatible:
    a digestless J cannot make two different fraction digests comparable.

    An env measure with no stamped basis demotes too — env values have
    no legacy: the stamp machinery shipped with the measures
    (:func:`precis.quest.environment_stamps.stamp_environment_results`
    merges the pathway basis under both keys), so a live env measure
    without one is unprovenanced — written without ``pathway_meta`` or by
    hand — and can never be shown to share the cohort's footing. That
    holds whether or not a reference exists: an entirely unstamped
    cohort demotes every env value and no slab is env-ranked at all.
    Mutates ``cands``; returns the reference used (``None`` when no
    candidate carries a stamped live env measure).
    """
    env_bases = [
        basis
        for c in cands
        if c.measures.get("env_best_J") is not None
        if (basis := _key_bases(c).get("env_best_J")) is not None
        if same_network_basis(basis, basis)
    ]
    # Compatibility under same_network_basis is not transitive (a digestless
    # stamp matches two different digests by template), so one reference is
    # not enough: build the cohort greedily in priority order, admitting a
    # basis only when it is compatible with EVERY basis already admitted.
    kept: list[dict[str, Any]] = []
    if env_bases:
        counts = Counter(_env_footing_key(b) for b in env_bases)
        ordered = sorted(
            env_bases,
            key=lambda b: (
                counts[_env_footing_key(b)],
                b.get("template") == _CURRENT_DISPATCH_TEMPLATE,
                _version_key(b.get("version")),
                bool(b.get("digest")),
                _env_footing_key(b),
            ),
            reverse=True,
        )
        for b in ordered:
            if all(same_network_basis(b, k) for k in kept):
                kept.append(b)
    ref = kept[0] if kept else None
    fraction_bases = [
        fraction_basis
        for c in cands
        if c.measures.get("env_best_J") is not None
        if (j_basis := _key_bases(c).get("env_best_J")) is not None
        if kept and all(same_network_basis(j_basis, b) for b in kept)
        if c.measures.get("env_pareto_fraction") is not None
        if (fraction_basis := _key_bases(c).get("env_pareto_fraction")) is not None
    ]
    fraction_footing = kept.copy()
    for basis in sorted(fraction_bases, key=_env_footing_key, reverse=True):
        if all(same_network_basis(basis, b) for b in fraction_footing):
            fraction_footing.append(basis)

    for c in cands:
        stale: list[str] = []
        bases = _key_bases(c)
        for k in _ENV_BASIS_KEYS:
            if k not in c.measures:
                continue
            basis = bases.get(k)
            footing = kept if k == "env_best_J" else fraction_footing
            if (
                basis is not None
                and footing
                and all(same_network_basis(basis, kb) for kb in footing)
            ):
                continue
            v = c.measures.pop(k, None)
            if v is not None:
                c.flags.setdefault(f"{k}{_UNTRUSTED_VALUE_SUFFIX}", v)
            stale.append(k)
            c.flags.setdefault(
                "network_stale_basis",
                basis if basis is not None else _UNSTAMPED_ENV_BASIS,
            )
        if stale:
            c.flags["network_stale"] = True
            c.flags["network_stale_keys"] = sorted(
                {*stale, *(c.flags.get("network_stale_keys") or [])}
            )
    return ref


def _env_frontier(
    env_cohort: list[Candidate],
    run_cohort: list[Candidate],
    run_objectives: list[tuple[str, str]],
    *,
    optional: frozenset[str],
) -> FrontierResult:
    """The two-cohort split for a quest that declared an environment space
    (the slab-environment-optimizer ranking rule).

    The env-ranked slabs (``measures['env_best_J']`` survived
    :func:`apply_network_demotion`) are split among themselves on
    :data:`ENV_OBJECTIVES` and own the result's ``frontier``/``dominated``
    bands. The fraction stays optional for automatic environment ranking.
    The run-point cohort is split among
    itself on the quest's run-point objectives
    (:func:`_run_point_split`, with the caller's ``optional`` — empty
    under ``strict``): its members land in ``provisional`` (measured) or
    ``unevaluated`` (nothing measured), never in the confirmed bands, and
    the two cohorts are never compared with each other.
    """
    env_optional = _ENV_OPTIONAL
    env_res = pareto_split(env_cohort, list(ENV_OBJECTIVES), optional=env_optional)
    env_prov, env_unev = _provisional_split(
        [*env_res.frontier, *env_res.dominated],
        env_res.unevaluated,
        list(ENV_OBJECTIVES),
        optional=env_optional,
    )
    run_prov, run_unev = _run_point_split(run_cohort, run_objectives, optional)
    return FrontierResult(
        objectives=list(ENV_OBJECTIVES),
        frontier=env_res.frontier,
        dominated=env_res.dominated,
        provisional=[*env_prov, *run_prov],
        unevaluated=[*env_unev, *run_unev],
        optional=env_optional,
        pass_frontier=env_res.pass_frontier,
        run_point_objectives=run_objectives,
    )


def _env_limiting_text(c: Candidate) -> str:
    """The limiting term of the candidate's ``env_best`` stamp (the
    leaderboard's ``env_limiting`` column), ``""`` when it carries none or
    the candidate was not ranked at env_best (a quest that dropped its
    environment space keeps stale stamps that must not surface)."""
    if c.flags.get("rank_basis") != "env_best":
        return ""
    env = c.flags.get("env_best")
    if isinstance(env, dict):
        return str(env.get("limiting") or "")
    return ""


def _env_footing_text(c: Candidate) -> str:
    """The footing of the value the candidate ranked on — the ``env_best``
    stamp's ``footing`` (``"computed"``/``"interpolated"``), ``"run-point"``
    on a run-point fallback row, ``""`` outside the env surface (no
    ``rank_basis``: the quest does not rank on env_best)."""
    basis = c.flags.get("rank_basis")
    if basis == "run_point":
        return "run-point"
    if basis != "env_best":
        return ""
    env = c.flags.get("env_best")
    if isinstance(env, dict):
        return str(env.get("footing") or "")
    return ""


#: Tier-ladder glyph column (tier-ladder UX item 4) — one character per rung,
#: read off ``Candidate.flags['tier']`` (the candidate's OWN highest-attained
#: tier, not ``barrier_fidelity``). A candidate with no tier stamp at all (a
#: pre-ladder quest, or one that opted out — ``fidelity_levels=False``) gets no
#: glyph rather than a fabricated one. The word each glyph stands for isn't
#: repeatable in a plain TOON cell (no title-attribute equivalent), so
#: ``QuestHandler._render_leaderboard`` prints the legend once in the
#: header instead of on every row.
TIER_GLYPH: dict[str, str] = {"screening": "○", "neb": "◐", "verify": "●"}


def leaderboard(
    fr: FrontierResult,
    *,
    graduated: frozenset[int] | set[int] = frozenset(),
    sort: tuple[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Rows + TOON schema for the **by-total** design leaderboard (§7.3).

    One row per candidate design: identity, objective vector, its Pareto
    ``band`` (``frontier``/``dominated``/``provisional``/``awaiting``), the
    tri-state trust verdict (``trusted``: ``yes``/``no``/``-``, the
    ``args={'trusted': true}``/``where={'trusted': 'yes'}`` filter column —
    gr592637), and a graduation flag. Ordered frontier → dominated →
    provisional →
    awaiting, sorted within each band by the primary objective (best
    first) — or by ``sort`` ``(key, sense)`` when given (the handler's
    ``args={'sort': k}``, gr592277); a sort key outside the declared
    objectives still ranks the rows and appends its own column, so the
    number sorted on stays visible. A provisional row carries merged
    measures with each unconfirmed key named in its ``_untrusted`` list
    (rendered ``≈``) and its exclusion reasons in ``quality`` — measured
    but not confirmed, never ranked against confirmed bands. Measure cells
    are the STORED numbers: the quest handler pages these rows through the
    table lens (:mod:`precis.format.table_lens`), which filters, sorts and
    aggregates on the cell values, so rounding happens only in
    :func:`leaderboard_display` at render time (gr592637 review). A
    ``$/rate`` column (:func:`_rate_value`: ``atom_cost - log_tof``, log10
    $ per unit TOF) is computed HERE at read time, never stored, whenever a
    candidate carries both components (``None`` otherwise). A mixed-cohort
    env result (:attr:`FrontierResult.run_point_objectives`) also shows
    the run-point objective columns the fallback rows rank on, and each
    cohort is ordered separately by its own primary objective. Pure over a
    :class:`FrontierResult`, trivially testable; the handler renders it via
    ``toon.dump``. This is the striving's authoritative leaderboard —
    autocatpath's own ``compare`` view is a compute-side diagnostic over
    sibling pathways, not this.
    """
    obj_keys = [k for k, _ in fr.objectives]
    # A mixed-cohort env result carries the fallback cohort's own
    # objectives (``fr.run_point_objectives``): a run-point fallback row
    # must SHOW the values it ranked on, not a blank row under the env
    # pair. Empty for every other quest, which renders byte for byte as
    # before.
    run_keys = [k for k, _ in fr.run_point_objectives if k not in obj_keys]
    primary = sort or (fr.objectives[0] if fr.objectives else None)
    col_keys = [
        *obj_keys,
        *run_keys,
        *(
            [sort[0]]
            if sort is not None and sort[0] not in (*obj_keys, *run_keys)
            else []
        ),
    ]

    def _primary_for(c: Candidate) -> tuple[str, str] | None:
        """The objective a row actually ranked on — the run-point primary
        for a fallback row (``flags['rank_basis'] == 'run_point'``), the
        result's primary otherwise; an explicit ``sort`` wins for both."""
        if (
            sort is None
            and fr.run_point_objectives
            and c.flags.get("rank_basis") == "run_point"
        ):
            return fr.run_point_objectives[0]
        return primary

    def _sort_key(c: Candidate, measures: Mapping[str, float]) -> tuple[bool, float]:
        p = _primary_for(c)
        fallback = (
            bool(fr.run_point_objectives) and c.flags.get("rank_basis") == "run_point"
        )
        if p is None:
            return fallback, 0.0
        key, sense = p
        v = measures.get(key)
        if v is None:
            return fallback, float("inf")
        return fallback, v if sense == "min" else -v

    def _validity_text(c: Candidate) -> str:
        """ "Which slab model to trust" (SPSO slice 6): the resting
        termination + trust label at the operating point, from the
        ``validity_region_at_point`` flag — ``""`` when unmeasured."""
        v = c.flags.get("validity_region_at_point")
        if not isinstance(v, dict):
            return ""
        term = str(v.get("termination") or "clean")
        trust = v.get("trust")
        return f"{term} ({trust})" if trust else term

    def _engine_text(c: Candidate) -> str:
        """The engine version the row's evidence was minted under (gr770579):
        the newest stamped per-key basis version, else the latest harvest's
        ``network_basis``; ``" (stale)"`` when the read-time network demotion
        dropped a key — ``""`` when nothing is stamped. An env-optimizer
        basis stamp counts only when this leaderboard actually ranks on that
        env key — on a quest that never opted into env ranking a stale env
        basis stays invisible (td783125)."""
        off_scope = (
            frozenset(_ENV_BASIS_KEYS) - frozenset(obj_keys) - frozenset(run_keys)
        )
        versions = [
            str(b["version"])
            for k, b in _key_bases(c).items()
            if b.get("version") and k not in off_scope
        ]
        harvest_basis = c.flags.get("network_basis")
        fallback = (
            harvest_basis.get("version") if isinstance(harvest_basis, dict) else None
        )
        version = max(versions, key=_version_key) if versions else fallback
        if not version:
            return ""
        return f"{version} (stale)" if c.flags.get("network_stale") else str(version)

    def _trusted_cell(c: Candidate) -> str:
        # The results table's own convention (results_table._trusted_str) —
        # provisional rows are judged on their wrapped candidate.
        return {True: "yes", False: "no", None: "-"}[candidate_trusted(c)]

    # The env columns exist only when some candidate carries env_best or
    # the quest declared an environment space (its rank_basis flag) —
    # same conditional-column pattern as ``validity`` below, so a quest
    # that never opted into the optimizer renders bit-identical.

    def _rows(cands: list[Candidate], band: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for c in sorted(cands, key=lambda c: _sort_key(c, c.measures)):
            row: dict[str, Any] = {
                "design": c.handle,
                "name": c.name,
                "tier": TIER_GLYPH.get(str(c.flags.get("tier")), ""),
                "band": band,
                "trusted": _trusted_cell(c),
            }
            # STORED numbers through the lens, display state on _untrusted:
            # a WARN-stamped candidate's measures all render ≈ (gr592637
            # review — filter/sort/aggregate the raw values, format at
            # render time via :func:`leaderboard_display`).
            approx: set[str] = (
                set(col_keys) if c.flags.get("barrier_assurance") == "WARN" else set()
            )
            for key in col_keys:
                row[key] = _raw_measure(c.measures.get(key))
            row["$/rate"] = _rate_value(c.measures)
            row["_untrusted"] = sorted(approx)
            row["graduated"] = "★" if c.ref_id in graduated else ""
            row["validity"] = _validity_text(c)
            row["env_limiting"] = _env_limiting_text(c)
            row["env_footing"] = _env_footing_text(c)
            row["engine"] = _engine_text(c)
            quality = (
                "⚠ non-converged" if c.flags.get("barrier_trusted") is False else ""
            )
            # A geometry that duplicates an earlier candidate (:func:`_flag_geom_duplicates`)
            # — flagged only, not excluded, so it still ranks; the leaderboard just
            # marks it "dup" alongside any other quality note.
            if c.flags.get("duplicate_of"):
                quality = f"{quality} dup".strip()
            # An energy-degeneracy tripwire hit (:func:`_flag_energy_twins`) —
            # also flagged-only, mirroring `dup` above.
            if c.flags.get("energy_twin_of"):
                quality = f"{quality} etwin".strip()
            quality = assurance_note(c) or quality
            if c.flags.get("run_point_reason"):
                quality = f"{quality} {c.flags['run_point_reason']}".strip()
            row["quality"] = quality
            out.append(row)
        return out

    def _prov_rows(provs: Sequence[ProvisionalCandidate]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pc in sorted(provs, key=lambda pc: _sort_key(pc.candidate, pc.measures)):
            c = pc.candidate
            row: dict[str, Any] = {
                "design": c.handle,
                "name": c.name,
                "tier": TIER_GLYPH.get(str(c.flags.get("tier")), ""),
                "band": "provisional",
                "trusted": _trusted_cell(pc.candidate),
            }
            approx = {key for key in col_keys if key in pc.untrusted_keys}
            for key in col_keys:
                row[key] = _raw_measure(pc.measures.get(key))
            row["$/rate"] = _rate_value(pc.measures)
            if pc.untrusted_keys & {"atom_cost", "log_tof"}:
                approx.add("$/rate")
            row["_untrusted"] = sorted(approx)
            row["graduated"] = ""  # a provisional row can never graduate
            row["validity"] = _validity_text(c)
            row["env_limiting"] = _env_limiting_text(c)
            row["env_footing"] = _env_footing_text(c)
            row["engine"] = _engine_text(c)
            quality = "; ".join(pc.reasons) or "unconfirmed"
            if pc.on_frontier:
                quality = f"★ would lead — {quality}"
            row["quality"] = f"⚠ {quality}"
            out.append(row)
        return out

    rows = (
        _rows(fr.frontier, "frontier")
        + _rows(fr.dominated, "dominated")
        + _prov_rows(fr.provisional)
        + _rows(fr.unevaluated, "awaiting")
    )
    if any(c.flags.get("barrier_assurance") for c in (*fr.frontier, *fr.dominated)):
        pass_ids = {c.ref_id for c in fr.pass_frontier}
        combined_ids = {c.ref_id for c in fr.frontier}
        by_handle = {c.handle: c for c in (*fr.frontier, *fr.dominated)}
        for row in rows:
            c = by_handle.get(row["design"])
            row["PASS-only"] = "★" if c and c.ref_id in pass_ids else ""
            row["PASS+WARN"] = "★" if c and c.ref_id in combined_ids else ""
        assurance_cols = ["PASS-only", "PASS+WARN"]
    else:
        assurance_cols = []
    # The validity column exists only when some candidate carries the
    # stamp — a quest that never opted into the window objectives gets a
    # bit-identical leaderboard.
    if any(r.get("validity") for r in rows):
        validity_col = ["validity"]
    else:
        validity_col = []
        for r in rows:
            r.pop("validity", None)
    if fr.run_point_objectives or any(
        r.get("env_limiting") or r.get("env_footing") for r in rows
    ):
        env_cols = ["env_limiting", "env_footing"]
    else:
        env_cols = []
        for r in rows:
            r.pop("env_limiting", None)
            r.pop("env_footing", None)
    # The engine column (gr770579) exists only when some row carries a
    # stamped engine version, like ``validity``: older quests stay bit-identical.
    if any(r.get("engine") for r in rows):
        engine_col = ["engine"]
    else:
        engine_col = []
        for r in rows:
            r.pop("engine", None)
    schema = [
        "design",
        "name",
        "tier",
        *col_keys,
        "$/rate",
        "band",
        "trusted",
        *assurance_cols,
        "graduated",
        *validity_col,
        *env_cols,
        *engine_col,
        "quality",
    ]
    return rows, schema


def leaderboard_display(row: Mapping[str, Any], col: str) -> Any:
    """The agent-table display value for one :func:`leaderboard` cell: raw
    measures formatted ``:g`` with ``≈`` when the column is in the row's
    ``_untrusted`` list, a missing measure as ``—``. Formatting lives here
    (render time), never in the row — the table lens filters, sorts and
    aggregates the stored numbers (gr592637 review). Non-numeric cells pass
    through untouched."""
    v = row.get(col)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return v if v is not None else "—"
    s = f"{v:g}"
    return f"≈{s}" if col in row.get("_untrusted", ()) else s


def _lazy_geom_hash_c(store: Store, s: Any, *, stamp: bool = True) -> str | None:
    """Backfill ``meta.geom_hash_c`` for a candidate structure minted before
    the periodic-symmetry canonical hash existed: load its scene, compute
    the hash (:func:`precis.structure.canonical.geom_hash_c`), and stamp it
    back (:meth:`Store.stamp_ref_meta`) so the backfill happens once per
    structure — every later read (this one's own in-memory ``s.meta``
    included) sees the stamped value with no further scene load. Never
    raises: a load/hash/stamp failure logs at debug and falls back to
    ``None`` (the caller drops to the legacy absolute-position
    ``geom_hash``). ``stamp=False`` still loads and computes the hash (and
    updates this read's own ``s.meta``) but skips the write — the read-only
    contract behind :func:`quest_frontier`'s ``dry_run``.
    """
    from precis.structure.canonical import geom_hash_c

    try:
        scene, _handles = store.structure_load(s.id)
        chc = geom_hash_c(scene)
    except Exception:
        log.debug(
            "_flag_geom_duplicates: geom_hash_c backfill failed for %s",
            s.id,
            exc_info=True,
        )
        return None
    if stamp:
        try:
            store.stamp_ref_meta(s.id, {"geom_hash_c": chc})
        except Exception:
            log.debug(
                "_flag_geom_duplicates: geom_hash_c stamp failed for %s",
                s.id,
                exc_info=True,
            )
    meta = getattr(s, "meta", None)
    if isinstance(meta, dict):
        meta["geom_hash_c"] = chc  # so _flag_energy_twins sees it too, same read
    return chc


def _flag_geom_duplicates(
    store: Store,
    candidates: Sequence[Candidate],
    structures: Sequence[Any],
    *,
    stamp: bool = True,
) -> None:
    """Flag a later-created candidate that shares its geometry hash with an
    earlier one — a proposer re-discovering the same material under a new
    name. Prefers the periodic-symmetry-invariant ``meta.geom_hash_c``
    (:func:`precis.structure.canonical.geom_hash_c`, stamped at candidate
    creation — :func:`precis.quest.compute._ensure_candidate_detail`) over
    the legacy absolute-position ``meta.geom_hash``
    (:func:`precis.quest.compute._geom_hash`), so a translation/rotation/
    mirror twin groups with the earlier candidate despite differing raw
    coordinates. A structure minted before the canonical hash existed gets
    it lazily backfilled here (:func:`_lazy_geom_hash_c`), falling back to
    the legacy hash only if the backfill fails. **Non-exclusionary**:
    ``flags['duplicate_of']`` is display-only (the earlier candidate's
    handle); the flagged candidate still ranks normally. Mutates
    ``candidates`` in place (``Candidate.flags`` is a plain dict on an
    otherwise-frozen dataclass). ``stamp=False`` keeps the backfill
    in-memory only — see :func:`quest_frontier`'s ``dry_run``.
    """
    by_id = {c.ref_id: c for c in candidates}
    seen: dict[str, str] = {}  # hash -> first-seen handle
    for s in sorted(structures, key=lambda s: s.id):
        meta = getattr(s, "meta", None) or {}
        gh = meta.get("geom_hash_c")
        if not isinstance(gh, str) or not gh:
            gh = _lazy_geom_hash_c(store, s, stamp=stamp)
        if not isinstance(gh, str) or not gh:
            gh = meta.get("geom_hash")
        if not isinstance(gh, str) or not gh:
            continue
        c = by_id.get(s.id)
        if c is None:
            continue
        first = seen.get(gh)
        if first is None:
            seen[gh] = c.handle
        else:
            c.flags["duplicate_of"] = first


def _flag_energy_twins(
    candidates: Sequence[Candidate], structures: Sequence[Any]
) -> None:
    """Flag a later candidate whose relaxed energy lands within
    :data:`_ENERGY_TWIN_EPS` of an earlier one of the SAME composition but
    a DIFFERENT ``geom_hash_c`` — two nominally-distinct starting
    geometries that converged to the same (or symmetry-equivalent) minimum,
    a degeneracy the geometry hash alone can't see (it only catches
    duplicates at the *input* geometry, not post-relax convergence).

    Composition is never re-materialised here — no per-candidate scene load
    in a loop. ``atom_cost`` (stamped on ``meta`` at candidate creation from
    the composition, :func:`precis.quest.compute._stamp_atom_cost`) is a
    pure function of element counts and already rides on every
    :class:`Candidate` via ``measures`` — an exact match is a cheap,
    reliable composition proxy over data already loaded for the frontier.
    A candidate missing ``atom_cost`` is simply not grouped (the
    composition dict itself isn't stamped anywhere
    :func:`_candidate_from_structure` reads, so grouping on it directly
    would need a fresh scene load per candidate).

    Display-only: sets ``flags['energy_twin_of']`` on the later candidate
    (the earlier one's handle); ranking/dominance/geom-dup flagging are
    untouched. Call this AFTER :func:`_flag_geom_duplicates` (same call
    sites) so any lazily-backfilled ``geom_hash_c`` is already in ``meta``.
    """
    hash_by_id = {
        s.id: (getattr(s, "meta", None) or {}).get("geom_hash_c") for s in structures
    }
    # `Candidate.measures` is already `dict[str, float]` (`_numeric` filtered
    # at `_candidate_from_structure` time, bools included) — a plain
    # ``is not None`` is enough here.
    by_cost: dict[float, list[Candidate]] = {}
    for c in candidates:
        cost = c.measures.get("atom_cost")
        if cost is None:
            continue
        by_cost.setdefault(round(cost, 6), []).append(c)

    for group in by_cost.values():
        seen: list[Candidate] = []
        for c in sorted(group, key=lambda c: c.ref_id):
            energy = c.measures.get("energy")
            if energy is not None:
                gh = hash_by_id.get(c.ref_id)
                for prior in seen:
                    prior_energy = prior.measures.get("energy")
                    prior_gh = hash_by_id.get(prior.ref_id)
                    # Both hashes must be KNOWN and different — a missing
                    # stamp (backfill failure) is "unknown geometry", not
                    # "different geometry", and must not fire the flag.
                    if (
                        prior_energy is not None
                        and abs(energy - prior_energy) <= _ENERGY_TWIN_EPS
                        and gh is not None
                        and prior_gh is not None
                        and gh != prior_gh
                    ):
                        c.flags["energy_twin_of"] = prior.handle
                        break
            seen.append(c)


def _candidate_lineage_markers(store: Store, c: Candidate) -> list[str]:
    """Trust/ruled-out/dup markers for one candidate's frontier-tree line."""
    markers: list[str] = []
    ruled = next(
        (str(t) for t in store.tags_for(c.ref_id) if str(t).startswith("ruled-out:")),
        None,
    )
    if ruled is not None:
        markers.append(ruled)
    if assurance_note(c):
        markers.append(assurance_note(c))
    elif c.flags.get("barrier_trusted") is False:
        markers.append("untrusted")
    dup_of = c.flags.get("duplicate_of")
    if dup_of:
        markers.append(f"dup-of {dup_of}")
    twin_of = c.flags.get("energy_twin_of")
    if twin_of:
        markers.append(f"energy-twin {twin_of}")
    if not c.converged and not ruled:
        markers.append("unconverged")
    return markers


def _candidate_key_measure(c: Candidate) -> str:
    """The candidate's headline measure for the frontier-tree line — the
    quest hub's own axis pick (:data:`PARETO_X_MEASURE`, the barrier) when
    present, else the default objective (:data:`PARETO_Y_MEASURE`, energy).

    Tier-ladder UX item 4: when the candidate's CANONICAL barrier came from a
    verify-tier pathway that superseded an earlier parked(neb)-tier one
    (``flags['barrier_fidelity'] == 'verify'`` + a kept ``barrier_screen`` —
    :func:`precis.quest.compute._canonicalize_barrier`), show the
    screen→verify delta itself (``"screen 0.84 → verified 0.96"``) in place
    of the single barrier figure — the headline calibration signal, not just
    the latest number.
    """
    screen = c.flags.get("barrier_screen")
    verified = c.measures.get(PARETO_X_MEASURE)
    if (
        c.flags.get("barrier_fidelity") == "verify"
        and screen is not None
        and verified is not None
    ):
        return f"screen {screen:g} → verified {verified:g}"
    v = c.measures.get(PARETO_X_MEASURE)
    label = PARETO_X_LABEL
    if v is None:
        v = c.measures.get(PARETO_Y_MEASURE)
        label = PARETO_Y_LABEL
    if v is None:
        return "no measure yet"
    return f"{label}={v:g}"


def render_frontier_tree(store: Store, quest_id: int) -> str:
    """Render the quest's candidate lineage as an indented markdown tree —
    the CODE-regenerated ``meta.pinned='frontier-tree'`` dossier chunk
    (:func:`precis.quest.dossier.update_frontier_tree`).

    Roots are candidates with no resolved ``derived-from`` parent among this
    quest's own candidate set (a link to something outside it — e.g. an
    ancestor design from a prior quest — does not count as in-tree lineage);
    each child nests one level under its parent. One line per candidate:
    name/handle, its key measure (:func:`_candidate_key_measure`), and any
    trust/ruled-out/dup markers (:func:`_candidate_lineage_markers`). Pure
    read over data :func:`quest_frontier` already loads — no new query shape,
    just a different assembly (a tree instead of a Pareto split).
    """
    from precis.quest.gaps import _live_servers

    structures = [s for s in _live_servers(store, quest_id) if s.kind == "structure"]
    if not structures:
        return "_(No candidates yet.)_\n"

    candidates = {s.id: _candidate_from_structure(store, s) for s in structures}
    from precis.quest.compute import _pinned_network_basis

    apply_network_demotion(
        list(candidates.values()), _pinned_network_basis(store, quest_id)
    )
    _flag_geom_duplicates(store, list(candidates.values()), structures)
    _flag_energy_twins(list(candidates.values()), structures)
    _apply_rubric_composite(
        list(candidates.values()), _rubric_composite_for(store, quest_id)
    )

    # child ref_id -> parent ref_id, restricted to this quest's own candidates
    # (`derived-from` is child -> parent, the same relation
    # StructureHandler.derive uses).
    parent_of: dict[int, int] = {}
    for sid in candidates:
        for link in store.links_for(sid, direction="out", relation="derived-from"):
            if link.dst_ref_id in candidates:
                parent_of[sid] = int(link.dst_ref_id)
                break
    children: dict[int, list[int]] = {}
    for child, parent in parent_of.items():
        children.setdefault(parent, []).append(child)
    roots = sorted(sid for sid in candidates if sid not in parent_of)

    lines: list[str] = []

    def _render(sid: int, depth: int) -> None:
        c = candidates[sid]
        markers = _candidate_lineage_markers(store, c)
        marker_s = f" [{', '.join(markers)}]" if markers else ""
        lines.append(
            f"{'  ' * depth}- {c.name} [{c.handle}]: "
            f"{_candidate_key_measure(c)}{marker_s}"
        )
        for child_id in sorted(children.get(sid, [])):
            _render(child_id, depth + 1)

    for rid in roots:
        _render(rid, 0)
    return "\n".join(lines) + "\n"


def quest_frontier(
    store: Store,
    quest_id: int,
    *,
    objectives: list[tuple[str, str]] | None = None,
    strict: bool = False,
    dry_run: bool = False,
) -> FrontierResult:
    """The Pareto frontier over the quest's candidate `structure` servers.

    ``pareto_split`` itself is untouched (still the strict confirmed split —
    :mod:`precis.quest.graduate`'s belt-and-suspenders gate and the generic
    (non-quest) reuse in :mod:`precis.utils.llm.policy` both read exactly
    that). This function additionally lifts any measured-but-unconfirmed
    candidate out of ``pareto_split``'s ``unevaluated`` into
    ``FrontierResult.provisional`` (:func:`_provisional_split`) — quest-
    specific (it reads the ``barrier_trusted``/``*_untrusted_value`` flags
    :func:`_candidate_from_structure` stamps), so it lives here rather than
    in the generic splitter.

    ``strict=True`` ignores the rubric's ``optional`` axis flags
    (:func:`_optional_objectives_for`): every declared rubric objective is
    required. The automatic environment fraction stays optional.
    Graduation (:mod:`precis.quest.graduate`) uses it — a candidate whose
    selectivity was never measured may rank on the working frontier so the
    ladder can promote it, but it must not graduate to a real-world
    experiment on a worst-case placeholder.

    The environment-space ranking rule (slab-environment-optimizer spec,
    decision F 2026-11-13): when the quest declares a non-empty
    ``meta.environment_space`` (:func:`precis.quest.environment_space.
    declares_environment_space`) and the caller passed no explicit
    ``objectives``, ``env_best`` REPLACES the run-point objectives — it
    does not join them. A candidate is env-ranked when, after
    :func:`apply_network_demotion`, its measures carry ``env_best_J``;
    with at least one env-ranked candidate the frontier/dominated bands
    come from :data:`ENV_OBJECTIVES` over that cohort alone, while every
    other candidate falls back to the run-point cohort
    (:func:`_env_frontier`, each labelled :data:`_RUN_POINT_REASON`).
    With none, the result is exactly the run-point split below. Every
    candidate gets ``flags['rank_basis']`` — ``"env_best"`` or
    ``"run_point"``. Every other quest is unchanged.

    The env cohort is equal-footing only: the pinned basis is a
    version+template pair, so :func:`_env_footing_demotion` first demotes
    any env measure stamped under an incompatible environment/digest/tpd
    basis — and any env measure with no stamped basis at all
    (unprovenanced; env values have no legacy) — such a slab falls back
    to the run-point cohort rather than rank its J against an
    incommensurate or unverifiable one.

    ``dry_run=True`` computes the identical result without the lazy
    ``geom_hash_c`` meta backfill — the hash is still loaded, computed
    and used for duplicate-flagging, it is just never stamped — for
    readers that must not write (the MCP ``view='tick-dryrun'`` preview,
    gr681306).
    """
    from precis.quest.environment_space import declares_environment_space
    from precis.quest.gaps import _live_servers

    objs = objectives or _objectives_for(store, quest_id)
    env_space = False
    if objectives is None:
        quest_ref = store.get_ref(kind="quest", id=quest_id)
        env_space = declares_environment_space(
            quest_ref.meta if quest_ref is not None else None
        )
    structures = [s for s in _live_servers(store, quest_id) if s.kind == "structure"]
    runs = store.structure_runs_many([int(s.id) for s in structures])
    candidates = [
        _candidate_from_structure(store, s, runs=runs[int(s.id)]) for s in structures
    ]
    from precis.quest.compute import _pinned_network_basis

    # Env footing comes from eligible J stamps. Keep those stamps out of
    # the run-point reference and legacy diagnostics.
    env_keys = frozenset(_ENV_BASIS_KEYS)
    uses_env = env_space or any(key in env_keys for key, _ in objs)
    apply_network_demotion(
        candidates,
        _pinned_network_basis(store, quest_id),
        exclude_from_reference=env_keys if env_space else frozenset(),
        ignore_keys=frozenset() if uses_env else env_keys,
    )
    _flag_geom_duplicates(store, candidates, structures, stamp=not dry_run)
    _flag_energy_twins(candidates, structures)
    _apply_rubric_composite(candidates, _rubric_composite_for(store, quest_id))
    optional = frozenset() if strict else _optional_objectives_for(store, quest_id)
    if strict:
        candidates = [
            c for c in candidates if c.flags.get("barrier_assurance") != "WARN"
        ]
    if env_space:
        _env_footing_demotion(candidates)
        for c in candidates:
            c.flags["rank_basis"] = (
                "env_best" if c.measures.get("env_best_J") is not None else "run_point"
            )
        env_cohort = [c for c in candidates if c.flags["rank_basis"] == "env_best"]
        run_cohort = [c for c in candidates if c.flags["rank_basis"] == "run_point"]
        if env_cohort:
            return _env_frontier(env_cohort, run_cohort, objs, optional=optional)
    result = pareto_split(candidates, objs, optional=optional)
    provisional, still_unevaluated = _provisional_split(
        [*result.frontier, *result.dominated],
        result.unevaluated,
        objs,
        optional=optional,
    )
    if env_space:
        return replace(
            result,
            provisional=provisional,
            unevaluated=still_unevaluated,
            run_point_objectives=objs,
        )
    return replace(result, provisional=provisional, unevaluated=still_unevaluated)


__all__ = [
    "DEFAULT_OBJECTIVES",
    "ENV_OBJECTIVES",
    "NETWORK_DEPENDENT_KEYS",
    "PARETO_X_LABEL",
    "PARETO_X_MEASURE",
    "PARETO_Y_LABEL",
    "PARETO_Y_MEASURE",
    "TIER_GLYPH",
    "Candidate",
    "FrontierResult",
    "FrontierScatter",
    "LadderRow",
    "ProvisionalCandidate",
    "apply_network_demotion",
    "axis_label_for",
    "better_arrow_for",
    "build_frontier_scatter",
    "candidate_trusted",
    "current_network_basis",
    "evidence_ladder",
    "leaderboard",
    "pareto_split",
    "plot_axes_for",
    "quest_frontier",
    "render_frontier_tree",
    "same_correction_policy",
    "same_network_basis",
    "viridis_color",
]
