"""Registry-vocabulary lint — every coined registry name appears in a skill.

When code coins a name an agent will see — an alert rule id or
fingerprint, a ``job_type``, a ``STATUS:`` value, a watchdog/health check
name, a worker service — at least one skill must name it, so
``search(kind='skill', q='<that name>')`` can find the doc. Names like
``child-failed-parked``, ``lane-skipping`` and ``pass-dead`` lived in code
with no skill section until agents kept re-searching them
(skill-search audit 2026-10; ruling: mechanical enforcement).

**What counts as "appears".** ``handlers.skill._content_tokens`` indexes
each alnum run (``[a-z0-9]+``, ≥3 chars, minus stopwords) *and* each
unsplit hyphenated run (``child-failed-parked``). A name therefore counts
as documented when it appears verbatim, case-insensitive, bounded by
non-alphanumerics, anywhere in a skill's raw text — body, headings,
``keywords:`` or ``answers:`` front matter all live in the same file. The
``(?<![a-z0-9])…(?![a-z0-9])`` boundary mirrors the tokenizer's split on
``-``/``_``: ``pass-dead`` inside ``pass-dead-on-host`` still emits the
``pass``/``dead`` parts plus a verbatim-normalized substring hit, so it
counts; ``dead-gen-claims`` does not match ``dead-generation-claims``
(different names), and ``embed`` does not match ``embedder``.

**Registries swept** (the name an agent sees → where it's coined):

* ``alert_ids.ALERT_RULES`` — every literal segment of each rule's
  ``<source>/<fingerprint>`` pattern (``{var}`` placeholders removed):
  the hyphenated compounds (``child-failed-parked``) and snake_case keys
  (``papers_ingested``) an alert's ``meta.rule_id`` and fingerprint show.
* ``workers.job_types._BUILTIN_JOB_TYPES`` (AST-read from the
  module-level tuple, like ``test_alert_ids``) plus the declared
  ``[project.entry-points."precis.job_types"]`` names — the
  ``meta.job_type`` tokens a ``kind='job'`` shows.
* ``store.types`` status vocabularies — ``_CLOSED_VOCAB["STATUS"]`` plus
  the per-kind ``_KIND_STATUS_VALUES`` subsets (job/gripe/todo/quest/alert
  lifecycle values) — and the *other* closed-vocab axes + values in the
  same ``_CLOSED_VOCAB`` table, all agent-writable tag vocabulary.
* ``workers.health_digest`` check names — ``_FRESHNESS_CHECKS`` /
  ``_BACKLOG_CHECKS`` keys plus every literal ``CheckResult(group, name)``
  the module can emit (AST-read); ``workers.conditions.CONDITIONS`` names;
  ``workers.nursery._DETECTORS`` categories (the ``_NO_ALERT`` ones too —
  they still name log lines an agent reads).
* ``workers.registry.SERVICES`` — ``name`` and ``log_handler`` (the
  ``--only`` / ``service_config`` / ``worker_logs.handler`` tokens;
  ``ServiceSpec.doc_skill`` is the designed doc pointer, so these are
  agent-visible by construction).
* ``alerts.STATE_OPEN`` / ``STATE_RESOLVED`` — the ``alert-state:``
  lifecycle tags.

Deliberately skipped (not coined agent-facing names): alert severities
(``info``/``warn``/``critical`` — plain English), ``Profile`` /
``ServiceKind`` / router ``Tier`` enums (operator-facing), 2-char handle
prefixes (``fi``/``pa``/``me`` — documented in
``precis-addressing-help``, below the 3-char token floor anyway).

**Allowlist.** ``_ALLOWLIST`` is for names that are internal and never
shown to agents — each entry carries a one-line reason. It is *not* a
make-the-test-pass valve: a name agents can see gets a doc line (or an
H2) in the skill that owns it instead.

**Reverse sweep — ``rel=`` in skill examples** (gr635127). The same
files are also read the other way: every ``rel='...'`` / ``rel="..."``
literal a skill prints must name a slug the ``relations`` seed actually
carries — ``precis-link-help`` showed ``rel="annotates"`` until
5ec86635c, and an agent copying it got a plain refusal nothing had
guarded against. The allowed set is DB-free: every ``INSERT INTO
relations`` / ``COPY public.relations`` slug across the core and
``precis.migrations`` plugin dirs, the ``Relation`` literal (the seed
is the authority — ``misattributes`` is seeded but not in the literal),
and ``parent``, the reserved virtual relation
(:mod:`precis.handlers._placement` intercepts it as a façade over
``refs.parent_id`` before vocabulary validation).
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path

from tests._skill_roots import ROOT, skill_files

_VAR_RE = re.compile(r"\{[^{}]*\}")
_NAME_BOUNDARY = r"[a-z0-9]"

#: Names that are coined in a swept registry but never shown to agents —
#: each with the reason they stay undocumented. Keep this short.
_ALLOWLIST: dict[str, str] = {
    "history-density": "legacy memory audit value; no Content audit door",
    "missing-route": "legacy memory audit value; no Content audit door",
    "old-sha": "legacy memory audit value; no Content audit door",
    "retracted-premise": "legacy memory audit value; no Content audit door",
    "title-shape": "legacy memory audit value; no Content audit door",
    "unanchored-plan": "legacy memory audit value; no Content audit door",
    "memory_retirement": "operator-only legacy worker; no Content processing door",
    "summarize:rake-lemma": "operator-only worker pass; no agent processing door",
    "elsevier-truncation": "operator-only pass/alert id; skills carry no worker internals",
    "elsevier_truncation": "operator-only pass/alert id; skills carry no worker internals",
    "marker-fallback": "operator-only pass/alert id; skills carry no worker internals",
    "bib_retag": "operator-only pass/alert id; skills carry no worker internals",
    "card_describe": "operator-only pass/alert id; skills carry no worker internals",
    "citer_watch": "operator-only pass/alert id; skills carry no worker internals",
    "clusterize": "operator-only pass/alert id; skills carry no worker internals",
    "corpus_reconcile": "operator-only pass/alert id; skills carry no worker internals",
    "dream_agent": "operator-only pass/alert id; skills carry no worker internals",
    "embed:bge-m3": "operator-only pass/alert id; skills carry no worker internals",
    "fetch_google_patents": "operator-only pass/alert id; skills carry no worker internals",
    "gen_abstract": "operator-only pass/alert id; skills carry no worker internals",
    "gp_fetch": "operator-only pass/alert id; skills carry no worker internals",
    "idea_feed": "operator-only pass/alert id; skills carry no worker internals",
    "mail_poll": "operator-only pass/alert id; skills carry no worker internals",
    "openalex_enrich": "operator-only pass/alert id; skills carry no worker internals",
    "preprint_upgrade": "operator-only pass/alert id; skills carry no worker internals",
    "openalex_snapshot": "operator-only pass/alert id; skills carry no worker internals",
    "paper_glossary": "operator-only pass/alert id; skills carry no worker internals",
    "paper_meta_enrich": "operator-only pass/alert id; skills carry no worker internals",
    "survey_requeue": "operator-only pass/alert id; skills carry no worker internals",
    "watch_poll": "operator-only pass/alert id; skills carry no worker internals",
    "dream_consolidate": "operator-only pass/alert id; skills carry no worker internals",
    "paper_reconcile": "operator-only pass/alert id; skills carry no worker internals",
    "offer_discovery": "operator-side discovery pass; agents have no door to it",
    "pool_refresh": "operator-side pool ledger refresh; agents read /pools only",
    "proxy-missing": "operator-side catalogue drift alert; no agent action",
}


def _skill_texts() -> dict[str, str]:
    """``{slug → raw text}`` for every shipped skill (built-in + plugins)."""
    return {p.stem: p.read_text(encoding="utf-8") for p in skill_files()}


def _documented_in(name: str, texts: dict[str, str]) -> list[str]:
    """Slugs whose raw text carries ``name`` as a whole, case-insensitive,
    non-alphanumeric-bounded token (see module docstring for why this
    mirrors skill-search tokenization)."""
    rx = re.compile(
        r"(?<!"
        + _NAME_BOUNDARY
        + ")"
        + re.escape(name)
        + r"(?!"
        + _NAME_BOUNDARY
        + ")",
        re.IGNORECASE,
    )
    return sorted(slug for slug, text in texts.items() if rx.search(text))


def _literal_segments(pattern: str) -> set[str]:
    """The coined literal segments of an id pattern: ``{var}`` placeholders
    and the ``:``/``/`` scaffolding removed, then each remaining run
    (``child-failed-parked``, ``papers_ingested``) under the same ≥3-char
    floor the tokenizer applies."""
    without_vars = _VAR_RE.sub("/", pattern)
    out = set()
    for seg in re.split(r"[/:]", without_vars):
        seg = seg.strip("-_")
        if len(seg) >= 3:
            out.add(seg)
    return out


def _alert_rule_names() -> dict[str, set[str]]:
    """Every literal segment of every ``ALERT_RULES`` id → its rule ids."""
    from precis.alert_ids import ALERT_RULES

    out: dict[str, set[str]] = {}
    for rule in ALERT_RULES:
        for seg in _literal_segments(rule.rule) | _literal_segments(rule.subject):
            out.setdefault(seg, set()).add(rule.id)
    return out


def _job_type_names() -> dict[str, str]:
    """``{job_type name → 'builtin'|'plugin'}`` — the built-in list read
    statically from the ``_BUILTIN_JOB_TYPES`` module tuple (mirrors
    ``test_alert_ids``' AST style: no import side effects, no
    installed-dist drift) plus the ``precis.job_types`` entry-point
    names this repo's pyproject declares."""
    from precis.workers import job_types

    tree = ast.parse(Path(job_types.__file__).read_text(encoding="utf-8"))
    builtins: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(
            isinstance(t, ast.Name) and t.id == "_BUILTIN_JOB_TYPES" for t in targets
        ):
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            builtins = [
                str(e.value) for e in node.value.elts if isinstance(e, ast.Constant)
            ]
    assert builtins, "could not AST-read _BUILTIN_JOB_TYPES in workers.job_types"

    pyproj = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    plugins = sorted(pyproj["project"]["entry-points"]["precis.job_types"])
    names = {n: "builtin" for n in builtins}
    names.update({n: "plugin" for n in plugins})
    return names


