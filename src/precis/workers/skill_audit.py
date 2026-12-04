"""``skill_audit`` — the docs-currency pass (gr690436's spec, voice with
Reto 2026-11-19: "make it a pass, not a one-off").

The shipped skill corpus plus ``docs/runbooks/`` and ``docs/reference/``
were assumed-but-never-verified current. One lit fire walks a bounded
batch of docs — never-audited docs first, most-read skills leading
(``ref_reads`` count, the fetch log's durable counter), weekly re-checks
oldest-first after them — and runs every falsifiable claim in each doc
through :mod:`precis.skill_audit`:

* every call in the call form (``get {"path": "memory/get", …}``) against
  the host's registry — the path names an action, the wrapper takes the
  arguments (same check the ``test_skill_example_drift`` deploy gate runs —
  shared code, one implementation) — and every call left in the old form,
* standalone prose claims the literal checks can't see — the spec's
  local-model leg: one ``SMALL``-tier extraction call per bounded section
  (:func:`_extract_prose_claims`) yields candidate tool/param/flag
  claims, verified deterministically against the served tool surface,
  the named kind and argument position, and the named command's flags,
* repo-relative path claims against the checkout,
* ``PRECIS_*`` env claims against the set the repo actually reads,
* ``<code><digits>`` citation handles against the store,
* the first wire-valid example on a reviewed local dispatch path:
  tag reads, exact numeric memory reads, memory and concept create
  previews with duplicate embedding disabled, memory edit previews,
  and delete previews for file kinds and audited retirement. Samples
  bypass serving traces and read receipts. Skills without an eligible
  example appear in the report.

Doc discovery mirrors what the server serves: skills come from
``load_skills_map()`` — the live index's own walker, so the slug is the
file **stem** (``personas/precis-citation-reviewer.md`` indexes as
``precis-citation-reviewer``) and a wheel-installed worker audits the
same corpus it serves. Runbooks/reference and the path/env legs need a
checkout: the slice worker checkout first, then the ``__file__``-relative
root,
``PRECIS_CHECKOUT_WATCHDOG`` (the shared-server lane names its source
tree even when the running code is a snapshot), then a ``file://``
``direct_url.json``. With none, the fire logs the degraded legs and
records ``"checkout": null`` in its report when invoked directly. The
scheduler skips checkoutless workers before lease claim.

A doc with findings is STALE: its skill anchor ref (minted lazily via
``ensure_skill_ref``) carries ``AUDIT:stale`` so
``search(kind='skill', tag='AUDIT:stale')`` enumerates rotted docs, and a
``fix:docs`` gripe per doc — keyed ``meta.skill_audit_doc`` so a live
tracker suppresses re-filing and bumps instead — carries the offending
lines for a human or coder to land. A complete clean re-audit clears the
skill tag. If extraction or checkout checks are unavailable, existing
stale evidence stays visible. Docs deferred by the per-fire filing cap
are queued in the report and rechecked on the next fire. A human closes
the associated gripe. The gripe records a fingerprint of the document and
findings so closing it suppresses repeat filings for the same evidence.

Dark-gated like ``retention``/``dream_consolidate``: no
``service_config`` row with ``prio > 0`` → all-zeros no-op so the daily
lease advances harmlessly (``precis service prio '*' skill_audit 1``
lights it). The fire's report lands in ``app_settings`` under
:data:`REPORT_KEY`; ``doctor_report.docs_currency_section`` renders it
as the doctor report's docs-currency section. First run produces the
stale list (the spec's acceptance) — no separate report-only stage.

spends=True: the prose-claim leg bills one routed SMALL-tier call per
audited doc; the rest is local SQL, filesystem reads and in-process
dispatch.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from precis import skill_audit as claims
from precis.errors import BadInput, Internal, PrecisError, Upstream
from precis.mcpd.translate import Untranslatable, translate
from precis.runtime.dispatch import _KIND_GATE
from precis.store.types import ChunkInsert, Tag
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from precis.dispatch import Hub
    from precis.runtime import PrecisRuntime
    from precis.store.store import Store

log = logging.getLogger(__name__)

#: The ``service_config`` service name an operator lights (``prio > 0``)
#: to arm the pass — the ``retention`` dark-gate shape.
SERVICE_NAME = "skill_audit"

#: Extraction sections audited per fire — most-read first, so the head of the corpus
#: verifies quickly and the tail spreads over weeks (the spec's
#: "the long tail can go weeks").
MAX_DOCS_PER_FIRE = 24

#: A doc re-audits once it is older than this — weekly re-verification,
#: matching the deploy gate's drift-detection cadence.
RECHECK_S = 7 * 24 * 3600

#: New ``fix:docs`` gripes per fire, max — the bad-sweep flood cap
#: (call_errors' ``MAX_NEW_GRIPES`` precedent).
MAX_NEW_GRIPES = 5

#: ``refs.meta`` key on a filed gripe carrying its doc's audit key — the
#: dedupe fingerprint (call_errors' ``meta.call_cluster`` shape).
META_AUDIT_DOC = "skill_audit_doc"
_META_AUDIT_EVIDENCE = "skill_audit_evidence"

#: ``app_settings`` keys: per-doc last-audit timestamps (the recheck
#: scheduler) and the latest fire's report (the doctor section).
AUDIT_STATE_KEY = "skill_audit:audit_state"
REPORT_KEY = "skill_audit:latest_report"

#: Gripe tags filed alongside ``STATUS:open``.
FIX_TAG = "fix:docs"
ORIGIN_TAG = "origin:skill-audit"

#: STATUS values that keep an audit gripe "live" — the call_errors /
#: health_digest non-terminal convention.
_LIVE_STATUSES = (
    "open",
    "triaged",
    "fixing",
    "ready_for_fix",
    "in_review",
    "verify",
    "auto_verify",
    "user_verify",
    "needs_spec",
    "parked",
)

STALE_TAG = Tag.closed("AUDIT", "stale")


# ── doc discovery ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DocTarget:
    """One auditable doc.

    ``key`` is the dedupe/report id — ``skill:<slug>`` for a shipped
    skill, ``doc:<relative path>`` for a runbook/reference page.
    ``skill_slug`` (skills only) names the lazy anchor ref the
    ``AUDIT:stale`` tag lands on — the index's file *stem*, matching the
    cite_key ``_stale_slugs_for`` joins on. ``path`` holds a checkout
    file; ``text`` holds a resource-loaded body (skills are read from
    the package, so a wheel install audits the corpus it serves).
    """

    key: str
    path: Path | None = None
    skill_slug: str | None = None
    text: str | None = None

    def read(self) -> str:
        if self.text is not None:
            return self.text
        if self.path is None:
            raise ValueError(f"{self.key}: neither path nor text")
        return self.path.read_text(encoding="utf-8")


def _repo_root() -> Path | None:
    """The checkout this code runs from, or ``None`` when none is
    discoverable — the path/env-claim checks and the runbook/reference
    corpus only exist against a checkout.

    Discovery, in order: the slice worker checkout, the ``__file__``-relative root of a dev
    checkout; ``PRECIS_CHECKOUT_WATCHDOG`` (the shared-server lane names
    its source tree even when the running code is a wheel snapshot —
    :func:`precis.install_watchdog.watched_checkout_root`); a local
    ``file://`` ``direct_url.json`` (editable/path pip installs record
    their source).
    """
    from precis.workers.job_types.run_slice import slice_root

    try:
        checkout = slice_root()
    except (RuntimeError, OSError):
        pass
    else:
        if (checkout / "pyproject.toml").is_file():
            return checkout
    root = Path(__file__).resolve().parents[3]
    if (root / "pyproject.toml").is_file():
        return root
    from precis.install_watchdog import watched_checkout_root

    watched = watched_checkout_root()
    if watched is not None and (watched / "pyproject.toml").is_file():
        return watched
    return _dist_source_root()


def _dist_source_root() -> Path | None:
    """The install's ``direct_url.json`` source when it names a local
    checkout — a ``pip install -e``/path install keeps ``file:///…``;
    a ``git+https`` wheel points at a remote URL and yields ``None``."""
    import importlib.metadata

    try:
        distribution = importlib.metadata.distribution("precis-mcp")
        raw = distribution.read_text("direct_url.json")
    except (importlib.metadata.PackageNotFoundError, OSError, UnicodeError):
        log.debug(
            "skill_audit: precis-mcp distribution metadata unreadable", exc_info=True
        )
        return None
    if not raw:
        return None
    try:
        url = json.loads(raw).get("url") or ""
    except json.JSONDecodeError:
        return None
    if not url.startswith("file://"):
        return None
    root = Path(url.removeprefix("file://"))
    return root if (root / "pyproject.toml").is_file() else None


def _skill_doc_targets(repo_root: Path | None = None) -> list[DocTarget]:
    """Every skill the live index serves — ``load_skills_map()``'s own
    walk (builtin + ``precis.skills`` plugin roots, ``__``-skipped,
    first-writer dedupe), keyed by file *stem* exactly as the index
    names it: ``personas/precis-citation-reviewer.md`` audits as
    ``precis-citation-reviewer``, so a persona finding tags an anchor
    ``search(kind='skill')`` can actually surface. Resource-loaded, so
    a wheel install audits the same corpus it serves."""
    from precis.utils.skill_common import load_skills_map

    corpus = load_skills_map()
    paths: dict[str, Path] = {}
    if repo_root is not None:
        for path in sorted((repo_root / "src/precis/data/skills").rglob("*.md")):
            if (
                path.stem in corpus
                and path.read_text(encoding="utf-8") == corpus[path.stem]
            ):
                paths.setdefault(path.stem, path)
    return [
        DocTarget(f"skill:{slug}", path=paths.get(slug), skill_slug=slug, text=text)
        for slug, text in sorted(corpus.items())
    ]


def _docs_targets(repo_root: Path | None) -> list[DocTarget]:
    if repo_root is None:
        return []
    targets: list[DocTarget] = []
    for sub in ("docs/runbooks", "docs/reference"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.md")):
            rel = p.relative_to(repo_root).as_posix()
            targets.append(DocTarget(f"doc:{rel}", p))
    return targets


# ── prioritisation ────────────────────────────────────────────────────


def _read_audit_state(store: Store) -> dict[str, str]:
    from precis.budget import settings as app_settings

    raw = app_settings.get_setting(store, AUDIT_STATE_KEY)
    if not raw:
        return {}
    try:
        state = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return {str(k): str(v) for k, v in state.items()} if isinstance(state, dict) else {}


def _write_audit_state(store: Store, state: dict[str, str]) -> None:
    from precis.budget import settings as app_settings

    try:
        app_settings.set_setting(store, AUDIT_STATE_KEY, json.dumps(state))
    except Exception:
        # Losing the cursor only re-audits sooner than RECHECK_S — safe.
        log.exception("skill_audit: audit-state write failed")


def _read_counts(store: Store) -> dict[str, int]:
    """``{skill slug: total reads}`` from ``ref_reads`` (agent + human) —
    the fetch log's per-ref counter (gr524009). Empty before the table
    exists: priority then falls back to path order."""
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ri.id_value, rr.n_agent + rr.n_human "
                "FROM ref_reads rr "
                "JOIN refs r ON r.ref_id = rr.ref_id AND r.kind = 'skill' "
                "JOIN ref_identifiers ri ON ri.ref_id = r.ref_id "
                "AND ri.id_kind = 'cite_key'"
            ).fetchall()
    except Exception:
        log.debug("skill_audit: ref_reads unavailable", exc_info=True)
        return {}
    return {str(r[0]): int(r[1]) for r in rows}


def _ordered_targets(
    targets: list[DocTarget], reads: dict[str, int]
) -> list[DocTarget]:
    """Most-read skills first (by read count), then never-read skills,
    then runbook/reference docs (no fetch log) by path."""

    def _rank(t: DocTarget) -> tuple[int, int, str]:
        if t.skill_slug is None:
            return (2, 0, t.key)
        n = reads.get(t.skill_slug, 0)
        return (0, -n, t.key) if n > 0 else (1, 0, t.key)

    return sorted(targets, key=_rank)


def _audited_at(state: dict[str, str], key: str) -> datetime | None:
    raw = state.get(key)
    if raw is None:
        return None
    try:
        at = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    return at if at.tzinfo is not None else None  # naive stamp → audit it


def _select_batch(
    ordered: list[DocTarget],
    state: dict[str, str],
    now: datetime,
    cap: int,
) -> list[DocTarget]:
    """The fire's batch, capped per fire: first every never-audited doc
    in priority order (so the whole corpus gets its first audit before
    anything repeats), then docs whose last audit is older than
    :data:`RECHECK_S`, oldest audit first — a re-check can never crowd
    out an unaudited doc."""
    fresh: list[DocTarget] = []
    due: list[tuple[datetime, DocTarget]] = []
    for t in ordered:
        at = _audited_at(state, t.key)
        if at is None:
            fresh.append(t)
        elif (now - at).total_seconds() >= RECHECK_S:
            due.append((at, t))
    due.sort(key=lambda p: p[0])
    return (fresh + [t for _at, t in due])[:cap]


# ── the local-model extraction leg ────────────────────────────────────

#: Section text cap per extraction call — the SMALL rung's prompt budget.
_EXTRACT_DOC_CAP = 40_000


def _extraction_sections(text: str) -> Iterator[tuple[int, str]]:
    """Yield zero-based line offsets and bounded sections.

    Split at newlines where possible. A single overlong line needs multiple
    fragments, each grounded against the same source line.
    """
    start = offset = 0
    while start < len(text):
        end = min(start + _EXTRACT_DOC_CAP, len(text))
        if end < len(text):
            newline = text.rfind("\n", start, end)
            if newline >= start:
                end = newline + 1
        section = text[start:end]
        yield offset, section
        offset += section.count("\n")
        start = end


def _extract_sections(
    sections: list[tuple[int, str]],
    extract: Callable[[str], list[claims.ProseClaim] | None],
    key: str,
) -> tuple[list[claims.ProseClaim], bool]:
    found: list[claims.ProseClaim] = []
    complete = True
    for offset, section in sections:
        try:
            reply = extract(section)
        except Exception:
            log.debug("skill_audit: prose extraction failed for %s", key, exc_info=True)
            reply = None
        if reply is None:
            complete = False
            continue
        line_count = len(section.splitlines())
        found.extend(
            replace(c, line=c.line + offset) for c in reply if 1 <= c.line <= line_count
        )
    return found, complete


def _extract_prose_claims(text: str) -> list[claims.ProseClaim] | None:
    """One SMALL-tier extraction call for one section — the spec's
    local-model claim leg (gr690436). Returns the parsed claims, or
    ``None`` when the route won't serve (paused/error/unparseable
    answer): the leg is *advisory*, so a model outage skips it rather
    than failing the doc or stalling the deterministic checks."""
    from precis.utils.llm.router import LlmRequest, Tier, route

    try:
        res = route(
            LlmRequest(
                tier=Tier.SMALL,
                placement="local",
                prompt=(claims.EXTRACTION_PROMPT + "\n<<<DOC\n" + text + "\nDOC>>>\n"),
                source="skill_audit:extract",
                work_class="background",
                max_tokens=1200,
            )
        )
    except Exception:
        log.debug("skill_audit: extraction route raised", exc_info=True)
        return None
    if res.error or res.paused or not res.text:
        return None
    return claims.parse_extraction(res.text)


# ── handle + sampled-call probes ──────────────────────────────────────


def _make_handle_probe(store: Store):
    """``resolve_handle(kind, ref_id)`` — retired resolves (a doc citing
    history is not stale); only an absent row is a dead pointer."""

    def _probe(kind: str, ref_id: int) -> bool:
        return store.get_ref(kind=kind, id=ref_id, include_deleted=True) is not None

    return _probe


def _safe_sample(
    hub: Hub, verb: str, kind: str | None, flat: dict[str, Any]
) -> dict[str, Any] | None:
    """Allow reviewed local reads and explicitly scoped preview doors.

    ``verb``, ``kind`` and ``flat`` are what the kind's wrapper forwarded for
    the sampled call: today's verb, the kind, the arguments under the names the
    handler reads, none of them folded yet. Returns the dispatch payload to
    run, or ``None`` for a call that is not on the reviewed list."""
    handler = hub.handlers.get(kind) if isinstance(kind, str) else None
    if kind is None or handler is None or not handler.spec.supports(verb):
        return None
    if (
        verb == "get"
        and kind == "memory"
        and type(flat.get("id")) is int
        and set(flat) == {"id"}
    ):
        return {"kind": kind, "id": flat["id"]}
    if (
        verb == "get"
        and kind == "tag"
        and set(flat) <= {"id", "scope", "page", "page_size"}
    ):
        extras = {k: v for k, v in flat.items() if k != "id"}
        payload: dict[str, Any] = {"kind": kind}
        if "id" in flat:
            payload["id"] = flat["id"]
        if extras:
            payload["__extras__"] = extras
        return payload
    if (
        verb == "put"
        and kind in {"memory", "concept"}
        # The preview can call a configured embedder for duplicate hints.
        and hub.embedder is None
        and isinstance(flat.get("text"), str)
        and set(flat) <= {"text", "title", "tags", "dry_run"}
        and ("title" not in flat or kind == "memory")
    ):
        # The documented dry_run value is replaced: the preview is forced.
        return {
            "kind": kind,
            **{k: v for k, v in flat.items() if k != "dry_run"},
            "dry_run": True,
        }
    if (
        verb == "edit"
        and kind == "memory"
        and isinstance(flat.get("id"), (str, int))
        and flat.get("mode", "find-replace") in ("find-replace", "replace")
        and isinstance(flat.get("text", ""), str)
        and set(flat) <= {"id", "mode", "title", "text", "find", "dry_run"}
    ):
        return {
            "kind": kind,
            **{k: v for k, v in flat.items() if k != "dry_run"},
            "dry_run": True,
        }
    if verb == "delete" and isinstance(flat.get("id"), (str, int)):
        # The file handlers share PlaintextHandler.delete. The audited
        # retirement handlers return their preview before retiring a ref.
        if kind in {"plaintext", "markdown", "tex"} and set(flat) <= {
            "id",
            "reason",
            "dry_run",
        }:
            return {
                "kind": kind,
                **{k: v for k, v in flat.items() if k != "dry_run"},
                "dry_run": True,
            }
        if kind in {"memory", "finding"} and set(flat) <= {
            "id",
            "reason",
            "dry_run",
            "superseded_by",
        }:
            return {
                "kind": kind,
                **{k: v for k, v in flat.items() if k != "dry_run"},
                "dry_run": True,
            }
    return None


def _sample_live_call(
    rt: PrecisRuntime,
    hub: Hub,
    text: str,
    skip_lines: frozenset[int] = frozenset(),
) -> tuple[bool, tuple[int, str, str] | None]:
    """Return whether a sample was eligible and any wire or live finding.

    Each sampled call is resolved on the host's registry, as the host would
    resolve it, and the wrapper's forwarded verb is what is judged and run:
    the reviewed shapes of :func:`_safe_sample` go through the dispatch core
    with ``dry_run`` forced on a preview. Calls on ``skip_lines`` already
    carry a static finding and are not sampled, so a separate eligible
    example still runs."""

    def check_kind(_verb: str, routed: dict[str, Any]) -> None:
        if routed.get("kind") != kind:
            raise BadInput(
                "audit sample changed kind during routing",
                next="use an address that resolves within the documented kind",
            )

    for tool, arguments, line, rendered in claims.iter_sample_calls(text):
        if line in skip_lines:
            continue
        wire_errors = claims.wire_name_findings(tool, arguments)
        if wire_errors:
            return False, (line, wire_errors[0], rendered)
        recorder = claims.Recorder()
        refusal, refused = claims.dry_run(tool, arguments, recorder)
        if refused:
            return False, (
                line,
                f"sampled call refused by the call form: {refusal.splitlines()[0]}",
                rendered,
            )
        if len(recorder.calls) != 1:
            continue  # nothing forwarded: a static action, no precis handler
        verb, kind, flat = recorder.calls[0]
        payload = _safe_sample(hub, verb, kind, flat)
        if payload is None:
            continue
        token = _KIND_GATE.set(check_kind)
        try:
            # Run the dispatch core without publishing search traces,
            # exact-read receipts, or call-ledger rows for documentation.
            with hub.request_scope(verb=verb):
                rt._dispatch_with_retry(verb, payload)
        except (Internal, Upstream):
            raise
        except PrecisError as exc:
            body = exc.cause
            if any(pattern.search(body) for pattern in claims.LIVE_DRIFT_RES):
                return True, (
                    line,
                    f"sampled call refused by live dispatch: {body[:140]}",
                    rendered,
                )
        finally:
            _KIND_GATE.reset(token)
        return True, None
    return False, None


# ── gripe lifecycle ───────────────────────────────────────────────────


def _live_audit_gripes(store: Store) -> dict[str, int]:
    """``{doc key: gripe ref_id}`` for live (non-retired, non-terminal
    STATUS) gripes carrying the ``meta.skill_audit_doc`` key."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.meta->>%s
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND r.meta ? %s
               AND t.namespace = 'STATUS' AND t.value = ANY(%s)
            """,
            (META_AUDIT_DOC, META_AUDIT_DOC, list(_LIVE_STATUSES)),
        ).fetchall()
    return {str(key): int(ref_id) for ref_id, key in rows if key}


def _closed_audit_evidence(store: Store) -> set[tuple[str, str]]:
    """Load fingerprints from terminal audit trackers."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.meta->>%s, r.meta->>%s
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.meta ? %s AND r.meta ? %s
               AND t.namespace = 'STATUS' AND NOT (t.value = ANY(%s))
            """,
            (
                META_AUDIT_DOC,
                _META_AUDIT_EVIDENCE,
                META_AUDIT_DOC,
                _META_AUDIT_EVIDENCE,
                list(_LIVE_STATUSES),
            ),
        ).fetchall()
    return {(str(key), str(evidence)) for key, evidence in rows}


def _evidence_fingerprint(text: str, findings: list[claims.DocFinding]) -> str:
    evidence = sorted({(f.line, f.check, f.detail, f.claim) for f in findings})
    return hashlib.sha256(json.dumps([text, evidence]).encode("utf-8")).hexdigest()


def _anchor_doc_gripe(store: Store, skill_ref_id: int) -> int | None:
    """A live ``fix:docs`` gripe already tracking this skill's anchor —
    human- or auto-filed — so the pass never files a second live
    tracker for the same doc."""
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT g.ref_id
              FROM links l
              JOIN refs g ON g.ref_id = l.src_ref_id
             WHERE l.dst_ref_id = %s
               AND g.kind = 'gripe' AND g.retired_at IS NULL
               AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t
                            ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = g.ref_id
                             AND t.namespace = 'OPEN' AND t.value = %s)
               AND EXISTS (SELECT 1 FROM ref_tags rt2 JOIN tags t2
                            ON t2.tag_id = rt2.tag_id
                           WHERE rt2.ref_id = g.ref_id
                             AND t2.namespace = 'STATUS'
                             AND t2.value = ANY(%s))
             ORDER BY g.ref_id LIMIT 1
            """,
            (skill_ref_id, FIX_TAG, list(_LIVE_STATUSES)),
        ).fetchone()
    return int(row[0]) if row is not None else None


