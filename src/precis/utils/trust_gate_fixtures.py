"""Hidden trust-gate fixtures (gr593140) — known-verdict cases the gate
is replayed against, independent of the code that runs it.

The tutorial's independence check: an agent's tests share its
assumptions, so the gate is verified against fixture cases it did not
write — here one known-pass and one known-fail case, blessed under a
ruling. Each case carries the engine pin it was blessed under:
:func:`verify_fixtures` checks the installed version and grades fixed
endpoint energies before replaying the gate, so an engine pin change
cannot pass silently — re-blessing
under a new pin is a ruling-path edit of THIS module together with the
fixtures. Both entry points also regrade the endpoint records under the
tolerance they are handed (at land, the live ruling), so a ruling that
flips a blessed case turns the replay red instead of passing on the
stored 0.05 eV verdicts. ``scripts/trust-gate-fixtures`` runs the check
against the live pin; the gr593140 follow-up adds this module, the gate
code and the pin check to ``lanes.HUMAN_ONLY_PATHS`` so only a human can
edit them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

from precis.utils import trust_gate

#: The engine pin the expectations below were blessed under — kept equal
#: to ``deploy/group_vars/all.yml``'s ``autocatpath_min_version``: the
#: pin-bump step runs the verify script, and a pin bump with no
#: re-blessed fixture is a red check, not a silent pass.
BLESSED_PIN = "0.51.1"
#: The ruling that blessed the expected verdicts.
BLESSED_UNDER = "gr593140"


@dataclasses.dataclass(frozen=True)
class FixtureCase:
    """One known-verdict case: the stored-record input and the outcome
    the gate must reproduce under the blessed pin."""

    name: str
    pin: str
    endpoint_energies_ev: tuple[float, ...]
    records: tuple[dict[str, Any], ...]
    results: dict[str, Any]
    expected_blocked: tuple[str, ...]
    expected_seed_blocker: str | None
    blessed_under: str


_ROUTE = {"route_steps": ["A->B"]}

# The nonzero deltas bracket the approved 50 meV threshold so the replay
# detects drift even when the engine leaves its tolerance unstamped.
_FIXTURES: tuple[FixtureCase, ...] = (
    FixtureCase(
        name="known-pass: two agreeing seeds, no fatal fails",
        pin=BLESSED_PIN,
        endpoint_energies_ev=(0.049, 0.0),
        records=(
            {
                "id": "kp-agree-s0",
                "check": "endpoint_agreement",
                "verdict": "pass",
                "severity": "fatal",
                "state": "A",
                "seed": 0,
                "engine": BLESSED_PIN,
                "evidence": {"tol_eV": 0.05, "delta_meV": 49},
            },
            {
                "id": "kp-agree-s1",
                "check": "endpoint_agreement",
                "verdict": "pass",
                "severity": "fatal",
                "state": "A",
                "seed": 1,
                "engine": BLESSED_PIN,
                "evidence": {"tol_eV": 0.05, "delta_meV": 0},
            },
            {
                "id": "kp-neb-s0",
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "info",
                "step": "A->B",
                "seed": 0,
                "engine": BLESSED_PIN,
            },
            {
                "id": "kp-neb-s1",
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "info",
                "step": "A->B",
                "seed": 1,
                "engine": BLESSED_PIN,
            },
        ),
        results=_ROUTE,
        expected_blocked=(),
        expected_seed_blocker=None,
        blessed_under=BLESSED_UNDER,
    ),
    FixtureCase(
        name="known-fail: two seeds with a fatal endpoint disagreement",
        pin=BLESSED_PIN,
        endpoint_energies_ev=(0.051, 0.0),
        records=(
            {
                "id": "kf-agree-s0",
                "check": "endpoint_agreement",
                "verdict": "fail",
                "severity": "fatal",
                "state": "A",
                "seed": 0,
                "engine": BLESSED_PIN,
                "evidence": {"tol_eV": 0.05, "delta_meV": 51},
            },
            {
                "id": "kf-agree-s1",
                "check": "endpoint_agreement",
                "verdict": "pass",
                "severity": "fatal",
                "state": "A",
                "seed": 1,
                "engine": BLESSED_PIN,
                "evidence": {"tol_eV": 0.05, "delta_meV": 0},
            },
            {
                "id": "kf-neb-s0",
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "info",
                "step": "A->B",
                "seed": 0,
                "engine": BLESSED_PIN,
            },
        ),
        results=_ROUTE,
        expected_blocked=("kf-agree-s0",),
        expected_seed_blocker=None,
        blessed_under=BLESSED_UNDER,
    ),
)


def fixtures() -> tuple[FixtureCase, ...]:
    """The blessed cases — read-only for callers; changing them IS the
    re-bless (a ruling-path edit)."""
    return _FIXTURES


def _installed_endpoint_grader(pin: str) -> Callable[..., list[dict[str, Any]]]:
    from autocatpath import __version__, trust

    if __version__ != pin:
        raise ValueError(f"installed engine {__version__!r} does not match pin {pin!r}")
    return trust.endpoint_agreement


def _endpoint_signature(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("check"),
        record.get("state"),
        record.get("seed"),
        record.get("verdict"),
        record.get("severity"),
        (record.get("evidence") or {}).get("delta_meV"),
    )


def _grade_endpoints(case: FixtureCase) -> list[dict[str, Any]]:
    grade = _installed_endpoint_grader(case.pin)
    actual = grade(
        [
            {
                "check": "endpoint_identity",
                "state": "A",
                "seed": seed,
                "evidence": {"e_eV": energy, "fingerprint": "same-basin"},
            }
            for seed, energy in enumerate(case.endpoint_energies_ev)
        ]
    )
    expected = [r for r in case.records if r["check"] == "endpoint_agreement"]
    actual_by_seed = {r.get("seed"): r for r in actual}
    actual_verdicts = {
        seed: _endpoint_signature(r) for seed, r in actual_by_seed.items()
    }
    expected_verdicts = {r["seed"]: _endpoint_signature(r) for r in expected}
    if len(actual) != len(expected) or actual_verdicts != expected_verdicts:
        raise ValueError(
            f"engine graded {actual_verdicts!r}, expected {expected_verdicts!r}"
        )
    # The replay needs stable fixture IDs and pin stamps. Verdict and evidence
    # come from the grader, including an engine-stamped tolerance if present.
    return [
        {**actual_by_seed[r["seed"]], "id": r["id"], "engine": case.pin}
        if r["check"] == "endpoint_agreement"
        else r
        for r in case.records
    ]


def _regrade_endpoints(
    case: FixtureCase, records: list[dict[str, Any]], tol_eV: float
) -> list[dict[str, Any]]:
    """Regrade the case's ``endpoint_agreement`` records under ``tol_eV``.

    The stored verdicts were blessed under 0.05 eV; replaying them
    verbatim leaves the fixture blind to the tolerance — a live ruling
    that flips a real run would still pass the replay (gr593140 review).
    The fixture knows its endpoint energies, so each endpoint record is
    regraded against the case minimum under the caller's tolerance (at
    land, the live ruling): a ruling that flips a case turns the replay
    red and forces a re-bless. Builds new records — the blessed module
    constants are never mutated. An endpoint record whose seed does not
    index the fixture's energies cannot be regraded and fails closed.
    """
    energies = case.endpoint_energies_ev
    minimum = min(energies)
    out: list[dict[str, Any]] = []
    for record in records:
        if record.get("check") != "endpoint_agreement":
            out.append(record)
            continue
        seed = record.get("seed")
        if (
            not isinstance(seed, int)
            or isinstance(seed, bool)
            or not 0 <= seed < len(energies)
        ):
            raise ValueError(
                f"endpoint record {record.get('id')!r} has no seed indexing "
                "the fixture's endpoint energies — cannot regrade"
            )
        delta = energies[seed] - minimum
        out.append(
            {
                **record,
                "verdict": "fail" if delta > tol_eV else "pass",
                "evidence": {
                    **(record.get("evidence") or {}),
                    "e_eV": energies[seed],
                    "e_min_eV": minimum,
                    "delta_meV": round(delta * 1000, 1),
                    "tol_eV": tol_eV,
                },
            }
        )
    return out


def verify_fixtures(
    pin: str | None,
    *,
    tol_eV: float = 0.05,
    settings: trust_gate.GateSettings | None = None,
) -> list[dict[str, Any]]:
    """Grade fixed endpoints with the installed pin, regrade them under
    ``tol_eV`` (pass the live ruling), then replay the gate."""
    return _verify(pin, tol_eV, settings, _grade_endpoints)


def replay_approved_fixtures(
    pin: str | None,
    *,
    tol_eV: float = 0.05,
    settings: trust_gate.GateSettings | None = None,
) -> list[dict[str, Any]]:
    """Replay approved outcomes against live rulings at land.

    The pinned engine runs in the independent pin verifier's environment.
    Land consumes that verification and checks the current ruling settings
    from its own environment, which may still have the previous engine.
    Endpoint records are regraded under ``tol_eV`` — pass the live ruling
    (``trust_gate.endpoint_tol_ev()``) so a ruling that flips a blessed
    case turns this replay red instead of passing on stale verdicts.
    """
    return _verify(pin, tol_eV, settings, lambda case: list(case.records))


def _verify(
    pin: str | None,
    tol_eV: float,
    settings: trust_gate.GateSettings | None,
    records_for: Callable[[FixtureCase], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for case in _FIXTURES:
        if pin != case.pin:
            out.append(
                {
                    "case": case.name,
                    "ok": False,
                    "detail": (
                        f"pin mismatch: blessed under {case.pin} "
                        f"({case.blessed_under}), running {pin!r} — "
                        "re-bless the fixtures under a ruling before "
                        "trusting the gate on this engine"
                    ),
                }
            )
            continue
        try:
            records = _regrade_endpoints(case, records_for(case), tol_eV)
        except (ImportError, ValueError) as exc:
            out.append({"case": case.name, "ok": False, "detail": str(exc)})
            continue
        scope = trust_gate.route_scope(case.results)
        blocked = trust_gate.replay_barrier_gate(
            records, scope, engine=case.pin, tol_eV=tol_eV
        )
        seed = trust_gate.seed_blocker(
            records, engine=case.pin, tier="neb", settings=settings
        )
        problems = []
        if tuple(blocked) != case.expected_blocked:
            problems.append(
                f"blocked {tuple(blocked)!r} != expected {case.expected_blocked!r} "
                f"(regraded under tol {tol_eV:g} eV)"
            )
        if seed != case.expected_seed_blocker:
            problems.append(
                f"seed_blocker {seed!r} != expected {case.expected_seed_blocker!r}"
            )
        out.append(
            {
                "case": case.name,
                "ok": not problems,
                "detail": "; ".join(problems) or "known verdicts reproduced",
            }
        )
    return out


__all__ = [
    "BLESSED_PIN",
    "BLESSED_UNDER",
    "FixtureCase",
    "fixtures",
    "replay_approved_fixtures",
    "verify_fixtures",
]