def _status_names() -> set[str]:
    """``STATUS`` values — the union vocabulary plus every per-kind
    subset (todo/gripe/quest lifecycle)."""
    from precis.store.types import _CLOSED_VOCAB, _KIND_STATUS_VALUES

    out = set(_CLOSED_VOCAB["STATUS"])
    for vals in _KIND_STATUS_VALUES.values():
        out |= vals
    return out


def _closed_vocab_names() -> set[str]:
    """Non-STATUS closed-vocab axes and their values (``AUDIT``,
    ``DREAM``, ``WATCH``, ``TAPROOT``, …) — agent-writable tag
    vocabulary, minus the STATUS axis covered separately."""
    from precis.store.types import _CLOSED_VOCAB

    out: set[str] = set()
    for axis, values in _CLOSED_VOCAB.items():
        if axis == "STATUS":
            continue
        out.add(axis)
        out |= set(values)
    return out


def _health_check_names() -> set[str]:
    """Fixed ``health_digest`` check names: the two tabular key tuples
    plus every literal ``CheckResult(group, name)`` emitted by a bespoke
    check (AST-read — the names are string literals, not constants)."""
    from precis.workers import health_digest

    names = {k for k, *_rest in health_digest._FRESHNESS_CHECKS}
    names |= {k for k, *_rest in health_digest._BACKLOG_CHECKS}
    tree = ast.parse(Path(health_digest.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call) and getattr(node.func, "id", "") == "CheckResult"
        ):
            continue
        args: dict[str, ast.AST] = {}
        for i, a in enumerate(node.args[:2]):
            args[("group", "name")[i]] = a
        for k in node.keywords:
            if k.arg in ("group", "name"):
                args[k.arg] = k.value
        n = args.get("name")
        if isinstance(n, ast.Constant):
            names.add(str(n.value))
    return names