def _findings_lines(findings: list[claims.DocFinding]) -> list[str]:
    return [f"  L{f.line} [{f.check}] {f.detail} — `{f.claim}`" for f in findings]


_DIFF_CAP = 6000
_PROSE_MATCH_CUTOFF = 0.8

#: Top-level dirs a repo-path claim resolves under — the same allow-list
#: :mod:`precis.skill_audit`'s path detector matches.
_PATH_ROOTS = (
    "src",
    "scripts",
    "docs",
    "tests",
    "deploy",
    "ops",
    "docker",
    "guide",
    "bench",
    "examples",
    "packaging",
    "hexfold",
    "metadocs",
)


def _repo_paths(repo_root: Path) -> list[str]:
    """Repo-relative file paths under the claim roots — the candidate set
    a dead path is matched against for its proposed replacement."""
    import os

    out: list[str] = []
    for top in _PATH_ROOTS:
        base = repo_root / top
        if not base.is_dir():
            continue
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv"}]
            for name in files:
                out.append((Path(dirpath) / name).relative_to(repo_root).as_posix())
    return out


_CALL_ONLY_LINE = re.compile(r"^[>*\-\s]*`*[a-z_]+ \{.*\}`*$")


def _rewrite_line(
    f: claims.DocFinding,
    line: str,
    repo_paths: list[str],
    env_vocab: frozenset[str] | None,
    repo_root: Path | None,
) -> tuple[str | None, str]:
    """The proposed replacement for the offending ``line`` (``""`` means
    delete it), or a reason when no mechanical fix exists."""
    if f.check in {"tool", "param", "flag"} and f.prose is not None:
        name = f.claim if f.check == "tool" else f.prose.name
        candidates = claims.prose_name_candidates(f, repo_root)
        near = difflib.get_close_matches(
            name, candidates, n=2, cutoff=_PROSE_MATCH_CUTOFF
        )
        if not near:
            return None, f"no close match for {name!r}"
        if len(near) > 1:
            return None, f"multiple close matches for {name!r}"
        updated = re.sub(
            rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)", near[0], line
        )
        return (
            (updated, "")
            if updated != line
            else (None, "name absent from the proposed line")
        )

    if f.check == "path":
        near = difflib.get_close_matches(f.claim, repo_paths, n=1, cutoff=0.75)
        return (
            (line.replace(f.claim, near[0]), "") if near else (None, "no close match")
        )
    if f.check == "env" and env_vocab:
        near = difflib.get_close_matches(f.claim, sorted(env_vocab), n=1, cutoff=0.8)
        return (
            (line.replace(f.claim, near[0]), "") if near else (None, "no close match")
        )
    if f.check == "old-form" and f.claim in line:
        # The claim is the call as written (clipped when long, then it is
        # not found): the translator's text replaces it.
        try:
            return line.replace(f.claim, translate(f.claim)), ""
        except Untranslatable as exc:
            return None, f"convert by hand ({exc.reason})"
    if f.check in {"call", "sample"}:
        # A whole call on one line: propose dropping that example line.
        # Only when the line is nothing but the call; prose around it
        # (``Use `serch` (see `get {...}`)``) needs a human edit.
        stripped = line.strip()
        if _CALL_ONLY_LINE.match(stripped) and stripped.count("{") == stripped.count(
            "}"
        ):
            return "", ""
    return None, "no mechanical rewrite"


