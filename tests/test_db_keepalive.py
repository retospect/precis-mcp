"""``precis.utils.db`` — TCP keepalive folded into every DSN (gr807861).

A dead peer must error the query in about a minute, not block on the
kernel's ~2-hour keepalive default. The values themselves are pinned by
``test_constants_match_the_gripe_numbers`` so a drift in the numbers is a
visible, named change.
"""

from __future__ import annotations

import ast
import warnings
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

from precis.utils.db import TCP_KEEPALIVE_KWARGS, with_tcp_keepalive
from precis.workers.child_compute import run_in_child

ROOT = Path(__file__).resolve().parent.parent

EXPECTED = {
    "keepalives": "1",
    "keepalives_idle": "30",
    "keepalives_interval": "10",
    "keepalives_count": "3",
    "tcp_user_timeout": "60000",
}


def test_uri_dsn_gets_keepalive_keywords() -> None:
    info = conninfo_to_dict(with_tcp_keepalive("postgresql://u@h:6432/db"))
    for key, value in EXPECTED.items():
        assert info[key] == value
    assert info["host"] == "h"
    assert info["dbname"] == "db"


def test_keyword_dsn_gets_keepalive_keywords() -> None:
    info = conninfo_to_dict(with_tcp_keepalive("host=h dbname=db user=u"))
    for key, value in EXPECTED.items():
        assert info[key] == value


def test_existing_settings_are_preserved() -> None:
    info = conninfo_to_dict(with_tcp_keepalive("host=h dbname=db application_name=x"))
    assert info["application_name"] == "x"
    assert info["keepalives"] == "1"


def test_empty_dsn_is_returned_unchanged() -> None:
    assert with_tcp_keepalive("") == ""


def test_constants_match_the_gripe_numbers() -> None:
    assert TCP_KEEPALIVE_KWARGS == {
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "tcp_user_timeout": 60000,
    }


#: src-relative two-part prefixes allowed a bare connect: the bench
#: harness runs short-lived dev probes and skill_eval's tests fake the
#: psycopg module — neither is a held production connection. Everything
#: else under ``src/`` (precis, precis_web, asa_bot, asa_slack, …) must
#: wrap; a DSN that skips ``with_tcp_keepalive`` is the next silent
#: freeze. Adding an entry here means deciding the new site is exempt.
KEEPALIVE_EXEMPT = {
    ("precis", "bench"),
    ("precis", "skill_eval"),
    ("precis", "testing"),  # the pytest plugin: test harness, not production
}


def _psycopg_connect_calls(tree: ast.AST) -> list[ast.Call]:
    """``psycopg.connect`` / ``psycopg.(Async)Connection.connect`` calls."""

    def is_psycopg_connect(func: ast.expr) -> bool:
        if not (isinstance(func, ast.Attribute) and func.attr == "connect"):
            return False
        v = func.value
        if isinstance(v, ast.Name) and v.id == "psycopg":
            return True
        return (
            isinstance(v, ast.Attribute)
            and v.attr in ("Connection", "AsyncConnection")
            and isinstance(v.value, ast.Name)
            and v.value.id == "psycopg"
        )

    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and is_psycopg_connect(n.func)
    ]


def _conninfo_wrapped(call: ast.Call) -> bool:
    """The conninfo argument is itself a ``with_tcp_keepalive(...)`` call."""

    def is_wrap(expr: ast.expr) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "with_tcp_keepalive"
        )

    if call.args:
        return is_wrap(call.args[0])
    return any(k.arg == "conninfo" and is_wrap(k.value) for k in call.keywords)


def _unwrapped_connects(src: Path) -> list[str]:
    """``run_in_child`` target for the test below — spawn pickles the
    target by reference, so it must live at module scope (the
    ``tests/_child_compute_targets.py`` convention). Returns the
    ``rel:lineno`` list for the parent to assert empty."""
    unwrapped: list[str] = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        if rel.parts[:2] in KEEPALIVE_EXEMPT:
            continue
        text = path.read_text(encoding="utf-8")
        # Every call ``_psycopg_connect_calls`` can name is rooted at the
        # ``psycopg`` name — a file without the token cannot match, so
        # skip it instead of paying for its AST.
        if "psycopg" not in text:
            continue
        with warnings.catch_warnings():
            # SyntaxWarnings in an unrelated file's docstring are that
            # file's problem, not this ratchet's.
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
        unwrapped.extend(
            f"{rel}:{call.lineno}"
            for call in _psycopg_connect_calls(tree)
            if not _conninfo_wrapped(call)
        )
    return unwrapped


def test_every_production_connect_wraps_its_dsn() -> None:
    """The module docstring's "EVERY production connect site" claim,
    mechanised — the review that found the asa_bot gap checked this by
    hand; a new bare connect must wrap at birth or extend
    :data:`KEEPALIVE_EXEMPT` on purpose.

    The whole-tree AST pass runs in a supervised spawned child
    (:func:`precis.workers.child_compute.run_in_child`), the same remedy
    as gr778233: the sustained parse churn on ~2000 files is the
    recurring ``worker 'gwN' crashed while running`` signature on the
    hosted macOS legs — a worker carrying residual RSS into the scan
    dies to jetsam mid-test (gr830683), and an OOM kill in a child
    degrades to one ``ChildDied`` failure, not a dead worker stopping
    the run (``--max-worker-restart=0``)."""
    assert (
        run_in_child(
            _unwrapped_connects,
            (ROOT / "src",),
            label="keepalive-connect-scan",
            timeout_s=240.0,
        )
        == []
    )