def _condition_names() -> set[str]:
    """``conditions.CONDITIONS`` names — the declarative probe registry."""
    from precis.workers.conditions import CONDITIONS

    return {c.name for c in CONDITIONS}


def _nursery_categories() -> set[str]:
    """``nursery._DETECTORS`` category names — including ``_NO_ALERT``
    rows, which still write category-named log lines agents read."""
    from precis.workers import nursery

    return {cat for cat, _detect in nursery._DETECTORS}


def _service_names() -> set[str]:
    """``registry.SERVICES`` ``name`` + ``log_handler`` — the ``--only`` /
    ``service_config.service`` / ``worker_logs.handler`` tokens an agent
    sees in alert triage and the /status console."""
    from precis.workers.registry import SERVICES

    return {s.name for s in SERVICES} | {s.log_handler for s in SERVICES}


def _alert_lifecycle_names() -> set[str]:
    """The ``alert-state:`` open-tag lifecycle values."""
    from precis.alerts import STATE_OPEN, STATE_RESOLVED

    return {STATE_OPEN, STATE_RESOLVED}


def _registries() -> dict[str, Mapping[str, object] | set[str]]:
    """Registry label → its name set. ``alert rule ids`` and
    ``job_type names`` carry name→detail maps; the rest are plain sets."""
    return {
        "alert rule ids (alert_ids.ALERT_RULES)": _alert_rule_names(),
        "job_type names (workers.job_types)": _job_type_names(),
        "STATUS values (store.types)": _status_names(),
        "closed-vocab axes+values (store.types)": _closed_vocab_names(),
        "health_digest check names": _health_check_names(),
        "conditions.CONDITIONS names": _condition_names(),
        "nursery detector categories": _nursery_categories(),
        "worker service names (registry.SERVICES)": _service_names(),
        "alert lifecycle tags (alerts)": _alert_lifecycle_names(),
    }


