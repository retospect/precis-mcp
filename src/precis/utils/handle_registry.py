"""Universal handle registry — the SSOT for universal handles.

A *handle* is the one address form for every persistent ref and every
addressable body chunk: a 2-char lowercase **type code** + the row's
**decimal primary key**, e.g. ``pa5`` (a paper, ``ref_id`` 5), ``pc10``
(a paper chunk, ``chunk_id`` 10), ``tg42`` (a tag, ``tag_id`` 42). Bare
ASCII, variable length, self-delimiting (letters = type, digits = id).

**Computed, not stored.** A handle is a pure function of ``(kind, id)`` —
no handle column, no minting, no backfill, no migration.
:func:`format_handle` formats; ``Store.resolve_handle`` decodes the
prefix to a table + kind and does a primary-key lookup, validating the
prefix against the row's kind (typo guard).

Two kinds are *file-backed* (``python`` → ``py``, ``md`` → ``mi``) and
one lives in its own table (``tag`` → ``tg``); they keep their existing
``kind`` + slug/id addressing rather than decimal-handle resolution.
Skill anchors are refs rows, so ``sk<ref_id>`` resolves like every other
record handle. :func:`parse` / :func:`is_well_formed` accept only the
refs-backed (record + chunk) decimal codes. Codeless kinds include stateless
tools and private non-ref data: learning's ``leN`` addresses are local to its
owner-scoped store and never resolve through this shared registry.

Why code-as-SSOT (not a hand-maintained ADR table): kinds slip through
manual diligence (``news``/``message``/``cron`` all did). The totality
test in ``tests/test_handle_registry.py`` asserts every persistent ref
kind has a code, so adding a kind without a code fails CI, not review.
"""

from __future__ import annotations

import logging
import re
from importlib.metadata import entry_points
from typing import Final

from precis.utils.static_plugins import DIRECT

log = logging.getLogger(__name__)

CODE_LEN = 2

#: Entry-point group a plugin advertises its handle codes under.
#: Mirrors ``precis.handlers`` / ``precis.skills`` / ``precis.migrations`` so
#: a plugin's persistent-ref kinds get first-class universal handles without
#: precis-mcp knowing the kinds. Value points at a module exposing
#: ``RECORD_CODES`` / ``CHUNK_CODES`` dicts (``{kind: 2-char-code}``)::
#:
#:     [project.entry-points."precis.handle_codes"]
#:     precis_chain = "precis_chain.handles"
PLUGIN_GROUP = "precis.handle_codes"

# --- record codes (the addressable persistent-ref kinds) ------------------
# Authoritative kind list: dispatch.boot() composition root. Stateless
# tools (math/provenance/random) are addressed by
# query/compute. Private non-ref kinds retain their own store-local
# addresses.

