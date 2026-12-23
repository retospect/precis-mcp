"""Metadata writes must produce finite JSON on PostgreSQL."""

from __future__ import annotations

import math
from typing import Any

import psycopg

from precis import jobrun
from precis.testing import jobrun as fixtures

job_connection = fixtures.job_connection
job_database = fixtures.job_database
from precis.workers.executors import _common


class TestFiniteJson:
    def test_maps_non_finite_floats_to_none_recursively(self) -> None:
        out = _common._finite_json(
            {
                "a": float("inf"),
                "b": [1.5, float("-inf"), {"c": float("nan")}],
                "d": (2, float("inf")),
            }
        )
        assert out == {"a": None, "b": [1.5, None, {"c": None}], "d": [2, None]}

    def test_finite_values_pass_through_untouched(self) -> None:
        payload = {"x": 1.25, "y": "inf", "z": [0, -3, True, None]}
        assert _common._finite_json(payload) == payload
        assert math.isfinite(_common._finite_json(1e308))


def test_set_meta_persists_a_payload_carrying_inf_and_nan(
    job_connection: psycopg.Connection[Any],
) -> None:
    conn = job_connection
    number, _ = jobrun.put(conn, "example", "job_inproc", "writer")
    _common.set_meta(
        conn, number, evidence={"count": 1, "values": [float("inf"), float("nan")]}
    )
    run = jobrun.get(conn, number)
    assert run and run.data["evidence"] == {"count": 1, "values": [None, None]}
