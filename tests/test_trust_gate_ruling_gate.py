"""The gr593140 trust-gate independence ruling: gate parameters behind a
ruling-gated settings door, hidden fixtures, and source-labelled
thresholds.

The agent must never change its own gate (Reto 2026-11-12). These tests
pin the mechanism:

* the ``trust.gate.*`` settings keys are registered without an env var
  and without ``agent_settable`` — the MCP ``/settings`` door refuses
  them, so the quest agent's tool set cannot move a threshold;
* a DB row resolves as a ``ruling`` and the trust view prints which
  threshold source (stamped / ruling / assumed) it used;
* the hidden fixtures reproduce their known verdicts under the blessed
  pin and fail closed on any other pin or a ruling that flips them;
* the gate-change request path builds a gripe for the human
  method-ruling route and refuses unknown knobs.
"""

from __future__ import annotations

import dataclasses
import sys
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from precis import settings as precis_settings
from precis.utils import trust_gate, trust_gate_fixtures

if TYPE_CHECKING:
    from precis.store import Store

_GATE_KEYS = (
    "trust.gate.endpoint_tol_ev",
    "trust.gate.min_independent_seeds",
    "trust.gate.absurd_barrier_ev",
    "trust.gate.twin_tol_ev",
)


def _patch_settings(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, tuple[Any, str]]
) -> None:
    """Route precis.settings.resolve through ``values`` —
    ``(value, layer)`` per key, ``("__default__", "default")`` meaning
    fall through to the real resolver."""

    real = precis_settings.resolve

    def fake(key: str, *, store: Any = None, default: Any = None) -> tuple[Any, str]:
        if key in values:
            return values[key]
        return real(key, store=store, default=default)

    monkeypatch.setattr(precis_settings, "resolve", fake)


def _install_fake_engine(monkeypatch: pytest.MonkeyPatch, version: str) -> ModuleType:
    """Register a stub ``autocatpath`` in ``sys.modules`` and return its
    ``trust`` module.

    CI runs ``--no-extra catalyst``, so the real engine is never importable
    there — while the verify tests exist to prove
    :func:`trust_gate_fixtures.verify_fixtures` drives the *installed*
    engine: its pin check, its graded-signature comparison, and a
    monkeypatched grader's refusal. The stub's ``endpoint_agreement``
    mirrors ``autocatpath.trust``'s: group ``endpoint_identity`` records
    by ``(model, state)``, keep each seed's lowest landing, and mint one
    fatal ``endpoint_agreement`` record per seed — pass at the group
    minimum, fail more than ``tol`` above it. A venv that does carry the
    engine still sees the stub: the verify path is deterministic either
    way."""
    trust_mod: Any = ModuleType("autocatpath.trust")

    def endpoint_agreement(
        records: list[dict[str, Any]], tol: float = 0.05
    ) -> list[dict[str, Any]]:
        groups: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
        for r in records:
            if r.get("check") == "endpoint_identity" and r.get("state"):
                groups.setdefault((r.get("model"), r["state"]), []).append(r)
        out: list[dict[str, Any]] = []
        for (model, state), grp in sorted(
            groups.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])
        ):
            by_seed: dict[int, dict[str, Any]] = {}
            for r in grp:
                cur = by_seed.get(r["seed"])
                if cur is None or r["evidence"]["e_eV"] < cur["evidence"]["e_eV"]:
                    by_seed[r["seed"]] = r
            if len(by_seed) < 2:
                continue
            e_min = min(r["evidence"]["e_eV"] for r in by_seed.values())
            fps = {r["evidence"].get("fingerprint") for r in by_seed.values()}
            for seed, r in sorted(by_seed.items()):
                delta = r["evidence"]["e_eV"] - e_min
                ev: dict[str, Any] = {
                    "e_eV": r["evidence"]["e_eV"],
                    "e_min_eV": round(e_min, 6),
                    "delta_meV": round(delta * 1000.0, 1),
                    "n_runs": len(by_seed),
                    "n_fingerprints": len(fps),
                }
                if delta > tol:
                    ev["reason"] = "endpoint-mismatch"
                rec: dict[str, Any] = {
                    "check": "endpoint_agreement",
                    "verdict": "fail" if delta > tol else "pass",
                    "severity": "fatal",
                    "seed": int(seed),
                    "attempt": 1,
                    "state": state,
                    "evidence": ev,
                }
                if model:
                    rec["model"] = model
                out.append(rec)
        return out

    trust_mod.endpoint_agreement = endpoint_agreement
    trust_mod.ENDPOINT_TOL_EV = 0.05
    pkg: Any = ModuleType("autocatpath")
    pkg.__version__ = version
    pkg.trust = trust_mod
    monkeypatch.setitem(sys.modules, "autocatpath", pkg)
    monkeypatch.setitem(sys.modules, "autocatpath.trust", trust_mod)
    return trust_mod