KIND_CODES: dict[str, str] = {
    # corpus / documents
    "paper": "pa",
    "patent": "pt",
    "edgar": "eg",
    "cfp": "cf",
    "news": "nw",
    "draft": "dr",
    "conv": "co",
    "pres": "pr",
    "markdown": "md",
    "plaintext": "pl",
    "tex": "tx",
    "python": "py",
    "md": "mi",  # in-memory md index ("md" itself is markdown's code)
    # identities (resolved external records, refs-backed + embedded)
    "orcid": "oi",
    # thoughts / generated
    "memory": "me",
    "oracle": "or",
    "finding": "fi",
    "citation": "ci",
    "anki": "ak",
    "concept": "cn",
    # term-taxonomy node (migration 0173) — concept-pattern card kind. ``tx``
    # is tex's, so ``tn``.
    "taxon": "tn",
    # the striving above the work (quest layer, migration 0065) — perpetual,
    # never exported. Record ``qu`` / logbook chunk ``ql`` below.
    "quest": "qu",
    # model catalog (llm-catalog, migration 0071) — one card per model, never
    # exported. Record ``lm`` / review-log chunk ``lr`` below.
    "llm": "lm",
    # operational
    "todo": "td",
    "job": "jo",
    "alert": "al",
    "agentlog": "ag",
    # agent-fleet coordination rows (fleet-coordination-via-precis, step 2)
    "fleet": "fl",
    "message": "ms",
    "gripe": "gr",
    # system / meta
    "skill": "sk",
    "tag": "tg",
    # CAD designs
    "cad": "cd",
    # Atomistic structures
    "structure": "st",
    # electronics / PCB
    "pcb": "pb",
    "part": "pn",
    "datasheet": "da",
    # CRC-handbook-style material properties store (materials-handbook-kind
    # proposal) — a slug entity; per-value sourced facts live in
    # material_values, not a chunk table, so no CHUNK_CODES entry.
    "material": "ma",
    # One ref per fleet host (gr549585, migration 0273) — a slug entity
    # addressed ``ma_<host>``; ``ma`` is material's, so ``mh``.
    "machine": "mh",
    # Sourced reaction-fact store (me694355)
    # — a slug entity; per-value sourced facts live in measures, not a chunk
    # table, so no CHUNK_CODES entry, same as material/component. The kind is
    # `rxn`, not `reaction`: "reaction" is already an edge-kind value in the
    # pathway graph, so the longer name would collide semantically.
    "rxn": "rx",
    "make": "mt",  # make-tree ref (assembly/synthesis order)
    # One sourced number per row of ``measures`` (migration 0187) — the id is
    # ``measures.id``, not a ref_id: addressed by ``get(kind='measure', id=)``
    # (the handler accepts ``mx12`` too), never by resolve_handle.
    "measure": "mx",
    # General procurable-part store (``component-kind`` (git-only)) — a
    # slug entity; per-value sourced facts live in component_spec_values,
    # not a chunk table, so no CHUNK_CODES entry, same as material.
    "component": "cp",
    # Organizational containers
    "folder": "fo",
    # reasoning artifacts — the plan is a chunk-tree sibling
    # of the draft, never exported. Record ``po`` (plan) / chunk ``pe`` below.
    "plan": "po",
    # interactive SVG canvas (the figure/sketch kind) — chunk-tree sibling of
    # the draft, never exported. Record ``fg`` / chunk ``fn`` below.
    "figure": "fg",
    # mermaid diagram — second instance of the diagram
    # core, chunk-tree sibling of the figure, never exported. Record ``mm`` /
    # chunk ``mn`` below.
    "mermaid": "mm",
    # owner-scoped branding profile (draft-poster-genre-and-themes slice 6)
    # — a plain numeric ref, payload in meta.profile. Record ``pf``.
    "profile": "pf",
    # named, versioned check ledger (checklist-kind slice 1) — an
    # artifact-placement slug entity, never exported.
    "checklist": "ck",
    # bidirectional string map (a ⇄ b, payload in meta.alias) — a plain
    # numeric ref like profile. ``al`` is alert's, so ``as``.
    "alias": "as",
    # fetch-cache kinds whose reads persist a refs row + chunks
    # (gr702974): coded so a note can cite them and their inbound links
    # show. The handle routes by ref id, never the slug — a wikipedia
    # slug is derived from the query text, not the article title.
    "wikipedia": "wp",
    "semanticscholar": "ss",
    "chem": "ch",
    # the remaining stored fetch caches (gr702962): same story — a memory
    # mention auto-links them, and the edge now shows under view='links'
    # and the fisheye. ``ws``/``px`` are deliberately avoided (ws2812 /
    # px4 prose would trip the _memory_shape handle lint); ``wx`` =
    # websearch, ``rr``/``rz`` = perplexity research / reasoning.
    "youtube": "yt",
    "web": "wb",
    "websearch": "wx",
    "perplexity-research": "rr",
    "perplexity-reasoning": "rz",
}

# --- chunk codes (kinds that expose addressable body chunks) --------------
# A chunk gets its own flat handle (``<chunk-code><chunk_id>``); the doc
# relationship lives in a column. Convention: ``<initial>c`` where free,
# else a free mnemonic. Disjoint from KIND_CODES.

CHUNK_CODES: dict[str, str] = {
    "paper": "pc",
    "patent": "pk",
    "edgar": "ec",
    "cfp": "qc",
    "plaintext": "lc",
    "markdown": "mc",
    "tex": "xc",
    "news": "nc",
    "draft": "dc",
    "conv": "cc",
    "pres": "ps",
    "gripe": "gc",
    "message": "mb",
    "finding": "fb",
    "job": "jc",
    "cad": "ca",
    # datasheet body chunks (paper-family)
    "datasheet": "dk",
    # reasoning artifacts — plan body chunks (``pe<id>``),
    # the plan's addressable nodes; disjoint from draft's ``dc``.
    "plan": "pe",
    # figure source nodes (``fn<id>``) — a figure's addressable SVG
    # elements/groups; disjoint from draft's ``dc``.
    "figure": "fn",
    # mermaid source nodes (``mn<id>``) — a mermaid diagram's addressable
    # source chunk; disjoint from figure's ``fn``.
    "mermaid": "mn",
    "make": "mk",  # make-tree step node
    # quest logbook entries (``ql<id>``) — the append-only WORM ledger rows.
    "quest": "ql",
    # llm catalog review-log entries (``lr<id>``) — the append-only, typed,
    # dated ledger rows (published-benchmark / measured-eval / observed-telemetry
    # / agent-review); minted from slice 3 (llm-catalog, migration 0071).
    "llm": "lr",
}