def test_every_registry_name_appears_in_a_skill() -> None:
    texts = _skill_texts()
    assert texts, "no skills found — _skill_roots broken?"
    missing: list[str] = []
    for registry, names in _registries().items():
        for name in sorted(names):
            if name in _ALLOWLIST:
                continue
            hits = _documented_in(name, texts)
            if not hits:
                missing.append(f"  [{registry}] {name}")
    assert not missing, (
        f"{len(missing)} registry name(s) appear in no skill — "
        'search {"t": "skill", "q": "<name>"} can\'t reach the doc. Document each '
        "in the skill that owns it (a short line or H2), or allowlist it "
        "here with a reason if it is genuinely internal:\n" + "\n".join(missing)
    )


def test_allowlist_entries_are_real_and_reasoned() -> None:
    names: set[str] = set()
    for registered in _registries().values():
        names |= set(registered)
    for name, reason in _ALLOWLIST.items():
        assert name in names, f"_ALLOWLIST entry {name!r} is not in any registry"
        assert reason and reason.strip(), (
            f"_ALLOWLIST entry {name!r} must carry a one-line reason"
        )


#: ``rel='...'`` / ``rel="..."`` as a call kwarg — quoted only, so prose
#: mentions (``rel=``, ``rel=…``) and unquoted spellings never match.
_REL_KWARG_RE = re.compile(r"\brel\s*=\s*[\"']([^\"']+)[\"']")