def _proposed_diff(
    target: DocTarget,
    text: str,
    findings: list[claims.DocFinding],
    repo_root: Path | None,
    env_vocab: frozenset[str] | None,
    repo_paths: list[str],
) -> str:
    """The fix lane's proposal: a unified diff of mechanical rewrites
    (path/env → nearest live spelling, a stale one-line call → dropped)
    plus the findings that need a human rewrite. A proposal, never
    applied by the pass."""
    lines = text.splitlines()
    edits: dict[int, str] = {}
    manual: dict[claims.DocFinding, str] = {}
    # Prose/path/env corrections first, so a whole-line call drop never
    # discards a correction that shares its line.
    ordered = sorted(findings, key=lambda f: f.check in {"call", "sample"})
    for f in ordered:
        i = f.line - 1
        if not 0 <= i < len(lines):
            manual[f] = "source line unavailable"
            continue
        new, reason = _rewrite_line(
            f, edits.get(i, lines[i]), repo_paths, env_vocab, repo_root
        )
        if new is None:
            manual[f] = reason
        elif new == "" and i in edits:
            manual[f] = "line carries another proposed correction"
        else:
            edits[i] = new
    rel = None
    if target.path is not None:
        if repo_root is not None:
            try:
                rel = target.path.relative_to(repo_root).as_posix()
            except ValueError:
                pass
    out: list[str] = []
    if edits and rel is None:
        for f in findings:
            manual.setdefault(f, "no checkout-relative path for the document")
    if edits and rel is not None:
        new_lines = [
            edits.get(i, ln) for i, ln in enumerate(lines) if edits.get(i) != ""
        ]
        diff = "\n".join(
            difflib.unified_diff(
                lines, new_lines, f"a/{rel}", f"b/{rel}", lineterm="", n=1
            )
        )
        if len(diff) > _DIFF_CAP:
            diff = diff[:_DIFF_CAP].rsplit("\n", 1)[0] + "\n… (diff truncated)"
        out += ["Proposed diff:", "```diff", diff, "```"]
    if manual:
        out += ["", "No mechanical rewrite — needs a human edit:"]
        out.extend(
            f"{line} — no patch: {reason}"
            for line, reason in zip(
                _findings_lines(list(manual)), manual.values(), strict=True
            )
        )
    return "\n".join(out)


