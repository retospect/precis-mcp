"""Stage D: the old call and the new call return the same thing (proof A9).

For every wrapper method, the new-form call returns what the old-form call it
replaces returned, except for hint text. Handler internals did not change; only
the call form did.

Inputs, built at collection time from a committed file, so the module runs
anywhere, with or without git:

* every old-form call that ``find_old_calls`` found in the skill files of one
  base commit, frozen in ``tests/data/mcpd_equivalence_corpus.json`` (the
  commit, the skill roots, and per call the file, line, verb, text and whether
  the skill shows it as rejected) and translated by ``translate`` as the test
  runs. A frozen file that has left the checkout is skipped as the test runs;
* one canned old-form call per wrapper method (kind, verb) that no skill
  example reaches.

Each case runs twice on the seeded store: the old call through the old verb
surface in process, the new call through ``Host.execute``. Both must agree on
the error bit and, once volatile text and hint lines are removed, on the text.
A concrete id that is not in the seed answers NotFound on both sides: that
proves spelling and routing, not content.

Not run, and counted instead: placeholders, calls the translator refuses,
calls the old surface cannot take literally, kinds that did not boot, calc,
time and the precis-static actions of random and chem (precis-static carries
its own tests). Network and paid kinds never reach the network (the autouse
guard of ``tests/_network.py`` blocks it): both sides must refuse alike.

``tests/data/mcpd_equivalence_allow.json`` lists the (kind, verb) pairs whose
difference is accepted, each with a reason. An entry marked ``"finding": true``
is a real difference left for review, not an accepted one.

``tests/test_mcpd_equivalence_freeze.py`` is the part that needs git: it
writes the corpus file (``python -m tests.test_mcpd_equivalence_freeze --write``)
and checks the committed file against its base commit.
"""

from __future__ import annotations

import ast
import contextlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from mcp_dispatch.registry import Action

from precis import secrets as _secrets
from precis import settings as _settings
from precis.handlers._cache_base import CacheBackedHandler
from precis.mcpd import _inventory as inventory
from precis.mcpd.host import get_host
from precis.mcpd.translate import (
    _PH_RE,
    _parse_call,
    translate,
)
from precis.mcpd.verbcall import Untranslatable
from precis.mcpd.wire import LEGACY_VERBS
from precis.runtime import PrecisRuntime
from precis.skill_audit import has_placeholder
from precis.store import Store
from precis.store._tags_ops import reset_tag_caches
from precis.tools import TOOL_REGISTRY, core
from precis.tools.mcp_slim import make_slim_verb
from precis.utils.handle_registry import STATIC_SERVED
from tests._mcpd import Example, Outcome, calls_in, outcome_class, run_example
from tests._mcpd_seed import seed
from tests._skill_roots import ROOT, skill_files
from tests.conftest import _active_dsn, _truncate_data_tables
from tests.test_mcpd_equivalence_freeze import CORPUS_FILE

ALLOWLIST = ROOT / "tests" / "data" / "mcpd_equivalence_allow.json"
#: ``t`` of a search that spans kinds, as the test id and the allowlist say it
CROSS_KIND = "*"

#: Kinds that answer from the network or a paid service, beyond every handler
#: that subclasses ``CacheBackedHandler``.
NETWORK_KINDS = frozenset(
    {
        "edgar",
        "llm",
        "news",
        "oracle",
        "orcid",
        "patent",
        "perplexity-reasoning",
        "perplexity-research",
        "semanticscholar",
        "web",
        "websearch",
        "wikipedia",
        "youtube",
    }
)
#: error classes that say "this needs the network or a grant", same on both sides
REFUSED_CLASSES = frozenset({"Upstream", "Denied"})