#: ``rel='…'`` spellings a specific ``put`` call shape accepts by folding
#: them into another arg — not seeded relations, legal only inside that
#: kind's ``put(`` call span (gr661901 / td662279:
#: ``put(kind='finding', link=<h>, rel='provenance')`` — and the seeded
#: ``'derived-from'`` — folds into ``provenance=``). Outside the call the
#: spelling reads as a graph-edge example an agent could paste onto
#: another verb, where it dies on the links FK, so the allowance is
#: scoped by call span (:func:`_verb_kind_call_spans`), same approach as
#: the alias spans.
_PUT_FOLD_RELS: dict[str, set[str]] = {"finding": {"provenance"}}

#: ``INSERT INTO relations (cols) VALUES (…), (…);`` — every seeding
#: statement across the core and plugin migration dirs.
_RELATIONS_INSERT_RE = re.compile(
    r"INSERT\s+INTO\s+(?:public\.)?relations\s*\([^)]*\)\s*VALUES(.*?);",
    re.IGNORECASE | re.DOTALL,
)

#: ``COPY public.relations (cols) FROM stdin;`` data block — the 0001
#: pg_dump-shaped seed (``\.`` terminates it).
_RELATIONS_COPY_RE = re.compile(
    r"COPY\s+(?:public\.)?relations\s*\([^)]*\)\s*FROM\s+stdin\s*;\s*\n(.*?)\n\\\.",
    re.IGNORECASE | re.DOTALL,
)

#: First field of a VALUES tuple — always the slug (every relations
#: INSERT lists ``slug`` first, so the tuple's first quoted literal is
#: it; ``ON CONFLICT (slug)`` carries no quote and cannot match).
_TUPLE_SLUG_RE = re.compile(r"\(\s*'([^']+)'")


def _plugin_migration_dirs() -> list[Path]:
    """Dirs of every package declared under
    ``[project.entry-points."precis.migrations"]`` — resolved
    filesystem-side like :func:`tests._skill_roots.plugin_skill_dirs`
    (values are module paths by convention: ``precis_se.migrations``)."""
    pyproj = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dirs: list[Path] = []
    for name, target in sorted(
        pyproj["project"]["entry-points"].get("precis.migrations", {}).items()
    ):
        d = ROOT / "src" / Path(*target.split(":")[0].split("."))
        assert d.is_dir(), (
            f"precis.migrations entry {name!r} -> {target!r}: {d} missing"
        )
        dirs.append(d)
    return dirs


def _seeded_relation_slugs() -> set[str]:
    """The ``rel=`` vocabulary a skill example may name: every slug any
    migration seeds into ``relations``, the ``Relation`` literal (the
    seed is the authority — ``misattributes`` is seeded but missing from
    the literal), and ``parent`` — the reserved virtual relation, never
    a ``relations`` row (:mod:`precis.handlers._placement`).

    Top-level ``*.sql`` per dir mirrors ``_load_migrations``'s glob:
    ``archive/`` is never applied, ``baseline/`` is generated from these
    same files. ``slug`` is column 1 of every relations INSERT/COPY, so
    the parse is first-field-of-tuple / first-tab-field-of-row.
    """
    from typing import get_args

    from precis.handlers._placement import RESERVED_PARENT_REL
    from precis.store.types import Relation

    slugs = set(get_args(Relation)) | {RESERVED_PARENT_REL}
    for d in [ROOT / "src" / "precis" / "migrations", *_plugin_migration_dirs()]:
        for path in sorted(d.glob("*.sql")):
            sql = path.read_text(encoding="utf-8")
            for values in _RELATIONS_INSERT_RE.findall(sql):
                slugs.update(_TUPLE_SLUG_RE.findall(values))
            for block in _RELATIONS_COPY_RE.findall(sql):
                slugs.update(
                    line.split("\t", 1)[0] for line in block.splitlines() if line
                )
    return slugs