# Reverse map (code -> (kind, is_chunk)).
_CODE_TO_KIND: dict[str, tuple[str, bool]] = {
    **{c: (k, False) for k, c in KIND_CODES.items()},
    **{c: (k, True) for k, c in CHUNK_CODES.items()},
}

# Codes that are NOT refs-backed: file-backed (slug/path body, no
# ``refs`` row) or other-table. They keep their existing ``kind`` + id
# addressing, so ``resolve_handle`` / :func:`parse` don't treat them as
# decimal handles (yet). The codes still exist for registry completeness
# + the totality test. ``skill`` left this set in gr530422: its
# file-backed body is irrelevant to resolution — every linked/read skill
# carries a real ``refs`` anchor row, so ``sk<N>`` decodes and resolves.
_FILE_BACKED_KINDS = frozenset({"python", "md"})
# ``part`` is NOT here: its catalog rows live in ``parts`` (addressed by
# C-number), but a linked part has a lazy ref, so ``pn<ref_id>`` is a live
# decimal handle (``precis.handlers.part`` docstring).
# Measures use measures.id, not refs.ref_id; mx is only a measure-kind address.
_OTHER_TABLE_KINDS = frozenset({"tag", "measure"})

# --- anchor codes (gr739606) --------------------------------------------
# One ``anchors`` table and one id sequence; the prefix is chosen by the
# row's ``target_type`` and never changes, so a reader knows what an anchor
# points at before looking it up. State (ok / moved / stale) is never in the
# handle. Not refs-backed (``anchors.anchor_id``, not a ref_id), so
# :func:`parse` ignores them — use :func:`parse_anchor`. ``an`` is NOT
# available: it is the code-observation alias ledger's namespace
# (``precis.handlers._python_anchors``), and ``co`` is conv's.

ANCHOR_CODES: Final[dict[str, str]] = {"text": "at", "code": "ac", "part": "ap"}

_ANCHOR_CODE_TO_TYPE: Final[dict[str, str]] = {c: t for t, c in ANCHOR_CODES.items()}


def format_anchor_handle(target_type: str, anchor_id: int) -> str:
    """Format a typed text, code, or structured anchor handle."""
    try:
        return ANCHOR_CODES[target_type] + str(anchor_id)
    except KeyError:
        raise KeyError(
            f"no anchor handle code for target type {target_type!r}"
        ) from None


def parse_anchor(handle: str) -> tuple[str, int] | None:
    """Decode a typed anchor handle to ``(target_type, anchor_id)``, else
    ``None``."""
    s = normalize(handle)
    code, body = s[:CODE_LEN], s[CODE_LEN:]
    if code not in _ANCHOR_CODE_TO_TYPE or not body.isdecimal():
        return None
    return _ANCHOR_CODE_TO_TYPE[code], int(body)


# --- codeless kinds (providers / stateless tools / private data) ----------
# Registered handler kinds (``dispatch.boot()``) that are never addressed by
# a shared ``<code><pk>`` handle — no public ref row to encode. Curated
# (not derived) because these kinds are a closed, deliberate set; totality
# in the OTHER direction — every *registered* kind is either handle-coded or
# listed here — is enforced by ``tests/test_handle_registry.py`` against the
# live hub, so this tuple can't silently rot as new codeless kinds land.
CODELESS_KINDS: Final[tuple[str, ...]] = (
    # stateless compute / lookups
    "math",
    "provenance",
    "random",
    "handle",
    # live adapter — IMAP is the source of truth, addressed by folder/uid
    "email",
    # live introspection — addressed by relation name, never a ref row
    "schema",
    # private non-ref records — leN/gtN are store-local, never shared ref codes
    "learning",
    "gtd",
)

# Whole precis-static packages have no handler or ref, but domains and skills
# still name them. The dispatch wrapper inventory uses the same names.
STATIC_SERVED: Final = frozenset(DIRECT)