class TestRegistry:
    def test_gate_keys_registered_without_env_or_agent_settable(self) -> None:
        for key in _GATE_KEYS:
            spec = precis_settings.REGISTRY.get(key)
            assert spec is not None, f"{key} missing from the registry"
            assert spec.env_var is None, f"{key} must be DB-only (no env tier)"
            assert not spec.agent_settable, (
                f"{key} must not be agent-settable — the agent never changes "
                "its own gate"
            )
            assert spec.ruling_gated, (
                f"{key} must be ruling-gated — its writes must carry the "
                "ruling's reason + motivating_ref"
            )

    def test_min_seeds_default_is_two(self) -> None:
        assert precis_settings.REGISTRY["trust.gate.min_independent_seeds"].default == 2


class TestRulingResolution:
    def test_ruling_override_wins_over_engine_and_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (0.07, "db")})
        assert trust_gate.endpoint_tol_ev() == 0.07

    def test_no_db_row_keeps_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_settings(monkeypatch, {})
        # No autocatpath in the test venv: the baked default, as before.
        assert trust_gate.endpoint_tol_ev() == 0.05

    def test_unparsable_db_row_reads_as_no_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (None, "db")})
        assert trust_gate.endpoint_tol_ev() == 0.05

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -0.1])
    def test_invalid_db_row_reads_as_no_override(
        self, monkeypatch: pytest.MonkeyPatch, bad: float
    ) -> None:
        """A stored NaN/±∞/negative limit is not a ruling (gr593140 review):
        ``delta > NaN`` is always false, so honoring it would pass every
        regraded record. The read side ignores it like an unparsable row."""
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (bad, "db")})
        assert trust_gate.endpoint_tol_ev() == 0.05
        thresholds = trust_gate.thresholds_from([], {})
        assert thresholds.endpoint_tol_source == "assumed"
        assert "endpoint_tol_ev" not in thresholds.ruling_params

    @pytest.mark.parametrize(
        ("key", "param"),
        [
            ("trust.gate.absurd_barrier_ev", "absurd_ev"),
            ("trust.gate.twin_tol_ev", "twin_tol_ev"),
        ],
    )
    def test_negative_absurd_and_twin_rulings_ignored(
        self, monkeypatch: pytest.MonkeyPatch, key: str, param: str
    ) -> None:
        _patch_settings(monkeypatch, {key: (-1.0, "db")})
        thresholds = trust_gate.thresholds_from([], {})
        assert param not in thresholds.ruling_params

    def test_zero_ruling_is_a_valid_strict_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (0.0, "db")})
        assert trust_gate.endpoint_tol_ev() == 0.0

    def test_threshold_source_stamped_beats_ruling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (0.07, "db")})
        records = [
            {
                "check": "endpoint_agreement",
                "evidence": {"tol_eV": 0.05},
            }
        ]
        thresholds = trust_gate.thresholds_from(records, {})
        assert thresholds.endpoint_tol_ev == 0.05
        assert thresholds.endpoint_tol_source == "stamped"
        assert "endpoint_tol_ev" not in thresholds.ruling_params

    def test_threshold_source_ruling_when_unstamped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (0.07, "db")})
        thresholds = trust_gate.thresholds_from([], {})
        assert thresholds.endpoint_tol_ev == 0.07
        assert thresholds.endpoint_tol_source == "ruling"
        assert "endpoint_tol_ev" in thresholds.ruling_params

    def test_threshold_source_assumed_without_engine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {})
        thresholds = trust_gate.thresholds_from([], {})
        assert thresholds.endpoint_tol_source == "assumed"
        assert thresholds.endpoint_tol_ev == 0.05

    def test_absurd_and_twin_rulings_fold_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(
            monkeypatch,
            {
                "trust.gate.absurd_barrier_ev": (12.0, "db"),
                "trust.gate.twin_tol_ev": (0.25, "db"),
            },
        )
        thresholds = trust_gate.thresholds_from([], {})
        assert thresholds.absurd_ev == 12.0
        assert thresholds.twin_tol_ev == 0.25
        assert "absurd_ev" in thresholds.ruling_params
        assert "twin_tol_ev" in thresholds.ruling_params