#: the old verbs as an old client called them: put, edit and search through
#: the slim fold (flat keys), the others as the typed verb
_OLD_SURFACE: dict[str, Callable[..., Any]] = {
    verb: (
        make_slim_verb(verb, TOOL_REGISTRY[verb]["func"])
        if verb in ("put", "edit", "search")
        else TOOL_REGISTRY[verb]["func"]
    )
    for verb in LEGACY_VERBS
}


# ── cases ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Case:
    """One old call and its translation."""

    source: str  # ``path:line`` of the old call, or ``canned``
    old_text: str
    verb: str  # the old verb
    kwargs: dict[str, Any]  # the old call's keyword arguments, as Python values
    tool: str
    arguments: dict[str, Any]  # the new call's arguments
    kind: str  # the wrapper package, or CROSS_KIND
    action: str  # the wrapper action: a legacy verb, or a static action name
    rejected: bool

    @property
    def method(self) -> tuple[str, str]:
        return self.kind, self.action

    @property
    def writes(self) -> bool:
        return self.tool in ("create", "destroy")


@dataclass
class Corpus:
    cases: list[Case] = field(default_factory=list)
    #: counted, never run: reason -> how many
    unrun: Counter[str] = field(default_factory=Counter)
    found: int = 0
    translated: int = 0
    duplicates: int = 0
    canned: int = 0


# ── the frozen corpus ─────────────────────────────────────────────────────────


def _frozen_calls() -> Iterator[tuple[str, dict[str, Any]]]:
    """``(path, row)`` of each frozen call whose skill file is still in the
    checkout."""
    now = {p.relative_to(ROOT).as_posix() for p in skill_files()}
    frozen = json.loads(CORPUS_FILE.read_text(encoding="utf-8"))
    for row in frozen["calls"]:
        if row["path"] in now:
            yield row["path"], row


def _old_kwargs(span_verb: str, src: str) -> dict[str, Any] | None:
    """The keyword arguments of an old call as Python values, or None when one
    is not a literal (the old surface could not be handed that text as is)."""
    node = _parse_call(span_verb, src.strip(), [])
    kwargs: dict[str, Any] = {}
    for keyword in node.keywords:
        try:
            kwargs[keyword.arg or ""] = ast.literal_eval(keyword.value)
        except ValueError:
            return None
    return kwargs


def _new_case(
    source: str, src: str, verb: str, kwargs: dict[str, Any], rejected: bool
) -> Case:
    (example,) = calls_in(translate(src))
    arguments = example.arguments
    path = arguments.get("path")
    target = arguments.get("t")
    if isinstance(path, str):
        kind, _, action = path.partition("/")
    elif (
        isinstance(target, str)
        and target != "source"  # paper and finding together
        and re.fullmatch(r"[a-z][a-z0-9_-]*", target)
    ):
        kind, action = target, "search"
    else:  # a search across kinds
        kind, action = CROSS_KIND, "search"
    return Case(
        source, src, verb, kwargs, example.tool, arguments, kind, action, rejected
    )


def _static_reason(case: Case) -> str | None:
    """Why a case is not compared: precis-static carries its own tests."""
    if case.kind in STATIC_SERVED:
        return f"precis-static: {case.kind}"
    if case.kind in inventory.STATIC_BASES and case.action not in LEGACY_VERBS:
        return f"precis-static: {case.kind}/{case.action}"
    return None


#: the seeded handle of a kind with seed data (``seed`` is deterministic on an
#: empty database; ``tests/test_mcpd_seed.py`` holds it to that)
SEEDED = {"paper": "pa1", "memory": "me13", "todo": "td19", "gripe": "gr23"}


