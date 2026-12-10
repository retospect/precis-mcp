"""The gripe dispatch pass's reads on core content, through mcp_dispatch_pg.Content.

``dispatchable`` answers what ``todorows.queues.dispatchable_gripes`` answers:
the live gripes the factory may mint a chain for, release-waiver gripes first,
then hottest score, then oldest. ``holders`` is the one answer to "this gripe
already has work in flight": the live, non-terminal todos that hold it out of
dispatch (a ``fixes`` todo, a plan root, an open ask, a hand build, a
todo-factory build). The candidate read excludes by it and the mint refuses
by it, so the pass and ``core_gripe_run`` cannot disagree.

Reads batch: one ``find`` per STATUS, then one ``tags``, ``links`` and ``get``
call over the survivors; comments are read only for the gripes that reach a
rule that needs them. A caller moves to ``dispatchable`` only after
``scripts/todorows-diff`` (the ``queues.dispatchable_gripes`` check in
``precis.todocore.check``) shows it answers as the old function did; the
differences it names are the copy's:

* the age clock reads the tagging's set time, which the copy kept per tag;
* ``related-to`` has no direction on core, so a todo related from either end
  holds the gripe;
* a claim lease with no expiry still holds (the old test accepted a NULL
  expiry), as the old read did, not as ``tags.claimed`` does;
* ``now`` is the caller's clock, not the transaction's.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from mcp_dispatch_pg import Content, Record

from precis.todocore import comments, plan, read, status, tags
from precis.todocore import links as todocore_links
from precis.todocore import score as todocore_score

#: ``ci_watch``'s worker principal, the nightly workflow and the signature
#: prefix of a pytest identity: the three the old ``TEST_GRIPE_SQL`` joined.
_CI_WATCH_PRINCIPAL = "worker:ci_watch"
_NIGHTLY = "nightly"
_TEST_SIGNATURE = "ci:check.yml:tests/"
_COOLDOWN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?Z"
)
_DOING = "doing"


@dataclass(frozen=True)
class Rules:
    """The pass's constants and the release owner's reservations, as read."""

    statuses: Sequence[str]
    fix_tags: Sequence[str]
    hold_tags: Sequence[str]
    min_age: timedelta
    trust_all: bool
    agent_client_prefix: str
    human_actor_prefix: str
    ci_watch_principal: str
    elsewhere_projects: Collection[str]
    project_skip_prefix: str
    moot_prefix: str
    triage_prefix: str
    ci_signature_tags: Collection[str]
    waiver_prefix: str
    waiver_key: str
    pending_all: bool
    pending_signatures: Collection[str]
    blocker_terminal: Collection[str]
    terminal_todo: Collection[str]
    factory_build_tag: str


@dataclass(frozen=True)
class Pick:
    """One dispatchable gripe."""

    id: int
    title: str
    score: float
    waiver: bool


def _gripes(content: Content, statuses: Iterable[str]) -> Iterator[Record]:
    """Live gripes carrying any of the STATUS values, each once."""
    seen: set[int] = set()
    for value in statuses:
        offset = 0
        while True:
            rows = content.find(
                types="gripe", tags=[f"STATUS:{value}"], limit=1000, offset=offset
            )
            assert isinstance(rows, list)
            for row in rows:
                if row.id not in seen and row.retired_at is None:
                    seen.add(row.id)
                    yield row
            if len(rows) < 1000:
                break
            offset += len(rows)


def is_waiver(row: Record, rules: Rules) -> bool:
    """A release-waiver gripe: the tag prefix and an object ``release_waiver``."""
    return any(
        name.startswith(rules.waiver_prefix) for name in tags.open_names(row)
    ) and isinstance(read.value(row, rules.waiver_key), dict)


def _is_test_gripe(row: Record) -> bool:
    ci = read.value(row, "ci")
    filed_by = read.value(row, "filed_by")
    if not isinstance(ci, dict) or not isinstance(filed_by, dict):
        return False
    sig = ci.get("sig")
    return (
        filed_by.get("principal") == _CI_WATCH_PRINCIPAL
        and ci.get("wf") == _NIGHTLY
        and isinstance(sig, str)
        and sig.startswith(_TEST_SIGNATURE)
        and "::" in sig
    )


def _owned_by_a_release(row: Record, rules: Rules) -> bool:
    """A nightly test gripe the release in flight owns: no chain of its own."""
    if not _is_test_gripe(row):
        return False
    ci = read.value(row, "ci")
    assert isinstance(ci, dict)
    return rules.pending_all or ci.get("sig") in rules.pending_signatures


def _trusted(row: Record, rules: Rules, waiver: bool) -> bool:
    if rules.trust_all or waiver:
        return True
    filed_by = read.value(row, "filed_by")
    filed_by = filed_by if isinstance(filed_by, dict) else {}
    ci = read.value(row, "ci")
    return (
        str(filed_by.get("client") or "").startswith(rules.agent_client_prefix)
        or str(filed_by.get("actor") or "").startswith(rules.human_actor_prefix)
        or (
            isinstance(ci, dict)
            and ci.get("sig") is not None
            and filed_by.get("principal") == rules.ci_watch_principal
        )
    )


def _cooling(row: Record, now: datetime, key: str = "dispatch_cooldown_until") -> bool:
    """The ``meta`` stamp ``key`` is a future time; a malformed one is not."""
    raw = read.text(row, key)
    if raw is None or _COOLDOWN.fullmatch(raw) is None:
        return False
    try:
        return datetime.fromisoformat(raw) > now
    except ValueError:
        return False


def _holds(row: Record, claimed: bool, factory_build_tag: str) -> bool:
    """A related todo that is work in flight, not a plain pointer."""
    return (
        isinstance(read.value(row, "ask"), dict)
        or plan.is_root(row)
        or claimed
        or status.status(row) == _DOING
        or factory_build_tag in tags.open_names(row)
    )


def holders(
    content: Content,
    gripe_ids: Iterable[int],
    *,
    terminal_todo: Collection[str],
    factory_build_tag: str,
    outgoing_only: bool = False,
) -> dict[int, list[int]]:
    """``{gripe: [todo ids, sorted]}`` of the live, non-terminal todos holding it.

    ``outgoing_only`` reads only the ``related-to`` edges leaving the gripe
    (no ``fixes``, no edges arriving): the part of the answer that
    ``related-to`` having no direction on core adds to the old read's.

    A todo holds a gripe when it is linked ``fixes`` to it, or ``related-to``
    and is a plan root, an open ask, a hand build (a live ``claimed-by:``
    lease or STATUS ``doing``) or a todo-factory build. A plain
    ``related-to`` pointer, and any todo with a terminal STATUS, hold
    nothing. A gripe with no holder is absent from the result.
    """
    asked = list(dict.fromkeys(gripe_ids))
    if not asked:
        return {}
    edges = (
        []
        if outgoing_only
        else [
            edge
            for edge in content.links(
                asked, types=["fixes", "related-to"], incoming=True
            )
            if edge.dst is not None
        ]
    )
    edges += [
        edge
        for edge in content.links(asked, types="related-to")
        if edge.dst is not None
    ]
    others = read.live(
        content, {e.dst for e in edges if e.dst is not None}, types=["todo"]
    )
    leases = {
        t.record for t in content.tags(list(others), namespaces=tags.CLAIM_NAMESPACE)
    }
    found: dict[int, set[int]] = defaultdict(set)
    for edge in edges:
        todo = others.get(edge.dst) if edge.dst is not None else None
        if todo is None or status.status_or_open(todo) in terminal_todo:
            continue
        if edge.type == "fixes" or _holds(todo, todo.id in leases, factory_build_tag):
            found[edge.src].add(todo.id)
    return {gid: sorted(ids) for gid, ids in found.items()}


def _moot_since_triage(
    pieces: Sequence[Record], stamped: datetime | None, rules: Rules
) -> bool:
    """The newest ``moot:`` comment postdates the newest ``triage:`` comment and
    the newest STATUS stamp."""
    moots = [
        p.created_at for p in pieces if (p.text or "").startswith(rules.moot_prefix)
    ]
    if not moots:
        return False
    triages = [
        p.created_at for p in pieces if (p.text or "").startswith(rules.triage_prefix)
    ]
    floor = max([*triages, *([stamped] if stamped else [])], default=None)
    return floor is None or max(moots) > floor


def dispatchable(
    content: Content,
    rules: Rules,
    *,
    limit: int,
    supported_projects: bool = True,
    waiver: bool | None = None,
    now: datetime | None = None,
) -> list[Pick]:
    """The next ``limit`` dispatchable gripes, waivers first, hottest, oldest.

    ``supported_projects`` ``False`` selects the gripes naming another
    repository's project instead; ``waiver`` ``True`` keeps release-waiver
    gripes only, ``False`` drops them, ``None`` keeps both.
    """
    if limit <= 0:
        return []
    clock = now or datetime.now(UTC)
    settled = clock - rules.min_age
    elsewhere = set(rules.elsewhere_projects)
    survivors: list[tuple[Record, bool]] = []
    for row in _gripes(content, rules.statuses):
        names = tags.open_names(row)
        flagged = is_waiver(row, rules)
        if waiver is not None and flagged != waiver:
            continue
        if _owned_by_a_release(row, rules):
            continue
        if not _trusted(row, rules, flagged):
            continue
        if not any(name in rules.fix_tags for name in names):
            continue
        projects = {
            name[len("project:") :] for name in names if name.startswith("project:")
        }
        if bool(projects & elsewhere) == supported_projects:
            continue
        if any(name in rules.hold_tags for name in names) or _cooling(row, clock):
            continue
        survivors.append((row, flagged))

    stamps = defaultdict(list)
    for tagging in content.tags([row.id for row, _ in survivors]):
        stamps[tagging.record].append(tagging)
    open_blockers = {
        edge.src
        for edge, _ in todocore_links.blockers(
            content, [row.id for row, _ in survivors], outside=rules.blocker_terminal
        )
    }
    held = holders(
        content,
        [row.id for row, _ in survivors],
        terminal_todo=rules.terminal_todo,
        factory_build_tag=rules.factory_build_tag,
    )
    picks: list[tuple[Pick, datetime]] = []
    for row, flagged in survivors:
        if row.id in open_blockers or row.id in held:
            continue
        marks = stamps[row.id]
        if not flagged:
            triaged = [
                t.set_at
                for t in marks
                if t.name == "STATUS:triaged" or t.name in rules.fix_tags
            ]
            if max(triaged, default=row.created_at) >= settled:
                continue
        signature = bool(set(rules.ci_signature_tags) & set(tags.open_names(row)))
        # Comments are read only for the rules that need them: the note an
        # unsupported-project gripe already carries, and a CI signature's moot.
        pieces = (
            comments.pieces(content, row.id, "gripe_comment")
            if signature or not supported_projects
            else []
        )
        if not supported_projects and any(
            (p.text or "").startswith(rules.project_skip_prefix) for p in pieces
        ):
            continue
        statuses = [t.set_at for t in marks if t.namespace == "STATUS"]
        if signature and _moot_since_triage(pieces, max(statuses, default=None), rules):
            continue
        value = todocore_score.score(content, row.id, clock)
        picks.append(
            (Pick(row.id, row.title or "", value or 0.0, flagged), row.created_at)
        )
    picks.sort(key=lambda p: (not p[0].waiver, -p[0].score, p[1], p[0].id))
    return [p for p, _ in picks[:limit]]


def moot_candidates(
    content: Content,
    rules: Rules,
    *,
    recheck_key: str,
    limit: int,
    now: datetime | None = None,
) -> list[tuple[int, str]]:
    """``(gripe, newest moot comment)`` for the CI-signature gripes whose own
    chain found them fixed: a moot comment newer than the last triage and
    status change, a recheck stamp that has lapsed, no ``hold:no-autoclose``.
    Highest id first, at most ``limit``."""
    clock = now or datetime.now(UTC)
    found: list[tuple[int, str]] = []
    for row in sorted(_gripes(content, rules.statuses), key=lambda r: -r.id):
        text = _moot_text(content, row, rules, recheck_key, clock)
        if text is not None:
            found.append((row.id, text))
            if len(found) == limit:
                break
    return found


def _moot_text(
    content: Content, row: Record, rules: Rules, recheck_key: str, clock: datetime
) -> str | None:
    """The newest ``moot:`` comment when the gripe is a moot candidate, else None."""
    names = tags.open_names(row)
    if not set(rules.ci_signature_tags) & set(names):
        return None
    if "hold:no-autoclose" in names or _cooling(row, clock, recheck_key):
        return None
    pieces = comments.pieces(content, row.id, "gripe_comment")
    statuses = [t.set_at for t in content.tags(row.id) if t.namespace == "STATUS"]
    if not _moot_since_triage(pieces, max(statuses, default=None), rules):
        return None
    moots = [p for p in pieces if (p.text or "").startswith(rules.moot_prefix)]
    newest = max(moots, key=lambda p: (p.created_at, p.pos or 0, p.id))
    return newest.text or ""


def still_moot(
    content: Content,
    id: int,
    rules: Rules,
    *,
    recheck_key: str,
    text: str,
    now: datetime | None = None,
) -> bool:
    """Whether the gripe is still live, still in a dispatch status and still a
    moot candidate whose newest ``moot:`` comment is ``text``: the candidate
    read's answer, asked again. Call it under the gripe's record lock."""
    row = read.one(content, id)
    if row is None or row.retired_at is not None:
        return False
    if status.status(row) not in rules.statuses:
        return False
    clock = now or datetime.now(UTC)
    return _moot_text(content, row, rules, recheck_key, clock) == text


def queued_builds(
    content: Content,
    parents: Iterable[int | None],
    *,
    terminal_todo: Collection[str],
    exclude_todo_chains: bool,
    build_ops: Sequence[str],
    build_task_class: str,
    source_todo_key: str,
    terminal_statuses: Collection[str],
) -> int:
    """How many queued build runs have a live, unfinished, non-generate parent.

    ``parents`` is the parent todo of each queued build run, one entry per
    run. With ``exclude_todo_chains`` a run whose parent sits under a live
    plan root that is ``related-to`` the todo its ``source_todo`` names is
    left out: the gripe pass must not lose slots to todo-sourced builds.
    """
    asked = [p for p in parents if p is not None]
    rows = read.live(content, set(asked))
    usable = {
        id
        for id, row in rows.items()
        if status.status_or_open(row) not in terminal_todo
        and "generate" not in read.meta(row)
    }
    if exclude_todo_chains and usable:
        chains = {
            int(root)
            for root, _gripes, todos, _builds in plan.targets_and_builds(
                content,
                build_ops=build_ops,
                build_task_class=build_task_class,
                terminal_todo_statuses=terminal_todo,
                source_todo_key=source_todo_key,
                terminal_statuses=terminal_statuses,
            )
            if todos
        }
        above = plan.ancestors(content, usable)
        usable = {id for id in usable if not chains & {r.id for r in above[id]}}
    return sum(1 for parent in asked if parent in usable)


def idle_hours(
    content: Content,
    ids: Sequence[int],
    runs: Iterable[datetime | None],
    *,
    now: datetime | None = None,
) -> float:
    """Hours since anything moved on ``ids``: a node's own clock, any tag set
    on it, or the given times of the runs parented on it. Zero when nothing
    is known. A run's times are its creation, claim, start and finish; the
    old job row's ``updated_at`` has no column on ``job.run``."""
    clock = now or datetime.now(UTC)
    moved = [read.updated_at(row) for row in read.records(content, ids).values()]
    moved += [t.set_at for t in content.tags(list(ids))]
    moved += [t for t in runs if t is not None]
    if not moved:
        return 0.0
    return (clock - max(moved)).total_seconds() / 3600.0