#: Codes whose body is the row's decimal primary key and which
#: :func:`parse` can decode to a ``(kind, is_chunk, pk)`` triple —
#: every record code except the file-backed / other-table kinds, plus
#: every chunk code.
_DECIMAL_CODES: frozenset[str] = frozenset(
    {
        c
        for k, c in KIND_CODES.items()
        if k not in _FILE_BACKED_KINDS | _OTHER_TABLE_KINDS
    }
    | set(CHUNK_CODES.values())
)


# --- plugin-contributed codes (lazy) ----------------------------
# Built-in KIND_CODES / CHUNK_CODES above stay the totality-tested SSOT for
# precis-mcp's own kinds. Plugins (e.g. precis-chain's service/x402/payment)
# contribute their refs-backed codes via the entry-point group; we merge
# them into the lookup maps only, so the built-in totality test is unchanged.
# Plugin codes are assumed refs-backed decimal handles (no file/other-table
# plugin kinds), so they join _DECIMAL_CODES.

_plugins_loaded = False
_plugin_kind_codes: dict[str, str] = {}
_plugin_chunk_codes: dict[str, str] = {}


def _valid_code(code: object, taken: set[str]) -> bool:
    return (
        isinstance(code, str)
        and re.fullmatch(r"[a-z]{2}", code) is not None
        and code not in taken
    )


def _load_plugin_codes() -> None:
    """Discover plugin handle codes once (idempotent, failure-tolerant).

    A bad plugin must not brick handle resolution: every error is logged
    and skipped, and a code that collides with a built-in or an
    already-claimed plugin code is dropped (built-ins win, first plugin
    wins).
    """
    global _plugins_loaded
    if _plugins_loaded:
        return
    _plugins_loaded = True
    try:
        eps = entry_points(group=PLUGIN_GROUP)
    except Exception as exc:  # defensive — importlib surface is stable
        log.warning("handle-code plugin discovery failed: %s", exc)
        return
    taken = (
        set(KIND_CODES.values())
        | set(CHUNK_CODES.values())
        | set(ANCHOR_CODES.values())
    )
    for ep in eps:
        name = getattr(ep, "name", "<unknown>")
        try:
            mod = ep.load()
            records = dict(getattr(mod, "RECORD_CODES", {}) or {})
            chunks = dict(getattr(mod, "CHUNK_CODES", {}) or {})
        except Exception as exc:
            log.warning("handle-code plugin %r failed to load: %s", name, exc)
            continue
        for kind, code in records.items():
            if _valid_code(code, taken):
                _plugin_kind_codes[kind] = code
                taken.add(code)
            else:
                log.warning("handle-code plugin %r: bad/dup record %r", name, code)
        for kind, code in chunks.items():
            if _valid_code(code, taken):
                _plugin_chunk_codes[kind] = code
                taken.add(code)
            else:
                log.warning("handle-code plugin %r: bad/dup chunk %r", name, code)


def _kind_codes() -> dict[str, str]:
    _load_plugin_codes()
    return {**KIND_CODES, **_plugin_kind_codes}


def record_kinds() -> frozenset[str]:
    """Record-addressable kinds, including installed plugin contributions."""
    return frozenset(_kind_codes())


def is_known_kind(kind: str) -> bool:
    """True if ``kind`` is in the full registry — built-ins *plus*
    plugin-contributed kinds *plus* :data:`CODELESS_KINDS` (registered
    kinds with no shared handle code) and dispatch-only static packages. Validators must use
    this rather than the raw :data:`KIND_CODES` module dict, which is
    built-ins only and excludes codeless kinds entirely."""
    return kind in _kind_codes() or kind in CODELESS_KINDS or kind in STATIC_SERVED


def _chunk_codes() -> dict[str, str]:
    _load_plugin_codes()
    return {**CHUNK_CODES, **_plugin_chunk_codes}


def _code_to_kind() -> dict[str, tuple[str, bool]]:
    return {
        **{c: (k, False) for k, c in _kind_codes().items()},
        **{c: (k, True) for k, c in _chunk_codes().items()},
    }


def _decimal_codes() -> frozenset[str]:
    _load_plugin_codes()
    # Plugin kinds are refs-backed (no file/other-table plugin kinds), so
    # all of them are decimal-pk handles parse() can resolve.
    return (
        _DECIMAL_CODES
        | set(_plugin_kind_codes.values())
        | set(_plugin_chunk_codes.values())
    )


# --- lookups --------------------------------------------------------------