def _canned_calls() -> Iterator[tuple[str, str, str]]:
    """``(kind, verb, old call text)`` for every wrapper method, from the table.

    ``text`` is sent only where the wrapper action declares it: a call with an
    argument the action does not take is a refusal test of the wrapper layer,
    not a test of the method."""
    registry = get_host().registry
    for kind in sorted(registry.names()):
        if kind in STATIC_SERVED:
            continue
        package = registry.package(kind)
        handle = SEEDED.get(kind, "999999")
        for verb in LEGACY_VERBS:
            action = package.search if verb == "search" else package.actions.get(verb)
            if action is None:
                continue
            text = ", text='equivalence probe'" if _declares(action, "text") else ""
            yield (
                kind,
                verb,
                {
                    "get": f"get(kind='{kind}', id='{handle}')",
                    "search": f"search(kind='{kind}', q='calibration')",
                    "put": f"put(kind='{kind}'{text})",
                    "edit": f"edit(kind='{kind}', id='{handle}'{text})",
                    "delete": f"delete(kind='{kind}', id='{handle}')",
                    "tag": f"tag(kind='{kind}', id='{handle}', add=['STATUS:open'])",
                    "link": f"link(kind='{kind}', id='{handle}', target='me14')",
                }[verb],
            )


def _declares(action: Action, name: str) -> bool:
    return any(param.name == name for param in action.params)


def _add(corpus: Corpus, case: Case) -> None:
    reason = _static_reason(case)
    if reason is not None:
        corpus.unrun[reason] += 1
    elif (
        has_placeholder(case.arguments)
        or has_placeholder(case.kwargs)
        or _PH_RE.search(case.old_text)
    ):
        corpus.unrun["placeholder"] += 1
    else:
        corpus.cases.append(case)


def build_corpus() -> Corpus:
    corpus = Corpus()
    seen: set[tuple[str, bool]] = set()
    for path, row in _frozen_calls():
        corpus.found += 1
        src, verb, rejected = row["text"], row["verb"], row["rejected"]
        try:
            new_text = translate(src)
        except Untranslatable as exc:
            corpus.unrun[f"untranslatable: {exc.code}"] += 1
            continue
        corpus.translated += 1
        if (new_text, rejected) in seen:
            corpus.duplicates += 1
            continue
        seen.add((new_text, rejected))
        kwargs = _old_kwargs(verb, src)
        if kwargs is None:
            corpus.unrun["old call not literal"] += 1
            continue
        case = _new_case(f"{path}:{row['line']}", src, verb, kwargs, rejected)
        _add(corpus, case)
    reached = {case.method for case in corpus.cases}
    for kind, verb, src in _canned_calls():
        if (kind, verb) in reached:
            continue
        kwargs = _old_kwargs(verb, src)
        assert kwargs is not None
        corpus.cases.append(_new_case("canned", src, verb, kwargs, False))
        corpus.canned += 1
    return corpus


CORPUS = build_corpus()
_BY_KIND: dict[str, list[Case]] = defaultdict(list)
for _case in CORPUS.cases:
    _BY_KIND[_case.kind].append(_case)


def wrapper_methods() -> set[tuple[str, str]]:
    """Every (package, action) of the wrapper table, search included."""
    registry = get_host().registry
    methods: set[tuple[str, str]] = set()
    for kind in registry.names():
        package = registry.package(kind)
        methods.update((kind, name) for name in package.actions)
        if package.search is not None:
            methods.add((kind, "search"))
    return methods


# ── comparing ─────────────────────────────────────────────────────────────────

#: lines that are hints, not answers
_HINT_LINE = re.compile(r"^\s*(?:next|hint)\s*:.*$", re.MULTILINE | re.IGNORECASE)
#: advice the runtime shows the first caller only, once per process
_TIP_LINE = re.compile(r"^\[tip\].*$", re.MULTILINE)
#: the old surface's note about a flat key that its slim fold moved into
#: ``args``: a remark on the call form, which the new form takes flat by design
_FLAT_KEY_NOTE = re.compile(
    r"^\s*note: pass .* inside args=\{\.\.\.\}; top-level .* deprecated.*$",
    re.MULTILINE,
)
_STAMPS = (
    (re.compile(r"(?<=uptime_seconds\t)\d+"), "<n>"),
    (re.compile(r"\bb=[0-9A-Z]{4}\b"), "b=<id>"),
    (re.compile(r"\bsource_id=\d+"), "source_id=<n>"),
    (
        re.compile(
            r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?"
        ),
        "<ts>",
    ),
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|seconds)\b"), "<dur>"),
    (
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
        "<uuid>",
    ),
)


