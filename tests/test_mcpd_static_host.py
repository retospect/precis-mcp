"""precis-static's calc and time, registered in precis as precis-static ships them."""

from __future__ import annotations

from typing import Any

import pytest
from mcp_dispatch import Bound, Dispatch, DispatchError, Registry, check
from precis_static.calc import Calc
from precis_static.random import Random
from precis_static.time import Time

from precis.mcpd import static_host
from precis.mcpd._inventory import STATIC_BASES
from precis.mcpd.static_host import register_static

NEXT = 'get {"path": "calc/eval", "q": "2+3*4"}'


def _dispatch() -> Dispatch:
    dispatch = Dispatch(builtin_skills=False, skill_search="words", doc_limit=12_000)
    register_static(dispatch.registry)
    return dispatch


@pytest.fixture(scope="module")
def registry() -> Registry:
    return _dispatch().registry


def call(registry: Registry, path: str, **arguments: Any) -> str:
    found = registry.resolve("get", {"path": path, **arguments})
    assert isinstance(found, Bound), f"{path} answered with help"
    return found.run(None)


def refusal(registry: Registry, path: str, **arguments: Any) -> DispatchError:
    with pytest.raises(DispatchError) as caught:
        call(registry, path, **arguments)
    return caught.value


# ------------------------------------------------------------ registration


def test_register_static_adds_calc_and_time(registry: Registry) -> None:
    assert {"calc", "time"} <= set(registry.names())
    assert dict(static_host.STATIC_PLUGINS) == {"calc": Calc, "time": Time}
    assert sorted(registry.package("calc").actions) == ["eval"]
    assert sorted(registry.package("time").actions) == ["at", "window"]


def test_a_disabled_static_package_is_not_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``PRECIS_KINDS_DISABLED`` holds for calc and time too: they never reach
    the runtime's gate, so the host leaves a disabled one out."""
    monkeypatch.setenv("PRECIS_KINDS_DISABLED", "calc:not on this surface, patent")
    names = set(_dispatch().registry.names())
    assert "time" in names
    assert "calc" not in names


def test_static_bases_come_from_the_inventory() -> None:
    assert static_host.STATIC_BASES is STATIC_BASES
    assert not set(STATIC_BASES) & set(static_host.STATIC_PLUGINS)


def test_calc_help_is_precis_statics_own(registry: Registry) -> None:
    plain = Registry()
    plain.register("calc", Calc)
    assert registry.help("calc/eval") == plain.help("calc/eval")
    assert "calc/eval" in registry.help("calc/eval")
    assert [p.name for p in registry.action("calc", "eval").params] == ["q"]


def test_check_is_clean() -> None:
    assert check.problems(_dispatch()) == []


def test_every_precis_static_example_runs(registry: Registry) -> None:
    scratch = Registry()
    scratch.register("random", Random)
    ran = []
    for reg in (registry, scratch):
        for found in reg.actions():
            if found.package == "skill":
                continue
            examples = list(reg.example_calls(found.doc.example))
            assert len(examples) == 1, found.path
            tool, arguments = examples[0]
            bound = reg.resolve(tool, arguments)
            assert isinstance(bound, Bound)
            answer = bound.run(None)
            assert isinstance(answer, str) and answer, found.path
            ran.append(found.path)
    assert {"calc/eval", "time/at", "time/window", "random/slug"} <= set(ran)


def test_calc_answers(registry: Registry) -> None:
    assert call(registry, "calc/eval", q="2+3*4") == "2+3*4 = 14"
    assert call(registry, "calc/eval", q="3 ft to m").endswith("0.9144 m")
    assert call(registry, "calc/eval", q="Matrix([[1,2],[3,4]]).det()").endswith("-2")


@pytest.mark.parametrize(
    ("expression", "result"),
    [
        ("1/3 + 1/6", "1/2"),
        ("2^3^2", "512"),
        ("Sum(1/n**2, (n, 1, oo)).doit()", "pi**2/6"),
        ("solve(x - 1, x, dict=True)", "[{x: 1}]"),
        ("isprime(97)", "True"),
    ],
)
def test_documented_math(registry: Registry, expression: str, result: str) -> None:
    assert call(registry, "calc/eval", q=expression).endswith(f" = {result}")


def test_time_and_random_answer(registry: Registry) -> None:
    assert call(registry, "time/at", q="2026-10-09T14:30:00Z").strip()
    assert call(registry, "time/window", q="2026-10-01..2026-10-15").strip()
    scratch = Registry()
    scratch.register("random", Random)
    assert len(call(scratch, "random/slug", len=8)) == 8


def test_precis_static_refusal_carries_a_call_form_hint(registry: Registry) -> None:
    error = refusal(registry, "calc/eval", q="unknown_function(x)")
    assert 'get {"path": "calc/eval"' in error.render()
    error = refusal(registry, "calc/eval", q="this is not math")
    assert error.hint is not None and error.hint.startswith('get {"path": "calc/eval"')


def test_blank_expression_is_refused_with_the_call(registry: Registry) -> None:
    error = refusal(registry, "calc/eval", q="  ")
    assert "expression" in error.message
    assert error.hint == NEXT