class TestGateSettings:
    def test_default_is_two_not_ruled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_settings(monkeypatch, {})
        gs = trust_gate.gate_settings()
        assert gs.min_seeds == 2
        assert not gs.min_seeds_ruling

    def test_ruling_honored_at_three(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (3, "db")})
        gs = trust_gate.gate_settings()
        assert gs.min_seeds == 3
        assert gs.min_seeds_ruling

    def test_sub_two_refused_as_typo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (1, "db")})
        gs = trust_gate.gate_settings()
        assert gs.min_seeds == 2
        assert not gs.min_seeds_ruling

    def test_seed_blocker_uses_min_seeds(self) -> None:
        gs = trust_gate.GateSettings(min_seeds=3, min_seeds_ruling=True)
        recs = [{"seed": 0}, {"seed": 1}]
        assert (
            trust_gate.seed_blocker(recs, tier="neb", settings=gs)
            == "seeds:2-independent"
        )
        assert trust_gate.seed_blocker(recs, tier="neb") is None

    def test_seed_row_threshold_prints_ruling_source(self) -> None:
        gs = trust_gate.GateSettings(min_seeds=3, min_seeds_ruling=True)
        row = trust_gate.seed_row([{"seed": 0}, {"seed": 1}], tier="neb", settings=gs)
        assert row["verdict"] == "fail"
        assert "≥ 3 distinct seeds" in row["threshold"]
        assert "(ruling)" in row["threshold"]

    def test_seed_row_default_text_unchanged(self) -> None:
        row = trust_gate.seed_row([{"seed": 0}, {"seed": 1}], tier="neb")
        assert row["threshold"] == "≥ 2 distinct seeds, same engine (sibling union)"


_SCOPE = ({"A->B"}, {"A", "B"})


def _rows(
    records: list[dict[str, Any]], thresholds: trust_gate.Thresholds
) -> dict[str, dict[str, Any]]:
    return {
        row["gate"]: row
        for row in trust_gate.gate_rows(records, _SCOPE, thresholds, {})
    }


