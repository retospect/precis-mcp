"""Bolted-joint load sharing — how a joint's declared load divides
across its bolts (gr827329, the structural-solution-space follow-on to
me688688).

A ``screw``-mechanism connect names ONE bolt; a bolted *joint* is the
set of screw connects whose stacks clamp the same members — the connect
gives each bolt its place, the walked stack tells the grouping. The
joint was until now one rigid connection with a load on it and no
answer for where the load goes. This module distributes the pooled
connect-declared load (``objectives.force``/``torque``) across the
group's bolts by **position** and **stiffness**, and reports each
bolt's shear, tension and margin — the classic elastic bolt-group
analysis (Shigley ch. 8), run per group, honestly scoped:

- **Group**: every screw connect whose walked stack pierces the same
  set of member blocks (nuts/washers are the bolt's own hardware and do
  not set the group; a foreign stack is a different joint).
- **Position**: bolt offsets from the stiffness centroid drive the
  eccentric terms — a moment about the joint normal lands as in-plane
  shear ∝ radius, an in-plane (overturning) moment as axial tension ∝
  distance from the pivot axis. A declared force acts at the bolt
  whose connect carries it, so an off-centre declaration makes its own
  eccentricity rather than needing a second field.
- **Stiffness**: ``params.rate`` weights a bolt's share of everything —
  direct shear, direct tension and both eccentric terms. Any bolt
  without a rate pulls the whole group back to equal shares, which is
  noted rather than guessed.
- **Preload**: ``params.preload`` is the bolt's installed tension; an
  external axial share ``T`` splits on the joint diagram —
  ``ΔF_bolt = Φ·T`` with ``Φ = k_b/(k_b + k_m)`` — so ``member_rate``
  (the clamped stack's compressive stiffness) is what separates "the
  bolt sees it" from "the clamp loses it". Undeclared, the bolt is
  conservatively assigned the whole share (Φ = 1) and separation is
  reported uncheckable rather than silently fine.
- **Margin**: per bolt vs its declared ``shear_capacity`` and
  ``tension_capacity`` (newtons). Undeclared capacities leave the
  margin open — reported as absent, never a fabricated pass.

What this is not: a friction-grip check (a slip-critical joint is the
members' business, not the bolts'), a prying model (the tension side's
lever ratio wants the flange's shape, which the member walk does not
have), or a fatigue check (``cycles`` stays descriptive). The numbers
here are the elastic-sharing ones a first-pass joint design is built
on; where a bolt carries the group alone (``J = 0``, a single bolt, or
a pattern with no spread about an axis) the undistributed part is said
out loud rather than dropped into the nearest bolt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from precis_se.validate import ValidationIssue

if TYPE_CHECKING:
    from precis_se.fasten import FastenResult

#: Relative cutoff for the pattern's squared spread and the pooled moment.
_RANK_RTOL = 1e-12


@dataclass
class BoltShare:
    """One bolt's share of its group's pooled load.

    ``shear_n`` is the resultant in-plane load the bolt reacts (direct
    share + torsion about the joint normal); ``tension_n`` is the bolt's
    axial tension after the preload split (``preload + Φ·T_ext``).
    Margins are ``capacity − load`` in newtons, ``None`` where the
    capacity was never declared — absence, not a pass. ``clamped`` says
    whether the member still holds the interface shut at this bolt's
    share; ``None`` when the member rate or the preload needed to answer
    is undeclared."""

    subject: str
    fastener: str | None
    #: bolt axis origin (head bearing face), world frame — its place in
    #: the pattern.
    position: list[float]
    #: the bolt's stiffness share of the group (k_i/Σk; 1/n when the
    #: group falls back to equal shares).
    weight: float
    shear_n: float
    #: external axial share at this bolt, before preload (signed;
    #: positive pulls the joint apart along the group normal).
    tension_share_n: float
    #: bolt axial tension after the joint-diagram split, preload + Φ·T.
    tension_n: float
    shear_margin_n: float | None = None
    tension_margin_n: float | None = None
    #: member clamp left at this bolt's share (preload − (1−Φ)·T),
    #: ``None`` when uncheckable. Negative means the interface opened.
    clamp_margin_n: float | None = None
    findings: list[ValidationIssue] = field(default_factory=list)


@dataclass
class BoltGroup:
    """One bolted joint: the members clamped, the pooled declared load
    moved to the stiffness centroid, and each bolt's share of it."""

    members: list[str]
    centroid: list[float]
    #: the group normal — sign-aligned mean of the bolt axes.
    axis: list[float]
    #: pooled ``objectives.force`` over the group's connects, world frame.
    force: list[float]
    #: pooled moment about the centroid — declared torques plus the
    #: moment of each declared force acting at its own bolt.
    moment: list[float]
    bolts: list[BoltShare]
    #: honest-absence notes — what was assumed or left unchecked, once
    #: per group rather than once per bolt.
    notes: list[str] = field(default_factory=list)
    #: group-level findings (a moment the pattern cannot distribute).
    findings: list[ValidationIssue] = field(default_factory=list)