def normalise(text: str) -> str:
    """Remove the volatile parts and the hint lines, so what is left is the answer."""
    text = _TIP_LINE.sub("", _FLAT_KEY_NOTE.sub("", _HINT_LINE.sub("", text)))
    for pattern, token in _STAMPS:
        text = pattern.sub(token, text)
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())


def _allowed() -> dict[tuple[str, str], dict[str, Any]]:
    entries = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    return {(e["kind"], e["verb"]): e for e in entries}


def _run_old(case: Case, runtime: PrecisRuntime) -> Outcome:
    with patch.object(core, "_runtime", runtime):
        return Outcome.from_result(_OLD_SURFACE[case.verb](**case.kwargs))


def _run_new(case: Case, runtime: PrecisRuntime) -> Outcome:
    example = Example(case.tool, case.arguments, (0, 0), 0, "")
    return run_example(example, runtime=runtime)


def _first_difference(old: str, new: str) -> str:
    old_lines, new_lines = old.splitlines(), new.splitlines()
    for i in range(max(len(old_lines), len(new_lines))):
        a = old_lines[i] if i < len(old_lines) else "<end>"
        b = new_lines[i] if i < len(new_lines) else "<end>"
        if a != b:
            return f"line {i + 1}: old {a[:140]!r} | new {b[:140]!r}"
    return "no line differs"


def _news_floor() -> int:
    """The highest ``news_sources`` id the migrations seeded (the table survives
    the per-test TRUNCATE, so a source a call registers would outlive a reset)."""
    with psycopg.connect(_active_dsn()) as conn:
        row = conn.execute(
            "SELECT COALESCE(max(source_id), 0) FROM news_sources"
        ).fetchone()
    assert row is not None
    return int(row[0])


def _reset(store: Store, news_floor: int) -> None:
    """Back to the seeded store, as a test starts: the per-test TRUNCATE, the
    caches it clears, the news sources a call added, then the seed."""
    _truncate_data_tables(_active_dsn())
    with psycopg.connect(_active_dsn(), autocommit=True) as conn:
        conn.execute("DELETE FROM news_sources WHERE source_id > %s", (news_floor,))
    _settings.invalidate()
    _secrets.invalidate()
    reset_tag_caches()
    seed(store)


def _is_network(kind: str) -> bool:
    handler = inventory.handler_kinds().get(kind)
    return kind in NETWORK_KINDS or (
        handler is not None and issubclass(handler, CacheBackedHandler)
    )


def _hint_problems(text: str) -> list[str]:
    """The calls the hint lines of an answer name that stage R cannot resolve."""
    problems: list[str] = []
    for match in _HINT_LINE.finditer(text):
        line = match.group(0).strip()
        try:
            named = list(calls_in(line))
        except ValueError as exc:
            problems.append(f"hint line is not readable ({exc}): {line[:140]}")
            continue
        for example in named:
            if has_placeholder(
                [example.arguments.get("path"), example.arguments.get("t")]
            ):
                continue  # a template, not a call
            outcome = run_example(example)
            if outcome.is_error:
                problems.append(
                    f"hint names a call that does not resolve "
                    f"({outcome.text.splitlines()[0][:100]}): {line[:140]}"
                )
    return problems


@dataclass
class Tally:
    """What happened to the cases of one kind."""

    counts: Counter[str] = field(default_factory=Counter)
    differences: list[tuple[Case, str]] = field(default_factory=list)
    #: raw text differs, normalised text equal: the first differing raw line
    hint_notes: list[str] = field(default_factory=list)
    ran: set[tuple[str, str]] = field(default_factory=set)
    covered: set[tuple[str, str]] = field(default_factory=set)

    def differ(self, case: Case, text: str) -> None:
        said = " ".join(case.old_text.split())[:110]
        self.differences.append((case, f"{case.source}: {said}\n    {text}"))