def code_for_kind(kind: str, *, chunk: bool = False) -> str:
    """Return the 2-char code for ``kind`` (its chunk code if ``chunk``)."""
    table = _chunk_codes() if chunk else _kind_codes()
    try:
        return table[kind]
    except KeyError:
        which = "chunk" if chunk else "record"
        raise KeyError(f"no {which} handle code for kind {kind!r}") from None


def kind_for_code(code: str) -> tuple[str, bool]:
    """Resolve a 2-char code to ``(kind, is_chunk)``."""
    try:
        return _code_to_kind()[code.lower()]
    except KeyError:
        raise KeyError(f"unknown handle type code {code!r}") from None


# --- format & parse -------------------------------------------------------


def format_handle(kind: str, id_: int, *, chunk: bool = False) -> str:
    """Format the computed handle for ``(kind, id_)``.

    ``id_`` is the row's decimal primary key (``ref_id`` for a record,
    ``chunk_id`` for a chunk). Raises ``KeyError`` for a kind with no
    code — use :func:`try_format` on a hot path that may see one.
    """
    return code_for_kind(kind, chunk=chunk) + str(id_)


def try_format(kind: str, id_: int | None, *, chunk: bool = False) -> str | None:
    """Like :func:`format_handle`, but ``None`` instead of raising when
    ``kind`` has no code (or ``id_`` is ``None``). Used by the search
    emitters, which see every kind including the code-less providers."""
    if id_ is None:
        return None
    try:
        return format_handle(kind, id_, chunk=chunk)
    except KeyError:
        return None


def chunk_head_label(
    kind: str, chunk_id: int | None, sel: int | str, slug: str | None
) -> str:
    """The ``#`` header a chunk get prints: ``<handle> ~<sel>``.

    The decimal chunk handle hides the block's ``~<ord>``/``~<slug>``
    selector, so a ``~N..M`` range read can't be written without a TOC
    round-trip (gr520328); the header prints both. A kind with no chunk
    code keeps the legacy ``<slug>~<sel>`` form — no separating space,
    it *is* the legacy id.
    """
    h = try_format(kind, chunk_id, chunk=True)
    return f"{h} ~{sel}" if h is not None else f"{slug or '?'}~{sel}"


def normalize(handle: str) -> str:
    """Canonicalise a handle: strip + lowercase the 2-char prefix.

    The decimal body has no case to fold; the prefix is lowercased so a
    shouted ``ME5`` still resolves. Does not validate.
    """
    s = handle.strip()
    if len(s) <= CODE_LEN:
        return s.lower()
    return s[:CODE_LEN].lower() + s[CODE_LEN:]


def parse(handle: str) -> tuple[str, bool, int] | None:
    """Decode a handle to ``(kind, is_chunk, pk)``, or ``None``.

    ``None`` for anything that is not a well-formed refs-backed decimal
    handle (unknown / file-backed / other-table code, non-digit body,
    legacy slug, …) — so a caller falls through to legacy id resolution
    untouched.

    A chunk handle may carry a trailing ``~<sel>`` table selector
    (``<id>`` / ``<rowid>.<colid>`` / ``<id>..<id>`` — the stable row and
    column ids minted on ``chunk_kind='table'`` chunks); the selector is
    validated here and resolved by the consumer — this function still
    returns the addressed chunk. Record handles take no selector, and the
    numeric ``~N``/``~pN`` selectors belong to the ``kind:id`` grammar,
    not the bare handle.
    """
    base, sel = split_selector(handle)
    if len(base) <= CODE_LEN:
        return None
    code, body = base[:CODE_LEN], base[CODE_LEN:]
    if code not in _decimal_codes() or not body.isdecimal():
        return None
    kind, is_chunk = _code_to_kind()[code]
    if sel is not None and not (is_chunk and _TABLE_SEL_RE.match(sel)):
        return None
    return kind, is_chunk, int(body)


def is_well_formed(handle: str) -> bool:
    """True iff ``handle`` is a resolvable refs-backed decimal handle."""
    return parse(handle) is not None


# --- table row/column selectors (spreadsheet-tables slice 1a) -----------
# A chunk handle may carry a trailing ``~<sel>`` addressing inside a
# ``chunk_kind='table'`` chunk. ``sel`` is built from stable row/column ids:
# random 4-char lowercase Crockford base-32 (``0-9a-z`` minus ``i l o u``),
# first char a letter other than ``p`` — the existing selector grammar
# already owns ``~N``, ``~N..M`` and ``~pN``, so ``4821``/``p123`` shaped
# ids would be ambiguous. 6–8-char ids are the deterministic-derivation
# forms (BOM rows, paper tables — later slices).