class TestSourcePrinting:
    def test_endpoint_row_prints_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_settings(monkeypatch, {"trust.gate.endpoint_tol_ev": (0.07, "db")})
        thresholds = trust_gate.thresholds_from([], {})
        row = _rows([], thresholds)["endpoint_agreement"]
        assert row["threshold"] == "tol 0.07 eV (ruling)"

    def test_endpoint_row_prints_assumed_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {})
        thresholds = trust_gate.thresholds_from([], {})
        row = _rows([], thresholds)["endpoint_agreement"]
        assert row["threshold"] == "tol 0.05 eV (assumed)"

    def test_guard_rows_print_ruling_label(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(
            monkeypatch,
            {
                "trust.gate.absurd_barrier_ev": (12.0, "db"),
                "trust.gate.twin_tol_ev": (0.25, "db"),
            },
        )
        thresholds = trust_gate.thresholds_from([], {})
        rows = {
            row["gate"]: row
            for row in trust_gate.precis_guard_rows(
                {},
                barrier_ea=1.0,
                rate_limit_std=None,
                low_confidence=False,
                thresholds=thresholds,
            )
        }
        assert rows["absurd magnitude (precis)"]["threshold"] == "≤ 12.0 eV (ruling)"
        assert rows["twin disagreement (precis)"]["threshold"] == "≤ 0.25 eV (ruling)"


class TestFixtures:
    def test_fixtures_reproduce_known_verdicts_at_blessed_pin(self) -> None:
        results = trust_gate_fixtures.replay_approved_fixtures(
            trust_gate_fixtures.BLESSED_PIN
        )
        assert [r["ok"] for r in results] == [True, True]

    def test_verify_runs_the_engine_and_refuses_a_changed_verdict(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pin = trust_gate_fixtures.BLESSED_PIN
        trust = _install_fake_engine(monkeypatch, pin)
        assert all(r["ok"] for r in trust_gate_fixtures.verify_fixtures(pin))

        grade = trust.endpoint_agreement

        def changed(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{**record, "verdict": "pass"} for record in grade(records)]

        monkeypatch.setattr(trust, "endpoint_agreement", changed)
        results = trust_gate_fixtures.verify_fixtures(pin)
        assert [r["ok"] for r in results] == [True, False]
        assert "engine graded" in results[1]["detail"]

    def test_verify_refuses_to_run_a_different_installed_pin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_engine(monkeypatch, "0.0.1")
        results = trust_gate_fixtures.verify_fixtures(trust_gate_fixtures.BLESSED_PIN)
        assert all(not r["ok"] and "installed engine" in r["detail"] for r in results)

    def test_verify_detects_a_looser_engine_tolerance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pin = trust_gate_fixtures.BLESSED_PIN
        trust = _install_fake_engine(monkeypatch, pin)
        grade = trust.endpoint_agreement

        def looser(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
            graded = grade(records)
            for record in graded:
                if record["evidence"]["delta_meV"] <= 80:
                    record["verdict"] = "pass"
            return graded

        monkeypatch.setattr(trust, "endpoint_agreement", looser)
        assert [r["ok"] for r in trust_gate_fixtures.verify_fixtures(pin)] == [
            True,
            False,
        ]

    def test_pin_mismatch_fails_closed(self) -> None:
        results = trust_gate_fixtures.verify_fixtures("9.9.9")
        assert [r["ok"] for r in results] == [False, False]
        assert "pin mismatch" in results[0]["detail"]

    def test_unknown_pin_fails_closed(self) -> None:
        results = trust_gate_fixtures.verify_fixtures(None)
        assert all(not r["ok"] for r in results)

    def test_ruling_that_flips_known_pass_is_red(self) -> None:
        # A ruling raising the seed floor to 3 turns the blessed
        # known-pass (2 seeds) into a failure — the fixture must catch
        # it, forcing a re-bless under the ruling.
        gs = trust_gate.GateSettings(min_seeds=3, min_seeds_ruling=True)
        results = trust_gate_fixtures.replay_approved_fixtures(
            trust_gate_fixtures.BLESSED_PIN, settings=gs
        )
        known_pass = next(r for r in results if r["case"].startswith("known-pass"))
        assert not known_pass["ok"]
        assert "seeds:2-independent" in known_pass["detail"]

    def test_tolerance_ruling_regrades_the_replay(self) -> None:
        """gr593140 review: the replay is not blind to ``tol_eV`` — the
        endpoint records are regraded under it before the gate replay, so
        a live ruling that flips a blessed case turns the replay red."""
        # Tighter than the blessed 0.05: the known-pass case's 49 meV
        # delta now fails, the known-fail case still fails as expected.
        tighter = trust_gate_fixtures.replay_approved_fixtures(
            trust_gate_fixtures.BLESSED_PIN, tol_eV=0.04
        )
        assert [r["ok"] for r in tighter] == [False, True]
        assert "regraded under tol 0.04 eV" in tighter[0]["detail"]
        # Looser: the known-fail case's 51 meV delta now passes, so the
        # expected block no longer reproduces.
        looser = trust_gate_fixtures.replay_approved_fixtures(
            trust_gate_fixtures.BLESSED_PIN, tol_eV=0.06
        )
        assert [r["ok"] for r in looser] == [True, False]
        assert "regraded under tol 0.06 eV" in looser[1]["detail"]

    def test_unregradable_endpoint_record_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An endpoint record whose seed does not index the fixture's
        endpoint energies cannot be regraded — the case goes red rather
        than replaying an unverifiable verdict."""
        case = trust_gate_fixtures.fixtures()[0]
        broken = [
            {**r, "seed": 5} if r["check"] == "endpoint_agreement" else r
            for r in case.records
        ]
        monkeypatch.setattr(
            trust_gate_fixtures,
            "_FIXTURES",
            (dataclasses.replace(case, records=tuple(broken)),),
        )
        results = trust_gate_fixtures.replay_approved_fixtures(
            trust_gate_fixtures.BLESSED_PIN
        )
        assert [r["ok"] for r in results] == [False]
        assert "cannot regrade" in results[0]["detail"]


class TestGateChangeRequest:
    def test_payload_routes_to_human_ruling(self) -> None:
        payload = trust_gate.gate_change_request(
            "endpoint_tol_ev",
            "0.08",
            why="fleet-wide MACE re-fit tightens endpoint noise; see quest q1",
            requester="quest-tick",
        )
        assert payload["tags"] == ["trust-gate", "gate-change-request"]
        assert "endpoint_tol_ev → 0.08" in payload["text"]
        assert "quest-tick" in payload["text"]
        assert "human method ruling" in payload["text"]
        assert (
            'create {"path": "gripe/put"' not in payload["text"]
        )  # builder never writes

    def test_unknown_parameter_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown gate parameter"):
            trust_gate.gate_change_request("not_a_knob", "1", why="x", requester="y")

    def test_empty_why_refused(self) -> None:
        with pytest.raises(ValueError, match="why="):
            trust_gate.gate_change_request(
                "endpoint_tol_ev", "0.08", why="  ", requester="y"
            )


class TestBarrierAnchor:
    """``quest.compute._barrier_anchor`` must judge its seed row against
    the same ruling the harvest's ``seed_blocker`` does (review td766133):
    under a ``min_independent_seeds >= 3`` ruling a 2-seed pathway's
    anchor row must FAIL — otherwise a creditable ``endpoint_agreement``
    fail lets ``anchor["over"]`` flip ``barrier_trusted`` back on and the
    ruling's seed block is vacated on the credit path."""

    @staticmethod
    def _meta(*, with_creditable_fail: bool) -> dict[str, Any]:
        records: list[dict[str, Any]] = [
            {
                "id": f"neb-s{seed}",
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "info",
                "step": "A->B",
                "seed": seed,
                "engine": "0.51.0",
            }
            for seed in (0, 1)
        ]
        if with_creditable_fail:
            records += [
                {
                    "id": f"ep-fail-s{seed}",
                    "check": "endpoint_agreement",
                    "verdict": "fail",
                    "severity": "fatal",
                    "state": "A",
                    "seed": seed,
                    "engine": "0.51.0",
                    "evidence": {"tol_eV": 0.05, "delta_meV": 80 - seed},
                }
                for seed in (0, 1)
            ]
        return {
            "autocatpath_version": "0.51.0",
            "results": {
                "trust": records,
                "route_steps": ["A->B"],
                "seeds": [0, 1],
            },
        }

    def _anchor(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        with_creditable_fail: bool,
    ) -> dict[str, Any] | None:
        from precis.quest import compute

        monkeypatch.setattr(trust_gate, "sibling_evidence", lambda *a, **k: (set(), []))
        monkeypatch.setattr(compute, "_autocatpath_current_version", lambda: "0.51.0")
        if with_creditable_fail:
            # A reproducible second basin — the one fail the credit path
            # may absorb; patched so the case doesn't depend on the
            # endpoint_minima machinery the basin check replays.
            monkeypatch.setattr(
                trust_gate,
                "second_basin",
                lambda *a, **k: (True, "reproduced", {0}),
            )
        return compute._barrier_anchor(
            cast("Store", None),
            self._meta(with_creditable_fail=with_creditable_fail),
            pathway_ref=1,
            tier="neb",
            candidate_meta={},
            measures={"barrier": 1.5},
        )

    def test_anchor_lists_seed_gate_at_default_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {})
        anchor = self._anchor(monkeypatch, with_creditable_fail=False)
        assert anchor is not None
        assert "seed independence (precis)" in anchor["gates"]
        assert anchor["seeds"] == [0, 1]

    def test_seed_ruling_blocks_the_anchor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (3, "db")})
        assert self._anchor(monkeypatch, with_creditable_fail=False) is None

    def test_seed_ruling_survives_the_credit_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The review scenario: a creditable ``endpoint_agreement`` fail
        is the ONLY other failing row — if the anchor's seed row still
        judged at the baked 2, ``anchor["over"]`` would credit the pathway
        past the ruling's ≥3 seed block."""
        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (3, "db")})
        assert self._anchor(monkeypatch, with_creditable_fail=True) is None

    def test_creditable_fail_anchors_at_default_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: without the ruling the same records DO credit — the
        anchor exists over the creditable fail, proving the block above
        is the seed ruling and not the fixture shape."""
        _patch_settings(monkeypatch, {})
        anchor = self._anchor(monkeypatch, with_creditable_fail=True)
        assert anchor is not None
        assert anchor["over"] == ["endpoint_agreement"]


class TestStructNebFloor:
    """The struct_neb lane's union-rescue and thin-union demotion read
    the same ``trust.gate.min_independent_seeds`` floor — under a ≥3
    ruling a 2-seed union must not rescue the run."""

    @staticmethod
    def _run() -> dict[str, Any]:
        return {
            "id": 1,
            "is_ref_id": 1,
            "fs_ref_id": 2,
            "engine": "1.0.0",
            "barrier_fwd_ev": 0.5,
            "trusted": False,
            "trust": [
                {"id": c, "check": c, "verdict": "pass", "severity": "fatal"}
                for c in (
                    "neb_convergence",
                    "collapsed_band",
                    "saddle_verified",
                    "detachment",
                    "frequency",
                )
            ],
            "multistart": {
                "starts": [
                    {"init_seed": 0, "barrier_eV": 0.50, "valid": True},
                    {"init_seed": 1, "barrier_eV": 0.51, "valid": True},
                ]
            },
        }

    def _measures(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        from precis.quest import compute
        from precis.structure import neb

        monkeypatch.setattr(neb, "neb_engine_token", lambda: "1.0.0")
        store: Any = SimpleNamespace(struct_neb_edge_pool=lambda *args, **kwargs: [])
        return compute._struct_neb_measures_from_run(store, self._run())

    def test_two_seed_union_rescues_at_default_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {})
        assert self._measures(monkeypatch)["barrier_trusted"] is True

    def test_seed_ruling_blocks_the_union_rescue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (3, "db")})
        measures = self._measures(monkeypatch)
        assert measures["barrier_trusted"] is False
        assert measures["barrier_seed_blocker"] == "seeds:2-independent"

    @pytest.mark.parametrize(("barrier", "trusted"), [(0.52, True), (0.65, False)])
    def test_stored_pass_needs_agreement_when_the_floor_rises(
        self, monkeypatch: pytest.MonkeyPatch, barrier: float, trusted: bool
    ) -> None:
        from precis.quest import compute
        from precis.structure import neb

        _patch_settings(monkeypatch, {"trust.gate.min_independent_seeds": (3, "db")})
        monkeypatch.setattr(neb, "neb_engine_token", lambda: "1.0.0")
        sibling = {
            "multistart": {
                "starts": [{"init_seed": 2, "barrier_eV": barrier, "valid": True}]
            }
        }
        store: Any = SimpleNamespace(struct_neb_edge_pool=lambda *a, **k: [sibling])
        measures = compute._struct_neb_measures_from_run(
            store, {**self._run(), "trusted": True}
        )
        assert measures["barrier_independent_seeds"] == 3
        assert measures["barrier_trusted"] is trusted
        assert measures["barrier_seed_blocker"] == (
            None if trusted else "endpoint:union-disagree"
        )


class TestEnforcedBounds:
    """The ruled absurd and twin bounds move the ENFORCED flag, not just
    the displayed bound: ``compute._flag_absurd_barrier`` and
    ``compute._flag_barrier_twin_disagreement`` judge against the same
    ``trust_gate.thresholds_from`` values the trust view prints
    (gr593140 — a ruling changes what is flagged)."""

    def test_absurd_flag_reads_the_ruling_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.quest import compute

        _patch_settings(monkeypatch, {"trust.gate.absurd_barrier_ev": (1.0, "db")})
        measures: dict[str, Any] = {"barrier": 1.5, "barrier_trusted": True}
        assert compute._flag_absurd_barrier(measures) is True
        assert measures["barrier_trusted"] is False
        assert measures["barrier_absurd"] is True

    def test_absurd_flag_uses_the_compiled_bound_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.quest import compute

        _patch_settings(monkeypatch, {})
        measures: dict[str, Any] = {"barrier": 7.5, "barrier_trusted": True}
        assert compute._flag_absurd_barrier(measures) is False
        assert measures["barrier_trusted"] is True
        assert "barrier_absurd" not in measures

    def test_absurd_flag_honors_the_caller_thresholds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.quest import compute

        _patch_settings(monkeypatch, {"trust.gate.absurd_barrier_ev": (20.0, "db")})
        thresholds = trust_gate.thresholds_from([], {})
        measures: dict[str, Any] = {"barrier": 9.0, "barrier_trusted": True}
        assert compute._flag_absurd_barrier(measures, thresholds) is False
        assert measures["barrier_trusted"] is True

    @staticmethod
    def _twin_flag(
        monkeypatch: pytest.MonkeyPatch, delta: float
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Two same-crystal candidates 0.5 and ``0.5 + delta`` eV — run the
        twin flag and return ``(candidate_meta, stamps on the twin)``."""
        from precis.quest import compute

        monkeypatch.setattr(compute, "append_entry", lambda *a, **k: 1)
        meta_a: dict[str, Any] = {
            "geom_hash_c": "twin-hash",
            "barrier": 0.5,
            "barrier_trusted": True,
            "barrier_fidelity": "neb",
        }
        meta_b: dict[str, Any] = {
            "geom_hash_c": "twin-hash",
            "barrier": 0.5 + delta,
            "barrier_trusted": True,
            "barrier_fidelity": "neb",
        }
        refs = {2: SimpleNamespace(id=2, meta=meta_b)}
        stamps: dict[int, dict[str, Any]] = {}

        class _Store:
            @staticmethod
            def fetch_refs_by_ids(ids: Any) -> dict[int, Any]:
                return {i: refs[i] for i in ids if i in refs}

            @staticmethod
            def stamp_ref_meta(rid: int, meta: dict[str, Any]) -> None:
                stamps.setdefault(rid, {}).update(meta)

        compute._flag_barrier_twin_disagreement(
            cast("Store", _Store()),
            11,
            [SimpleNamespace(id=1), SimpleNamespace(id=2)],
            SimpleNamespace(id=1),
            meta_a,
            "st-a",
        )
        return meta_a, stamps.get(2, {})

    def test_twin_flag_enforces_the_ruling_tol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 0.3 eV apart — inside the compiled 0.5 eV, outside a 0.25 eV
        # ruling: the ruling flags it, the compiled bound would not.
        _patch_settings(monkeypatch, {"trust.gate.twin_tol_ev": (0.25, "db")})
        meta_a, twin_stamps = self._twin_flag(monkeypatch, 0.3)
        assert meta_a["barrier_trusted"] is False
        assert meta_a["barrier_failure_class"] == "science"
        assert twin_stamps["barrier_trusted"] is False
        assert twin_stamps["barrier_failure_class"] == "science"

    def test_twin_flag_keeps_the_compiled_tol_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_settings(monkeypatch, {})
        meta_a, twin_stamps = self._twin_flag(monkeypatch, 0.3)
        assert twin_stamps == {}  # 0.3 ≤ 0.5: no flag
        assert meta_a["barrier_trusted"] is True