def _verdict(case: Case, old: Outcome, new: Outcome) -> tuple[list[str], str]:
    """The differences between two answers, and the label of an agreement."""
    problems = _hint_problems(new.text)
    old_class, new_class = outcome_class(old), outcome_class(new)
    if old.is_error != new.is_error:
        problems.append(f"old {old_class}, new {new_class}")
        return problems, ""
    if case.rejected and not new.is_error:
        problems.append("marked rejected, but both sides answered")
    if old.is_error and old_class != new_class:
        problems.append(f"refused with {old_class} (old) and {new_class} (new)")
        return problems, ""
    clean_old, clean_new = normalise(old.text), normalise(new.text)
    refused_alike = old.is_error and old_class in REFUSED_CLASSES
    if clean_old != clean_new and not refused_alike:
        problems.append(_first_difference(clean_old, clean_new))
        return problems, ""
    if not old.is_error:
        return problems, "equal"
    if _is_network(case.kind) and refused_alike:
        return problems, f"refused identically ({old_class}, network or paid kind)"
    return problems, f"refused identically ({old_class})"


def _compare(case: Case, old: Outcome, new: Outcome, tally: Tally) -> None:
    problems, label = _verdict(case, old, new)
    tally.ran.add(case.method)
    if problems:
        for problem in problems:
            tally.differ(case, problem)
        return
    if old.text != new.text:
        tally.hint_notes.append(
            f"{case.source}: {_first_difference(old.text, new.text)}"
        )
    tally.counts[label] += 1
    tally.covered.add(case.method)


_DB_SIZE_SQL = "pg_database_size(current_database())"