def _gripe_body(
    target: DocTarget,
    findings: list[claims.DocFinding],
    sample: tuple[int, str, str] | None,
    now: datetime,
    proposal: str,
) -> str:
    lines = [
        f"skill_audit fingerprint: {target.key}",
        f"{target.key} carries {len(findings)} falsifiably-stale claim(s) "
        f"(audit {now:%Y-%m-%d}):",
        "",
        *(_findings_lines(findings)),
    ]
    if sample is not None:
        lines += ["", f"  L{sample[0]} [sample] {sample[1]} — `{sample[2][:120]}`"]
    lines += [
        "",
        proposal,
        "",
        "Land by editing the doc (a missing param/path/handle means the "
        "doc's spelling is wrong, not the server's) — the next audit "
        "re-checks and lifts AUDIT:stale.",
        "Auto-filed by the skill_audit cadence (gr690436).",
    ]
    return "\n".join(lines)


def _gripe_title(target: DocTarget, findings: list[claims.DocFinding]) -> str:
    head = findings[0].claim if findings else "stale claims"
    title = f"{FIX_TAG} — {target.key}: {len(findings)} stale claim(s) — {head}"
    return title[:197].rstrip() + "…" if len(title) > 200 else title


def _file_gripe(
    store: Store,
    target: DocTarget,
    findings: list[claims.DocFinding],
    sample: tuple[int, str, str] | None,
    skill_ref_id: int | None,
    now: datetime,
    proposal: str,
    fingerprint: str,
) -> int:
    """One ``fix:docs`` gripe per stale doc — the call_errors filing
    shape (insert_ref + body chunk + STATUS:open + tags, one tx)."""
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="gripe",
            slug=None,
            title=_gripe_title(target, findings),
            meta={META_AUDIT_DOC: target.key, _META_AUDIT_EVIDENCE: fingerprint},
            conn=conn,
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text=_gripe_body(target, findings, sample, now, proposal),
                    meta={"chunk_kind": "gripe_body"},
                )
            ],
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.add_tag(ref.id, Tag.open(FIX_TAG), set_by="system", conn=conn)
        store.add_tag(ref.id, Tag.open(ORIGIN_TAG), set_by="system", conn=conn)
        store.add_tag(
            ref.id, STALE_TAG, set_by="system", replace_prefix=True, conn=conn
        )
        if skill_ref_id is not None:
            store.add_link(
                src_ref_id=int(ref.id),
                dst_ref_id=skill_ref_id,
                relation="related-to",
                set_by="system",
                conn=conn,
            )
    return int(ref.id)