class TestStoredEdgeSeedFloor:
    """A stored trusted NEB edge minted under a lower seed floor must not
    keep the trust the current ``trust.gate.min_independent_seeds``
    ruling refuses (gr593140): ``_neb_candidate_stamp`` re-judges the
    recorded ``barrier_independent_seeds`` against the live floor — the
    same re-judgement ``prev_live_trusted`` gets through
    ``_neb_edge_seed_floor_ok`` — so a raised floor demotes the stored
    edge with no fresh run."""

    @staticmethod
    def _edge(**kw: Any) -> dict[str, Any]:
        return {
            "fs_ref_id": 7,
            "neb_run_id": 3,
            "engine": "neb-eng",
            "barrier": 0.4,
            "trusted": True,
            "barrier_independent_seeds": 2,
            **kw,
        }

    def _stamp(
        self,
        monkeypatch: pytest.MonkeyPatch,
        edge: dict[str, Any],
        floor: int,
    ) -> dict[str, Any] | None:
        from precis.quest import compute
        from precis.structure import neb

        monkeypatch.setattr(neb, "neb_engine_token", lambda: "neb-eng")
        _patch_settings(
            monkeypatch, {"trust.gate.min_independent_seeds": (floor, "db")}
        )
        return compute._neb_candidate_stamp(
            {str(edge["fs_ref_id"]): edge}, {"barrier_source": "struct_neb"}
        )

    def test_raised_floor_demotes_the_stored_trusted_edge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sel = self._stamp(monkeypatch, self._edge(), 3)
        assert sel is not None
        assert sel["barrier_trusted"] is False
        assert "seeds:2-independent" in (sel["barrier_blocked_by"] or [])

    def test_floor_demotion_is_named_in_the_warnings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sel = self._stamp(monkeypatch, self._edge(), 3)
        assert sel is not None
        assert any("ruling floor" in str(w) for w in sel["warnings"])

    def test_stored_edge_keeps_trust_at_its_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sel = self._stamp(monkeypatch, self._edge(), 2)
        assert sel is not None and sel["barrier_trusted"] is True

    def test_edge_with_no_recorded_count_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        edge = self._edge()
        del edge["barrier_independent_seeds"]
        sel = self._stamp(monkeypatch, edge, 2)
        assert sel is not None and sel["barrier_trusted"] is False
        assert "seeds:unknown" in (sel["barrier_blocked_by"] or [])

    def test_recorded_zero_seeds_demote_under_the_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The floor binds a recorded 0 too (gr593140 review): a stored
        trusted edge whose ``multistart`` parsed to no starts is a known
        shortfall below any live floor, not an exemption."""
        sel = self._stamp(monkeypatch, self._edge(barrier_independent_seeds=0), 2)
        assert sel is not None and sel["barrier_trusted"] is False
        assert "seeds:0-independent" in (sel["barrier_blocked_by"] or [])

    def test_demoted_edge_never_keeps_its_minted_pass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr593140 review: a stored-trusted pick the live floor demotes
        must not stamp ``barrier_trusted=False`` next to the PASS it
        minted under the old ruling — the stamp fails closed and the
        reasons name the demotion."""
        sel = self._stamp(monkeypatch, self._edge(barrier_assurance="PASS"), 3)
        assert sel is not None
        assert sel["barrier_trusted"] is False
        assert sel["barrier_assurance"] == "FAIL"
        assert "seeds:2-independent" in (sel["barrier_assurance_reasons"] or [])

    def test_floor_helper(self) -> None:
        from precis.quest import compute

        ok = compute._neb_edge_seed_floor_ok
        assert ok({"barrier_independent_seeds": 2}, 2)
        assert ok({"barrier_independent_seeds": 3}, 2)
        assert not ok({"barrier_independent_seeds": 0}, 2)  # recorded-but-empty
        assert not ok({"barrier_independent_seeds": 2}, 3)
        assert not ok({"barrier_independent_seeds": None}, 2)
        assert not ok({"barrier_independent_seeds": True}, 2)
        assert not ok({}, 2)