def _verb_kind_call_spans(text: str, *, verbs: str, kind: str) -> list[tuple[int, int]]:
    """Balanced ``(…)`` spans of every ``<verb>(kind='<kind>', …)`` call
    in ``text`` — ``verbs`` is a regex alternation (``put``,
    ``put|edit``) and ``kind=`` must be the call's first argument. A
    ``rel=`` inside such a span can belong to a per-call vocabulary the
    whole-file scan can't see — the alias relation namespace
    (:func:`_alias_call_spans`) or a put-level fold (``_PUT_FOLD_RELS``)
    — instead of the graph ``relations`` seed."""
    spans: list[tuple[int, int]] = []
    opener = re.compile(
        r"\b(?:" + verbs + r")\s*(\()\s*kind\s*=\s*['\"]" + re.escape(kind) + r"['\"]"
    )
    for m in opener.finditer(text):
        start = m.start(1)
        depth = 0
        i = start
        quote: str | None = None
        while i < len(text):
            c = text[i]
            if quote is not None:
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    quote = None
            elif c in "'\"":
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
                if depth == 0:
                    spans.append((start, i + 1))
                    break
            i += 1
    return spans


def _alias_call_spans(text: str) -> list[tuple[int, int]]:
    """Spans of every ``put(kind='alias', …)``/``edit(kind='alias', …)``
    call in ``text`` — a ``rel=`` inside one names the *alias* relation
    vocabulary (``precis.handlers.alias.RELATIONS``), not the graph
    ``relations`` seed, and is judged by
    :func:`test_skill_examples_execute_on_the_live_surface` against the
    live handler instead (td658272: the two namespaces spell the same
    kwarg, and the live surface refuses ``args={'rel': …}`` on alias —
    ``rel`` shadows the declared top-level kwarg — so the alias skill
    *must* teach the top-level spelling)."""
    return _verb_kind_call_spans(text, verbs="put|edit", kind="alias")


def test_skill_rel_examples_use_seeded_relation_slugs() -> None:
    """gr635127 — every graph ``rel='...'`` a skill prints must resolve
    to a seeded relation (or the reserved virtual ``parent``); an agent
    copying an unseeded slug gets a refusal the docs promised would
    work. Whole-file scan, not just fenced code: inline examples and
    ``applies-to:`` front matter carry the same kwarg spelling. A
    ``rel=`` inside a ``kind='alias'`` call is the alias namespace
    (:func:`_alias_call_spans`) — the alias skill's rel vocabulary is
    handler-side, not migration-seeded. A ``rel=`` inside a
    ``put(kind='<kind>', …)`` call may be a put-level fold spelling
    (``_PUT_FOLD_RELS``), legal on that call shape only."""
    allowed = _seeded_relation_slugs()
    bad: list[str] = []
    for path in skill_files():
        text = path.read_text(encoding="utf-8")
        alias_spans = _alias_call_spans(text)
        fold_spans = {
            kind: _verb_kind_call_spans(text, verbs="put", kind=kind)
            for kind in _PUT_FOLD_RELS
        }
        for m in _REL_KWARG_RE.finditer(text):
            if any(a <= m.start() < b for a, b in alias_spans):
                continue  # alias namespace — judged by the live drift gate
            slug = m.group(1)
            if slug in allowed:
                continue
            if any(
                slug in fold_rels
                and any(a <= m.start() < b for a, b in fold_spans[kind])
                for kind, fold_rels in _PUT_FOLD_RELS.items()
            ):
                continue  # put-level fold — legal on that call shape only
            line = text.count("\n", 0, m.start()) + 1
            bad.append(f"  {path.relative_to(ROOT)}:{line}: rel={slug!r}")
    assert not bad, (
        f"{len(bad)} skill example(s) pass rel= values no migration seeds "
        "— an agent copying one gets a refusal. Pick a seeded slug "
        "(precis-relations lists the vocabulary; the reserved virtual "
        "'parent' is legal for folder placement; put-level fold spellings "
        'are scoped to their create {"path": "<kind>/put"} call in _PUT_FOLD_RELS):\n'
        + "\n".join(bad)
    )