def _bump_gripe(
    store: Store,
    gripe_id: int,
    target: DocTarget,
    findings: list[claims.DocFinding],
    sample: tuple[int, str, str] | None,
    now: datetime,
    proposal: str,
    fingerprint: str,
) -> None:
    """Append the fresh finding set — the tracker stays live, the
    evidence stays current."""
    next_pos = len(store.chunks.list_chunks_for_ref(gripe_id))
    lines = [
        f"skill_audit {now:%Y-%m-%d}: still stale — {len(findings)} finding(s):",
        *(_findings_lines(findings)),
    ]
    if sample is not None:
        lines.append(f"  L{sample[0]} [sample] {sample[1]}")
    lines += ["", proposal]
    with store.tx() as conn:
        store.chunks.insert_chunks(
            gripe_id,
            [
                ChunkInsert(
                    ord=next_pos,
                    text="\n".join(lines),
                    meta={"chunk_kind": "gripe_comment"},
                )
            ],
            conn=conn,
        )
        store.stamp_ref_meta(gripe_id, {_META_AUDIT_EVIDENCE: fingerprint}, conn=conn)


# ── report ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _DocOutcome:
    target: DocTarget
    findings: list[claims.DocFinding] = field(default_factory=list)
    sample: tuple[int, str, str] | None = None
    complete: bool = True
    eligible_sample: bool = False

    @property
    def stale(self) -> bool:
        return bool(self.findings or self.sample)


