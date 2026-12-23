"""An integer job parameter retains the provider's declared inclusive bounds."""

from typing import Any

import pytest

from precis.errors import BadInput
from precis.handlers.job import _validate_params


def _check(value: object, **limits: Any) -> None:
    schema = {"properties": {"value": {"type": "integer", **limits}}}
    _validate_params({"value": value}, schema, job_type="bounded")


@pytest.mark.parametrize("value", [True, False, 1.0, "1", None])
def test_only_json_integers_satisfy_an_integer_declaration(value: object) -> None:
    """Booleans are distinct JSON values even if Python counts them as ints."""
    with pytest.raises(BadInput, match=r"params\.value must be an integer"):
        _check(value, minimum=1, maximum=50)


@pytest.mark.parametrize("value", [0, -1, 51, 99])
def test_provider_bounds_reject_an_outside_integer(value: int) -> None:
    """An invalid submission must name the bound the caller can correct."""
    with pytest.raises(BadInput, match=r"params\.value") as refusal:
        _check(value, minimum=1, maximum=50)
    assert str(1 if value < 1 else 50) in str(refusal.value.next)


@pytest.mark.parametrize("value", [1, 23, 41, 50])
def test_inclusive_integer_bounds_accept_the_endpoints(value: int) -> None:
    """Both the exact endpoints and the provider's examples can enter."""
    _check(value, minimum=1, maximum=50)


def test_absent_and_zero_limits_stay_distinct() -> None:
    """Zero is a real bound, and an omitted side imposes no restriction."""
    _check(-1)
    _check(0, minimum=0, maximum=0)
    _check(-10, maximum=0)
    _check(10, minimum=0)
    with pytest.raises(BadInput, match=r"params\.value"):
        _check(-1, minimum=0)
    with pytest.raises(BadInput, match=r"params\.value"):
        _check(1, maximum=0)