class _FixedDbSize:
    """A pooled connection whose database-size read answers one fixed value.

    pg_database_size moves under autovacuum tail truncation, so two reads a
    moment apart can differ by a page with no write at all. The test reads the
    size once and hands that one reading to the old call and to the new call
    through the same patch; the "db size" line is still produced and compared."""

    def __init__(self, conn: Any, reading: tuple[int, str]) -> None:
        self._conn, self._reading = conn, reading

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(query, str) and _DB_SIZE_SQL in query:
            return self._conn.execute("SELECT %s::bigint, %s::text", self._reading)
        return self._conn.execute(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@contextlib.contextmanager
def _one_db_size_reading(store: Store) -> Iterator[None]:
    with store.pool.connection() as conn:
        row = conn.execute(
            f"SELECT {_DB_SIZE_SQL}, pg_size_pretty({_DB_SIZE_SQL})"
        ).fetchone()
    if row is None:
        raise RuntimeError("db size query returned no row")
    reading = (int(row[0]), str(row[1]))
    real = store.pool.connection

    @contextlib.contextmanager
    def connection(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with real(*args, **kwargs) as conn:
            yield _FixedDbSize(conn, reading)

    with patch.object(store.pool, "connection", connection):
        yield


def run_kind(kind: str, store: Store, runtime: PrecisRuntime) -> Tally:
    """Run every case of one kind on the seeded store, old then new.

    A write runs on a fresh seed for each side. A read runs on the shared seed;
    when the two answers differ it runs again on a fresh seed for each side,
    because a read may leave state behind (a queued job, a one-time warning)
    that the second caller sees."""
    tally = Tally()
    booted = set(runtime.hub.handlers)
    floor = _news_floor()
    seed(store)
    runnable: list[Case] = []
    for case in _BY_KIND[kind]:
        if kind != CROSS_KIND and kind not in booted:
            tally.counts["kind did not boot"] += 1
        else:
            runnable.append(case)
    for case in runnable:
        if case.writes:
            _reset(store, floor)
            old = _run_old(case, runtime)
            _reset(store, floor)
            _compare(case, old, _run_new(case, runtime), tally)
            continue
        old, new = _run_old(case, runtime), _run_new(case, runtime)
        if _verdict(case, old, new)[0]:
            _reset(store, floor)
            old = _run_old(case, runtime)
            _reset(store, floor)
            new = _run_new(case, runtime)
        _compare(case, old, new, tally)
    return tally


@pytest.mark.db
@pytest.mark.parametrize("kind", sorted(_BY_KIND), ids=lambda k: k)
def test_old_and_new_calls_return_the_same_thing(
    kind: str, store: Store, runtime_with_store: PrecisRuntime
) -> None:
    with _one_db_size_reading(store):
        tally = run_kind(kind, store, runtime_with_store)
    print(
        "EQUIV-STATS "
        + json.dumps(
            {
                "kind": kind,
                "counts": tally.counts,
                "ran": sorted("/".join(m) for m in tally.ran),
                "covered": sorted("/".join(m) for m in tally.covered),
                "hint_notes": tally.hint_notes,
            }
        )
    )
    allowed = _allowed()
    differing = {case.method for case, _ in tally.differences}
    unexplained = [
        text for case, text in tally.differences if case.method not in allowed
    ]
    stale = sorted(
        f"{k}/{v}"
        for (k, v) in allowed
        if k == kind and (k, v) in tally.ran - differing
    )
    assert not unexplained, (
        f"{len(unexplained)} unexplained differences:\n" + "\n".join(unexplained)
    )
    assert not stale, f"allowlist entries without a difference: {stale}"


# ── the corpus itself ─────────────────────────────────────────────────────────


def _static_methods() -> set[tuple[str, str]]:
    return {
        method
        for method in wrapper_methods()
        if method[0] in STATIC_SERVED
        or (method[0] in inventory.STATIC_BASES and method[1] not in LEGACY_VERBS)
    }


def test_corpus_has_old_calls_and_prints_its_counts() -> None:
    assert CORPUS.found, (
        f"no frozen old-form call of {CORPUS_FILE.name} has its skill file in "
        "this checkout: freeze a commit that still holds the old call form "
        "with `python -m tests.test_mcpd_equivalence_freeze --write --ref <commit>`"
    )
    assert CORPUS.translated
    print(
        "EQUIV-CORPUS "
        + json.dumps(
            {
                "found": CORPUS.found,
                "translated": CORPUS.translated,
                "duplicates": CORPUS.duplicates,
                "unrun": CORPUS.unrun,
                "cases": len(CORPUS.cases),
                "canned": CORPUS.canned,
                "methods": len(wrapper_methods()),
                "static_methods": len(_static_methods()),
            }
        )
    )


def test_every_wrapper_method_has_a_case() -> None:
    reached = {case.method for case in CORPUS.cases}
    missing = sorted(wrapper_methods() - _static_methods() - reached)
    assert not missing, f"wrapper methods with no old call to compare: {missing}"


def test_allowlist_entries_are_whole() -> None:
    entries = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    methods = wrapper_methods()
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        assert set(entry) <= {"kind", "verb", "reason", "finding"}, entry
        key = (entry["kind"], entry["verb"])
        assert key in methods, f"{key} is no wrapper method"
        assert key not in seen, f"{key} is listed twice"
        seen.add(key)
        assert len(entry["reason"]) >= 20, f"{key}: say what differs and why"
        assert isinstance(entry.get("finding", False), bool), key


@pytest.mark.parametrize(
    ("text", "clean"),
    [
        ('answer\n  next: get {"path": "memory/get"}\n', "answer"),
        ("took 12ms\nat 2026-11-03T10:11:12Z", "took <dur>\nat <ts>"),
        ("a  \n\n b", "a\n b"),
    ],
)
def test_normalise_drops_hints_and_volatile_text(text: str, clean: str) -> None:
    assert normalise(text) == clean