def _write_report(
    store: Store,
    outcomes: list[_DocOutcome],
    now: datetime,
    targets: list[DocTarget],
    state: dict[str, str],
    repo_root: Path | None,
    previous: dict[str, Any],
    pending: dict[str, None],
) -> bool:
    """Persist the cumulative report: every doc still known stale (this
    fire's findings replace a doc's earlier entry, a clean re-audit drops
    it, docs not in the batch keep theirs) plus corpus totals — a later
    clean batch never hides an earlier stale one."""
    from precis.budget import settings as app_settings

    valid = {t.key for t in targets}
    prev = previous
    no_sample = set(prev.get("no_sample") or []) & valid
    stale: dict[str, dict[str, Any]] = {
        str(d["doc"]): d
        for d in prev.get("stale") or []
        if isinstance(d, dict)
        and (
            str(d.get("doc")) in valid
            or (repo_root is None and str(d.get("doc")).startswith("doc:"))
        )
    }
    for o in outcomes:
        if o.target.skill_slug is not None:
            if o.eligible_sample:
                no_sample.discard(o.target.key)
            else:
                no_sample.add(o.target.key)
        if not o.stale and o.complete:
            stale.pop(o.target.key, None)
        if not o.stale:
            continue
        previous = stale.get(o.target.key, {}).get("findings", [])
        stale[o.target.key] = {
            "doc": o.target.key,
            "findings": [
                {"line": f.line, "check": f.check, "detail": f.detail}
                for f in o.findings
            ]
            + (
                [{"line": o.sample[0], "check": "sample", "detail": o.sample[1]}]
                if o.sample
                else []
            ),
        }
        if not o.complete:
            current = stale[o.target.key]["findings"]
            current.extend(f for f in previous if f not in current)
    doc = {
        "incomplete": sum(1 for o in outcomes if not o.complete),
        "at": now.isoformat(),
        "audited": len(state),
        "skills_total": sum(1 for t in targets if t.skill_slug is not None),
        "docs_total": (
            sum(1 for t in targets if t.skill_slug is None)
            if repo_root is not None
            else prev.get("docs_total", 0)
        ),
        # ``None`` = no checkout discoverable this fire — the doctor
        # section says the runbook/path/env legs were off, so a wheel-
        # installed worker never reads as "0 runbooks audited".
        "checkout": str(repo_root) if repo_root is not None else None,
        "stale": [stale[k] for k in sorted(stale)],
        "no_sample": sorted(no_sample),
        "pending_gripes": list(pending),
    }
    try:
        app_settings.set_setting(store, REPORT_KEY, json.dumps(doc))
    except Exception:
        log.exception("skill_audit: report write failed")
        return False
    return True