class TestStructNebAbsurdBound:
    """The worker's ``absurd_magnitude`` record enforces the SAME ruled
    bound the harvest re-judges with (gr593140 review): a barrier a
    looser ruling allows must not arrive at harvest already vetoed by a
    stamp minted against the compiled 8 eV bound."""

    @staticmethod
    def _outcome(barrier: float) -> dict[str, Any]:
        return {
            "engine": "neb-eng",
            "converged": True,
            "collapsed_images": 0,
            "desorbed_images": 0,
            "multistart": {"n_valid": 2, "n_at_min": 2},
            "e_ts": barrier,
            "e_reactant": 0.0,
            "n_imag": 1,
        }

    @staticmethod
    def _record(recs: list[dict[str, Any]]) -> dict[str, Any]:
        return next(r for r in recs if r["check"] == "absurd_magnitude")

    def test_compiled_bound_enforced_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.workers.job_types import struct_neb

        _patch_settings(monkeypatch, {})
        rec = self._record(struct_neb._precis_records(self._outcome(10.0)))
        assert rec["verdict"] == "fail"
        assert rec["evidence"]["bound_eV"] == 8.0

    def test_ruled_bound_moves_the_enforced_veto(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.workers.job_types import struct_neb

        _patch_settings(monkeypatch, {"trust.gate.absurd_barrier_ev": (12.0, "db")})
        rec = self._record(struct_neb._precis_records(self._outcome(10.0)))
        assert rec["verdict"] == "pass"
        assert rec["evidence"]["bound_eV"] == 12.0