def _vec3(raw: Any) -> np.ndarray | None:
    """A finite 3-vector out of an objectives value, else ``None``."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        return None
    try:
        vec = np.asarray([float(v) for v in raw], dtype=float)
    except (TypeError, ValueError):
        return None
    return vec if np.all(np.isfinite(vec)) else None


def _plane_basis(axis: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """An orthonormal ``(u, v)`` spanning the plane ⊥ ``axis``."""
    ref = np.array([1.0, 0.0, 0.0])
    if abs(float(axis @ ref)) > 0.9:
        ref = np.array([0.0, 1.0, 0.0])
    u = ref - (ref @ axis) * axis
    u /= np.linalg.norm(u)
    return u, np.cross(axis, u)


def _share_one(
    members: tuple[str, ...], results: list[FastenResult]
) -> BoltGroup | None:
    """The pooled load of one member-set's screw connects, distributed.

    ``None`` when no connect in the group declares a load — absence is
    not a finding (the complementarity bridge's posture): a joint nobody
    asked anything of has nothing to report."""
    force = np.zeros(3)
    torques = np.zeros(3)
    loaded = False
    for res in results:
        objectives = res.objectives
        f = _vec3(objectives.get("force"))
        t = _vec3(objectives.get("torque"))
        if f is None and t is None:
            continue
        loaded = True
        if f is not None:
            force += f
        if t is not None:
            torques += t
    if not loaded:
        return None

    axes = np.asarray([res.axis for res in results], dtype=float)
    # Bolts driven from opposite faces are still one joint — flip each
    # axis to agree with the first so the mean is the normal, not ~0.
    axes *= np.where(axes @ axes[0] >= 0.0, 1.0, -1.0)[:, None]
    z_hat = axes.mean(axis=0)
    z_hat /= np.linalg.norm(z_hat)

    rates = np.asarray(
        [float(res.params.get("rate") or 0.0) for res in results], dtype=float
    )
    weighted = bool(np.all(rates > 0.0))
    w = (
        rates / float(rates.sum())
        if weighted
        else np.full(len(results), 1.0 / len(results))
    )

    positions = np.asarray([res.origin for res in results], dtype=float)
    offsets = positions - positions[0]
    centroid_offset = w @ offsets
    centroid = positions[0] + centroid_offset
    r = offsets - centroid_offset
    r_perp = r - np.outer(r @ z_hat, z_hat)

    # The pooled wrench about the centroid: declared torques, plus each
    # declared force acting at its own bolt's place in the pattern.
    moment = torques.copy()
    for res, arm in zip(results, r, strict=True):
        f = _vec3(res.objectives.get("force"))
        if f is not None:
            moment += np.cross(arm, f)

    f_ax = float(force @ z_hat)
    f_sh = force - f_ax * z_hat
    m_z = float(moment @ z_hat)
    m_perp = moment - m_z * z_hat

    u, v = _plane_basis(z_hat)
    r2 = np.column_stack([r_perp @ u, r_perp @ v])
    m2 = np.array([m_perp @ u, m_perp @ v])
    # An overturning moment about axis ê loads bolts in tension ∝ their
    # distance along ê⊥ — the couple is the moment rotated a quarter
    # turn in the plane (a bolt tension t·ẑ at r reacts t·(r×ẑ), whose
    # (u,v) coords are (r_v, −r_u)).
    jt_m2 = np.array([-m2[1], m2[0]])
    # Stiffness-weighted pattern inertia (torsion polar + tension plane
    # second moment). Its null eigvecs are the directions the pattern
    # cannot resist: a concentric group takes no torsion, a collinear
    # one no overturning about its line.
    polar = float(np.sum(w * np.sum(r_perp * r_perp, axis=1)))
    inertia = (r2 * w[:, None]).T @ r2
    eigvals, eigvecs = np.linalg.eigh(inertia)
    span = np.ptp(offsets, axis=0)
    inertia_tol = _RANK_RTOL * float(span @ span)
    moment_tol = _RANK_RTOL * float(np.linalg.norm(moment))
    can_react_torsion = polar > inertia_tol
    active_axes = eigvals > inertia_tol

    undistributed: list[str] = []
    if not can_react_torsion and abs(m_z) > moment_tol:
        undistributed.append(
            f"{m_z:g} N·m about the joint normal — the pattern has no "
            "spread to react it (concentric bolts)"
        )
    m_res = np.zeros(2)
    for k in (0, 1):
        e = eigvecs[:, k]
        if not active_axes[k]:
            m_res += (jt_m2 @ e) * e
    if np.linalg.norm(m_res) > moment_tol:
        undistributed.append(
            f"{np.linalg.norm(m_res):g} N·m of overturning — the pattern "
            "has no spread in that direction to carry it (collinear "
            "bolts; the interface bears it, not this analysis)"
        )

    notes: list[str] = []
    findings: list[ValidationIssue] = []
    if undistributed:
        findings.append(
            ValidationIssue(
                rule="bolt_moment_undistributed",
                subject=results[0].subject,
                detail=(
                    f"the {'+'.join(members)} joint's declared moment does "
                    "not all reach bolts: " + " · ".join(undistributed)
                ),
                severity="warn",
            )
        )
    if not weighted:
        notes.append(
            "equal shares — 'rate' is undeclared on at least one bolt, so "
            "the load is split evenly rather than by stiffness (declare "
            "joint params.rate to weight it)"
        )
    no_member = [
        r.fastener or r.subject for r in results if "member_rate" not in r.params
    ]
    if no_member:
        notes.append(
            "no 'member_rate' on "
            + ", ".join(sorted(no_member))
            + " — the clamped members' stiffness is undeclared, so those "
            "bolts carry their whole axial share (Φ = 1, conservative "
            "for the bolt; joint separation is uncheckable)"
        )
    no_preload = [r.fastener or r.subject for r in results if "preload" not in r.params]
    if no_preload:
        notes.append(
            "no 'preload' on "
            + ", ".join(sorted(no_preload))
            + " — no clamp reserve; every tensile newton lands on the "
            "bolt directly"
        )

    bolts: list[BoltShare] = []
    for i, res in enumerate(results):
        params = res.params
        shear_vec = w[i] * f_sh
        if can_react_torsion:
            shear_vec = shear_vec + (m_z * w[i] / polar) * np.cross(z_hat, r_perp[i])
        shear_n = float(np.linalg.norm(shear_vec))

        t_moment = 0.0
        for k in (0, 1):
            if active_axes[k]:
                t_moment += (
                    w[i]
                    * float(r2[i] @ eigvecs[:, k])
                    * float(jt_m2 @ eigvecs[:, k])
                    / eigvals[k]
                )
        t_ext = w[i] * f_ax + t_moment

        k_b = float(params.get("rate") or 0.0)
        k_m = params.get("member_rate")
        phi = k_b / (k_b + float(k_m)) if k_m is not None and k_b > 0.0 else 1.0
        preload = float(params.get("preload") or 0.0)
        tension_n = preload + phi * t_ext

        share = BoltShare(
            subject=res.subject,
            fastener=res.fastener,
            position=[float(x) for x in positions[i]],
            weight=float(w[i]),
            shear_n=shear_n,
            tension_share_n=t_ext,
            tension_n=tension_n,
        )

        cap = params.get("shear_capacity")
        if cap is not None:
            share.shear_margin_n = float(cap) - shear_n
            if share.shear_margin_n < 0.0:
                share.findings.append(
                    ValidationIssue(
                        rule="bolt_shear_overload",
                        subject=res.subject,
                        detail=(
                            f"{res.fastener or res.subject} carries "
                            f"{shear_n:g} N in shear against a "
                            f"{float(cap):g} N shear_capacity — "
                            f"{-share.shear_margin_n:g} N over "
                            "(position + pooled load, joint params)"
                        ),
                        severity="warn",
                        measured=shear_n,
                        expected=float(cap),
                        unit="N",
                        requirement="max",
                        threshold_name="shear_capacity",
                    )
                )
        cap = params.get("tension_capacity")
        if cap is not None:
            share.tension_margin_n = float(cap) - tension_n
            if share.tension_margin_n < 0.0:
                share.findings.append(
                    ValidationIssue(
                        rule="bolt_tension_overload",
                        subject=res.subject,
                        detail=(
                            f"{res.fastener or res.subject} holds "
                            f"{tension_n:g} N of tension (preload "
                            f"{preload:g} N + Φ·share "
                            f"{phi * t_ext:g} N) against a "
                            f"{float(cap):g} N tension_capacity — "
                            f"{-share.tension_margin_n:g} N over"
                        ),
                        severity="warn",
                        measured=tension_n,
                        expected=float(cap),
                        unit="N",
                        requirement="max",
                        threshold_name="tension_capacity",
                    )
                )
        if k_m is not None and "preload" in params:
            share.clamp_margin_n = preload - (1.0 - phi) * t_ext
            if share.clamp_margin_n < 0.0:
                share.findings.append(
                    ValidationIssue(
                        rule="bolt_joint_separation",
                        subject=res.subject,
                        detail=(
                            f"{res.fastener or res.subject}'s axial share "
                            f"{t_ext:g} N spends the clamp its "
                            f"{preload:g} N preload bought "
                            f"(member share {(1.0 - phi) * t_ext:g} N) — "
                            f"the interface opens; from here the bolt "
                            "carries the whole share"
                        ),
                        severity="warn",
                        measured=-share.clamp_margin_n,
                        unit="N",
                        threshold_name="clamp reserve",
                    )
                )
        bolts.append(share)

    return BoltGroup(
        members=list(members),
        centroid=[float(x) for x in centroid],
        axis=[float(x) for x in z_hat],
        force=[float(x) for x in force],
        moment=[float(x) for x in moment],
        bolts=bolts,
        notes=notes,
        findings=findings,
    )


def bolt_groups(results: list[FastenResult]) -> list[BoltGroup]:
    """Every bolted joint in the fasten pass, load-shared.

    Groups the ``screw``-mechanism results by their clamped-member set
    and distributes each group's pooled declared load. Pure over the
    results — the stacks and poses were already measured, so nothing
    here walks geometry twice. Skipped results (``why_not`` — no
    fastener, an axis through nothing) group with nobody; a joint that
    declares no load yields no group at all."""
    by_members: dict[tuple[str, ...], list[FastenResult]] = {}
    for res in results:
        if res.mechanism != "screw" or res.why_not is not None or not res.members:
            continue
        if res.origin is None or res.axis is None:
            continue
        members = tuple(sorted({m.block for m in res.members if m.form is None}))
        if not members:
            continue
        by_members.setdefault(members, []).append(res)
    groups = [
        grp
        for members in sorted(by_members)
        if (grp := _share_one(members, by_members[members])) is not None
    ]
    return groups