def read_report(store: Store) -> dict[str, Any] | None:
    """The latest fire's report blob (``None`` before the first fire) —
    :func:`precis.workers.doctor_report.docs_currency_section` renders it."""
    from precis.budget import settings as app_settings

    raw = app_settings.get_setting(store, REPORT_KEY)
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


# ── the pass ──────────────────────────────────────────────────────────


def skill_audit_enabled(store: Store) -> bool:
    """The dark gate: some ``service_config`` row lights ``skill_audit``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM service_config WHERE service = %s AND prio > 0 LIMIT 1",
            (SERVICE_NAME,),
        ).fetchone()
    return row is not None


def run_skill_audit_pass(
    store: Store,
    *,
    repo_root: Path | None = None,
    targets: list[DocTarget] | None = None,
    max_docs: int = MAX_DOCS_PER_FIRE,
    max_new_gripes: int = MAX_NEW_GRIPES,
    hub: Hub | None = None,
    now: datetime | None = None,
    prose_extract: Callable[[str], list[claims.ProseClaim] | None] | None = None,
) -> BatchResult:
    """One audit fire.

    ``claimed`` = docs audited this fire; ``ok`` = docs audited clean or
    handled (tagged + tracked) without an internal fault; ``failed`` =
    docs whose audit raised. ``extra`` carries the fire's report summary
    for the ``worker_logs`` digest row. ``prose_extract`` overrides the
    local-model claim extractor (tests; ``None`` →
    :func:`_extract_prose_claims`, itself soft-fail).
    """
    now = now or datetime.now(UTC)
    if not skill_audit_enabled(store):
        log.info("skill_audit: dark — no live service_config row with prio > 0; no-op")
        return BatchResult(handler="skill_audit", claimed=0, ok=0, failed=0)

    if repo_root is None:
        repo_root = _repo_root()
    if repo_root is None:
        log.warning(
            "skill_audit: no checkout discoverable — runbook/reference "
            "docs and path/env/flag claims are uncheckable this fire "
            "(set PRECIS_CHECKOUT_WATCHDOG on wheel installs)"
        )
    if hub is None:
        from precis.config import PrecisConfig
        from precis.dispatch import boot

        config = PrecisConfig()
        hub = boot(
            store=store,
            precis_root=config.root,
            precis_roots=config.roots,
            python_roots=config.python_roots,
            md_roots=config.md_roots,
            boot_writes=False,
        )
        # Store-backed boot supplies a mock embedder by default. Audit previews
        # only validate the call, so omit duplicate searches on this private hub.
        hub.embedder = None
    extract = prose_extract if prose_extract is not None else _extract_prose_claims

    if targets is None:
        targets = _ordered_targets(
            _skill_doc_targets(repo_root) + _docs_targets(repo_root),
            _read_counts(store),
        )
    state = _read_audit_state(store)
    valid_keys = {t.key for t in targets}
    state = {
        k: v
        for k, v in state.items()
        if k in valid_keys or (repo_root is None and k.startswith("doc:"))
    }
    previous = read_report(store) or {}
    pending = dict.fromkeys(
        key
        for key in previous.get("pending_gripes") or []
        if key in valid_keys or (repo_root is None and key.startswith("doc:"))
    )
    by_key = {target.key: target for target in targets}
    retry = [by_key[key] for key in pending if key in by_key][
        : min(max_docs, max_new_gripes)
    ]
    retry_keys = {target.key for target in retry}
    batch = retry + _select_batch(
        [target for target in targets if target.key not in retry_keys],
        state,
        now,
        len(targets),
    )
    if not batch:
        return BatchResult(
            handler="skill_audit",
            claimed=0,
            ok=0,
            failed=0,
            extra={"docs_total": len(targets)},
        )

    env_vocab = claims.collect_env_vocab(repo_root) if repo_root is not None else None
    resolve_handle = _make_handle_probe(store)
    live_gripes = _live_audit_gripes(store)
    closed_evidence = _closed_audit_evidence(store)
    repo_paths: list[str] | None = None

    # The sampled-call surface is built lazily — only once a doc yields
    # a sample worth running (most fires touch read-only examples).
    rt: PrecisRuntime | None = None
    filed = failed = claimed = 0
    remaining = min(max_docs, MAX_DOCS_PER_FIRE)
    outcomes: list[_DocOutcome] = []
    for target in batch:
        if remaining <= 0:
            break
        try:
            text = target.read()
        except Exception:
            log.exception("skill_audit: could not read %s", target.key)
            failed += 1
            claimed += 1
            remaining -= 1
            if target.key in pending:
                pending[target.key] = pending.pop(target.key)
            continue
        sections = list(islice(_extraction_sections(text), remaining + 1))
        cost = max(1, len(sections))
        if cost > remaining:
            continue
        remaining -= cost
        claimed += 1
        if target.key in pending:
            pending[target.key] = pending.pop(target.key)
        try:
            aspirational = claims.is_aspirational(text)
            prose, complete = (
                ([], False)
                if aspirational
                else _extract_sections(sections, extract, target.key)
            )
            findings = claims.audit_doc_text(
                text,
                repo_root=repo_root,
                env_vocab=env_vocab,
                resolve_handle=resolve_handle,
                prose_claims=prose,
            )
            sample: tuple[int, str, str] | None = None
            eligible_sample = False
            if not aspirational:
                if rt is None:
                    from precis.config import PrecisConfig
                    from precis.runtime import PrecisRuntime

                    # track_ref_reads=False: a doc's own audit must not
                    # bump the ref_reads counts and last_recalled_at
                    # stamps that drive its priority (review td775746).
                    rt = PrecisRuntime(
                        config=PrecisConfig(), hub=hub, track_ref_reads=False
                    )
                eligible_sample, sample = _sample_live_call(
                    rt,
                    hub,
                    text,
                    frozenset(f.line for f in findings if f.check == "call"),
                )
            outcome = _DocOutcome(
                target,
                findings,
                sample,
                complete=repo_root is not None and complete,
                eligible_sample=eligible_sample,
            )

            skill_ref_id: int | None = None
            proposal = ""
            if outcome.stale:
                pending[target.key] = None
                if repo_paths is None:
                    repo_paths = _repo_paths(repo_root) if repo_root else []
                all_findings = list(findings)
                if sample is not None:
                    all_findings.append(
                        claims.DocFinding(sample[0], "sample", sample[1], sample[2])
                    )
                proposal = _proposed_diff(
                    target, text, all_findings, repo_root, env_vocab, repo_paths
                )
                if target.skill_slug is not None:
                    skill_ref_id = store.ensure_skill_ref(target.skill_slug)
                    store.add_tag(
                        skill_ref_id,
                        STALE_TAG,
                        set_by="system",
                        replace_prefix=True,
                    )
                gripe_id = live_gripes.get(target.key) or (
                    _anchor_doc_gripe(store, skill_ref_id)
                    if skill_ref_id is not None
                    else None
                )
                fingerprint = _evidence_fingerprint(text, all_findings)
                if gripe_id is not None:
                    _bump_gripe(
                        store,
                        gripe_id,
                        target,
                        findings,
                        sample,
                        now,
                        proposal,
                        fingerprint,
                    )
                    live_gripes.setdefault(target.key, gripe_id)
                    pending.pop(target.key, None)
                elif (target.key, fingerprint) in closed_evidence:
                    pending.pop(target.key, None)
                elif filed < max_new_gripes:
                    gripe_id = _file_gripe(
                        store,
                        target,
                        findings,
                        sample,
                        skill_ref_id,
                        now,
                        proposal,
                        fingerprint,
                    )
                    live_gripes[target.key] = gripe_id
                    filed += 1
                    pending.pop(target.key, None)
                else:
                    log.warning(
                        "skill_audit: %s queued for filing after per-run gripe cap %d",
                        target.key,
                        max_new_gripes,
                    )
            elif outcome.complete:
                if target.skill_slug is not None:
                    # Clean re-audit lifts the stale mark from a live anchor.
                    anchor = store.get_ref(kind="skill", id=target.skill_slug)
                    if anchor is not None:
                        store.remove_tag(int(anchor.id), STALE_TAG)
                pending.pop(target.key, None)

            state[target.key] = now.isoformat()
            outcomes.append(outcome)
        except Exception:
            log.exception("skill_audit: audit failed for %s", target.key)
            failed += 1

    # Advance the audit timestamps only after recording the filing queue.
    if _write_report(
        store, outcomes, now, targets, state, repo_root, previous, pending
    ):
        _write_audit_state(store, state)

    stale_n = sum(1 for o in outcomes if o.stale)
    log.info(
        "skill_audit: %d docs audited, %d stale, %d gripe(s) filed, %d failed",
        len(outcomes),
        stale_n,
        filed,
        failed,
    )
    return BatchResult(
        handler="skill_audit",
        claimed=claimed,
        ok=len(outcomes),
        failed=failed,
        extra={
            "docs_total": len(targets),
            "stale": stale_n,
            "gripes_filed": filed,
            "incomplete": sum(1 for o in outcomes if not o.complete),
        },
    )


__all__ = [
    "AUDIT_STATE_KEY",
    "FIX_TAG",
    "MAX_DOCS_PER_FIRE",
    "MAX_NEW_GRIPES",
    "META_AUDIT_DOC",
    "ORIGIN_TAG",
    "RECHECK_S",
    "REPORT_KEY",
    "SERVICE_NAME",
    "STALE_TAG",
    "DocTarget",
    "read_report",
    "run_skill_audit_pass",
    "skill_audit_enabled",
]