#: One row/column id.
TABLE_ID_PATTERN = r"[a-hjkmnq-tv-z][0-9a-hjkmnp-tv-z]{3,7}"
#: A ``~<sel>`` body: ``<id>`` (row or column — they share the pool),
#: ``<rowid>.<colid>`` (one cell) or ``<id>..<id>`` (a read-time range;
#: refused in stored references).
TABLE_SEL_PATTERN = (
    rf"{TABLE_ID_PATTERN}(?:\.{TABLE_ID_PATTERN}|\.\.{TABLE_ID_PATTERN})?"
)
_TABLE_SEL_RE = re.compile(rf"^(?:{TABLE_SEL_PATTERN})$")

#: The ``kind:id`` chunk-selector grammar a ``~`` may carry on a record
#: handle (``pr592588~124``, ``pa5~p12``, ``pa5~1..3``): an ord, an
#: inclusive ord range, or a PDF page — the same selectors
#: ``paper:slug~n`` cites use. Distinct from :data:`TABLE_SEL_PATTERN`,
#: which addresses rows/cells inside one table chunk by stable id.
NAV_SEL_PATTERN = r"(?:p\d+|\d+(?:\.\.\d+)?)"


def split_selector(handle: str) -> tuple[str, str | None]:
    """``dc<N>~<sel>`` → ``('dc<N>', '<sel>')``; no ``~`` → ``(s, None)``.
    Syntactic split only — no validation."""
    base, tilde, sel = normalize(handle).partition("~")
    return base, sel if tilde else None


# --- relative navigation grammar -------------------------------
# A *relative* handle is a chunk handle plus ONE trailing operator, resolved
# against current structure (never stored). The store walks it to a target
# chunk; see ``Store.resolve_relative``.

#: ``<chunk-handle><operator>`` — base is ``<2-char code><digits>``; the
#: operator is everything after the leading digit run.
_REL_RE = re.compile(r"^([a-z]{2})(\d+)(.+)$")

#: A parsed relative operator. One of:
#:   ("step", n)         sibling step (signed n, e.g. +1 / -3)
#:   ("ancestor", n)     n levels up (n >= 1)
#:   ("span", lo, hi)    signed span, anchor at 0 (e.g. -2..3)
RelOp = tuple


def _parse_op(op: str) -> RelOp | None:
    """Parse one trailing operator (``+1`` / ``-3`` / ``^`` / ``^2`` / ``++`` /
    ``--`` / ``^^`` / ``-2..3``) into a typed tuple, or ``None`` if malformed."""
    if op in ("++", "--"):
        return ("step", 1 if op == "++" else -1)
    if op == "^^":
        return ("ancestor", 2)
    if op == "^":
        return ("ancestor", 1)
    if ".." in op:  # signed span: lo..hi
        lo_s, _, hi_s = op.partition("..")
        try:
            return ("span", int(lo_s), int(hi_s))
        except ValueError:
            return None
    m = re.fullmatch(r"\^(\d+)", op)
    if m:
        n = int(m.group(1))
        return ("ancestor", n) if n >= 1 else None
    m = re.fullmatch(r"([+-]\d+)", op)
    if m:
        # A ``±0`` step is a redundant no-op (``pc10-0`` == ``pc10``), but we
        # accept it as identity rather than rejecting: it is unambiguous, it
        # resolves (``ord + 0`` exists), and the span form ``pc10-0..0``
        # already works — rejecting only the bare ``±0`` step was an
        # inconsistency. Liberal in what we accept.
        return ("step", int(m.group(1)))
    return None


def parse_relative(handle: str) -> tuple[str, bool, int, RelOp] | None:
    """Decode a relative chunk handle to ``(kind, is_chunk, pk, op)``.

    ``None`` when ``handle`` carries no (valid) trailing operator — i.e. it
    is an absolute handle (use :func:`parse`) or junk. Only refs-backed
    chunk codes are eligible (relative nav walks chunk structure).
    """
    m = _REL_RE.match(normalize(handle))
    if m is None:
        return None
    code, digits, op_str = m.group(1), m.group(2), m.group(3)
    if code not in _decimal_codes():
        return None
    kind, is_chunk = _code_to_kind()[code]
    if not is_chunk:  # relative grammar is chunk-level only
        return None
    op = _parse_op(op_str)
    if op is None:
        return None
    return kind, is_chunk, int(digits), op
