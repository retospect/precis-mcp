"""Target parser for the agent-facing ``link=`` / ``unlink=`` kwargs.

Canonical syntax (one form, no aliases):

    kind:identifier[~selector]

Examples:

    paper:wang2020state              # paper, ref-level
    paper:wang2020state~38           # paper, block at numeric pos 38
    paper:wang2020state~agenda       # paper, block whose slug is 'agenda'
    todo:158                         # todo (numeric kind), id=158
    memory:42                        # memory, id=42
    markdown:notes/meeting.md        # markdown, ref-level
    markdown:notes/meeting.md~intro  # markdown, block by slug

The previous (deferred) docs allowed bare slugs and the
``target:relation`` colon-suffix. We rejected both: bare slugs
required guesswork (which kind?), and overloading ``:`` between the
kind separator and the relation suffix made the grammar fragile
(any future relation slug containing ``:`` would silently change
parsing). The runtime now requires the prefix and takes the
relation as an explicit ``rel=`` kwarg.

The parser resolves the target by hitting the store. We do this
at parse time (not at INSERT time) so the agent gets a clear
"target not found" error rather than a foreign-key violation
buried in a stack trace.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.content import core_kind_for
from precis.errors import BadInput, NotFound, Unsupported
from precis.hints import merged_redirect_hint
from precis.mcpd.verbcall import render_verb
from precis.utils import handle_registry
from precis.utils.relations import _VALID_RELATIONS

if TYPE_CHECKING:
    from collections.abc import Collection

    from precis.store import Store


@dataclass(frozen=True, slots=True)
class LinkTarget:
    """Resolved target for a link= / unlink= kwarg.

    ``ref_id`` is the row id in ``refs``. ``pos`` is None for
    ref-level links (the common case) or an int for block-level
    links. Callers pass ``pos`` straight to
    :meth:`precis.store.Store.add_link` / ``remove_link``, which
    apply the -1 sentinel internally.
    """

    ref_id: int
    pos: int | None
    kind: str  # echoed back for hint construction in error paths
    raw: str  # original input string, for diagnostics
    #: Original handle/target when the requested ref was merged/superseded
    #: and we transparently redirected to the live survivor (see B redirect).
    redirected_from: str | None = None
    #: True for the anchor a real add would mint on first link
    #: (:func:`pending_lazy_link_target`, a dry run's stand-in): no row
    #: exists yet, so ``ref_id`` is 0 and only ``kind`` can be checked.
    pending: bool = False


def parse_link_target(
    target: str,
    *,
    store: Store,
    include_retired: bool = False,
    source_kind: str | None = None,
) -> LinkTarget:
    """:func:`_parse_link_target` plus two visibility gates:
    the profile owner check (gr490266 — a target naming another owner's
    ``kind='profile'`` row is ``NotFound`` for an identified caller, so
    no link can point a user's ref at someone else's private profile),
    and the conv read scope (gr555998 follow-up — a scoped surface
    refuses any conv target but its bound one, so no edge it creates
    can surface another conversation in this surface's rings)."""
    from precis import profiles

    # This resolver belongs to the legacy layout. Refuse before lazy target
    # resolution or an edge write can mistake a core handle for an old ref.
    prefix, sep, rest = (
        target.partition(":") if isinstance(target, str) else ("", "", "")
    )
    core_kind = core_kind_for(prefix if sep else None, rest if sep else target)
    if core_kind is not None:
        raise BadInput(
            f"target kind {core_kind!r} is on core; {source_kind or 'the source kind'} "
            "has not moved yet; no link written",
            next=f'get {{"kind": "{core_kind}", "id": "{rest if sep else target}"}}',
        )
    resolved = _parse_link_target(target, store=store, include_retired=include_retired)
    ref = store.get_ref(kind=profiles.KIND, id=resolved.ref_id, include_deleted=True)
    if ref is not None and not profiles.visible_to(ref, profiles.acting_login(store)):
        raise NotFound(f"link target {target!r} not found")
    if resolved.kind == "conv":
        from precis.handlers.conversation import deny_out_of_scope_conv_target

        deny_out_of_scope_conv_target(store, resolved.ref_id)
    return resolved


def _parse_link_target(
    target: str, *, store: Store, include_retired: bool = False
) -> LinkTarget:
    """Resolve ``'kind:identifier[~selector]'`` to a :class:`LinkTarget`.

    A handle/slug that points at a merged/superseded ref transparently
    redirects to the live survivor (``meta.superseded_by``), emitting a
    "please use the new handle" hint via the store's wired hint bus.

    ``include_retired=True`` (used by unlink) also resolves a retired target
    to its own row, so a dead edge can be removed; add paths keep the live-only
    default.

    Raises:
        BadInput: malformed string (no colon, empty kind/identifier,
                  unknown kind, non-numeric id for a numeric kind).
        NotFound: the kind/identifier resolves to no live ref (and no
                  superseded survivor), or the block selector resolves to
                  no block.
    """
    if not isinstance(target, str) or not target.strip():
        raise BadInput(
            "link target must be a non-empty string",
            next="link='pa5' (a handle) or 'kind:identifier'",
        )

    # accept a bare universal handle (``pc40``, ``me73``, …) —
    # the form search/list output now emits — and resolve it straight to a
    # LinkTarget so a handle copied out of a result round-trips into
    # link= / unlink= / like= without the agent re-deriving ``kind:slug~pos``.
    # Only fires for a well-formed refs-backed handle; everything else (incl.
    # the canonical ``kind:slug`` form, whose ``:`` defeats the handle parse)
    # falls through to the legacy grammar below untouched.
    handle = target.strip()
    parsed = handle_registry.parse(handle)
    if parsed is not None:
        resolved = store.resolve_handle(handle)
        if resolved is None and include_retired:
            resolved = store.resolve_handle(handle, include_retired=True)
        if resolved is None:
            raise NotFound(
                f"link target {handle!r} resolves to no live ref",
                next=f"check it exists: {render_verb('get', None, id=handle)}",
            )
        # resolve_handle already emitted the redirect hint if it followed a
        # merge; just carry the marker through.
        return LinkTarget(
            ref_id=resolved.ref_id,
            pos=resolved.chunk_ord,
            kind=resolved.kind,
            raw=target,
            redirected_from=resolved.redirected_from,
        )

    if ":" not in target:
        raise BadInput(
            f"link target {target!r} missing required 'kind:' prefix",
            next=(
                "use a bare handle like 'pa5', or the canonical "
                "'kind:identifier' form (e.g. 'todo:158')"
            ),
        )

    kind, _, rest = target.partition(":")
    kind = kind.strip()
    if not kind:
        raise BadInput(
            f"link target {target!r} has empty kind",
            next="link='kind:identifier'",
        )
    if not rest:
        raise BadInput(
            f"link target {target!r} has empty identifier after ':'",
            next="link='kind:identifier'",
        )

    # A relation slug in the kind slot (``link='part-of:me538195'``,
    # gr540979): the caller conflated this arg's ``kind:identifier``
    # grammar with the link tool's ``rel=``. Name the conflation and
    # hand back the corrected call — the kinds list the unknown-kind
    # error dumps cannot help, because the prefix was never a kind.
    if kind in _VALID_RELATIONS or kind in store.valid_relations():
        raise BadInput(
            f"link target {target!r}: {kind!r} is a relation, not a kind — "
            "relations go in rel= of the link call; link= takes "
            "'kind:identifier' and applies the default rel 'related-to'",
            next=[
                render_verb("link", "<kind>", id="<id>", target=rest, rel=kind),
                "a create-time put takes the same pair: "
                f"{render_verb('put', '<kind>', link=rest, rel=kind)}",
            ],
        )

    # Validate kind against the live kinds table. We intentionally
    # do *not* gate on the registry (which only contains *active*
    # kinds in this build) — the schema may have a kind row that
    # has no handler yet (file kinds in 0004). Linking to such a
    # ref is fine; only handler-driven verbs care about the
    # registry.
    is_numeric = _kind_is_numeric(kind, store=store)

    # Split off the optional block selector.  The selector may
    # itself contain '~' (unlikely but legal in slugs), but the
    # store never produces such block slugs, and we'd rather
    # reject ambiguity than guess.
    if "~" in rest:
        identifier, _, selector = rest.partition("~")
        if not selector:
            raise BadInput(
                f"link target {target!r} has empty block selector after '~'",
                next="drop the trailing '~' for ref-level, or add a pos/slug",
            )
    else:
        identifier = rest
        selector = ""

    if not identifier:
        raise BadInput(
            f"link target {target!r} has empty identifier",
            next="link='kind:identifier'",
        )

    if kind == "part":
        # A part identifier is the C-number — accept it lowercase or as a
        # pasted lcsc.com/jlcpcb.com product URL (extracted, never fetched),
        # so every link door resolves the same ref the mint path made.
        from precis.vendor.catalog import lcsc_id

        identifier = lcsc_id(identifier) or identifier

    if kind == "orcid":
        # An orcid ref's slug IS 'orcid:<iD>' — so the usual
        # 'orcid:0000-…' link spelling, split on its first colon, leaves a
        # bare iD that no slug matches. Normalise the iD back to the slug
        # form the get door uses (gr519852); a non-iD identifier (an
        # 'oi<N>' handle or a numeric ref id) passes through to the
        # handle/numeric fallbacks below.
        from precis.ingest.orcid import normalize_orcid_id, slug_for

        try:
            identifier = slug_for(normalize_orcid_id(identifier))
        except BadInput:
            pass

    if kind == "python":
        # Search rows print symbol handles as '<alias>::<qualname>'
        # (gr743222); the anchor ref's slug is the bare qualname, so an
        # alias-prefixed target resolves by the qualname alone. The
        # 'python:<module>::<member>' spelling (gr743290) is a
        # :func:`canonical_python_target` concern — doors run it before
        # this parser, so a ``::`` reaching here is the alias form.
        _, identifier = _split_python_identifier(identifier)

    # Resolve the ref. Numeric kinds take int(refs.id); slug kinds
    # take refs.slug. ``store.get_ref`` returns None on miss; we
    # convert that to NotFound with the original input echoed back.
    ref_id_or_slug: int | str
    if is_numeric:
        try:
            ref_id_or_slug = int(identifier)
        except ValueError as exc:
            # The surface mints kind-prefixed handles everywhere (``me73``
            # for a memory) and the skills teach them as targets, so
            # ``memory:me73`` is what agents produce. Accept the handle
            # when it decodes to the same kind — it names the same ref.
            parsed = handle_registry.parse(identifier)
            if parsed is not None and parsed[0] == kind and not parsed[1]:
                ref_id_or_slug = parsed[2]
            else:
                raise BadInput(
                    f"kind {kind!r} is numeric - identifier must be an integer, "
                    f"got {identifier!r}",
                    next=(
                        f"link='{kind}:42' (numeric id) or a bare handle like 'me42'"
                    ),
                ) from exc
    else:
        ref_id_or_slug = identifier

    ref = store.get_ref(kind=kind, id=ref_id_or_slug)
    if ref is None and not is_numeric and identifier.isdigit():
        # ``get`` footers advertise "cite as `web:462078`" (the numeric ref
        # id) for slug kinds too; accept it when no slug matched. The kind
        # check is the SQL ``kind = %s`` — a numeric id of another kind
        # still misses and falls to the NotFound below.
        ref = store.get_ref(kind=kind, id=int(identifier))
    redirected_from: str | None = None
    if ref is None:
        # The live lookup missed. Two recoverable cases before we give up:
        # (1) the identifier is itself a universal handle (e.g. ``paper:pa5``),
        #     which resolve_handle understands (and redirects if merged);
        # (2) the identifier names a ref that was merged/superseded — follow
        #     ``meta.superseded_by`` to the live survivor. Either way we
        #     redirect transparently and nudge the agent to adopt the survivor.
        survivor_id: int | None = None
        if isinstance(ref_id_or_slug, str) and handle_registry.parse(ref_id_or_slug):
            # A universal handle identifier (``paper:pa5``): resolve_handle
            # resolves it and — if merged — redirects + emits the hint itself.
            resolved = store.resolve_handle(ref_id_or_slug)
            if resolved is not None and resolved.kind == kind:
                survivor_id = resolved.ref_id
                redirected_from = resolved.redirected_from
        if survivor_id is None:
            dead = store.get_ref(kind=kind, id=ref_id_or_slug, include_deleted=True)
            if dead is not None:
                survivor_id = store.follow_supersede(dead.id)
                if survivor_id is not None:
                    redirected_from = target
                    # Slug identifier (no handle) — resolve_handle wasn't the
                    # follow path, so emit the redirect hint here.
                    store.emit_hint(
                        merged_redirect_hint(
                            target,
                            handle_registry.try_format(kind, survivor_id)
                            or f"{kind}:{survivor_id}",
                        )
                    )
        ref = (
            store.get_ref(kind=kind, id=survivor_id)
            if survivor_id is not None
            else None
        )
        if ref is None and include_retired:
            # no live ref and no superseded survivor: a retired row is still a
            # valid target to *remove* an edge to
            ref = store.get_ref(kind=kind, id=ref_id_or_slug, include_deleted=True)
        if ref is None:
            if kind in ("part", "skill", "python"):
                next_hint = (
                    f"{render_verb('link', '<kind>', id='<id>', target=target)} "
                    f"mints the {kind} ref on its first link; then this target resolves"
                )
            elif is_numeric:
                next_hint = (
                    f"check it exists: {render_verb('get', kind, id=identifier)}"
                )
            else:
                next_hint = (
                    f"check it exists: {render_verb('get', kind, id=identifier)}"
                )
            forms = (
                ""
                if is_numeric or kind in ("part", "skill", "python")
                else f" (a {kind} is '{kind}:<slug>' or '{kind}:<numeric ref id>')"
            )
            raise NotFound(
                f"link target {target!r} resolves to no live {kind} ref{forms}",
                next=next_hint,
            )

    # Resolve the block selector, if any. Two forms: numeric pos
    # ('38') or block slug ('agenda'). We try numeric first since
    # slug kinds may have purely numeric block slugs in principle,
    # but in practice block slugs are content-derived hashes and
    # numeric pos is the dominant case.
    if not selector:
        return LinkTarget(
            ref_id=ref.id,
            pos=None,
            kind=kind,
            raw=target,
            redirected_from=redirected_from,
        )

    if kind == "part" and selector:
        # ``part:<C#>~<pin>`` (datasheet-facts-mesh): the selector is the
        # pin-table's pin number; it resolves through the part's extracted
        # pin table to the datasheet chunk that prints the row, so the cite
        # opens the page itself — design pad -> part pin -> datasheet page
        # is one walk.
        return _resolve_part_pin(store, ref, target, identifier, selector)

    pos: int | None = None
    if selector.isdigit() or (selector.startswith("-") and selector[1:].isdigit()):
        # Numeric pos. Negative pos has no meaning (the schema's
        # CHECK constraint enforces pos >= -1, and we never
        # accept -1 from the agent — that's our internal
        # ref-level sentinel). Reject anything < 0.
        candidate = int(selector)
        if candidate < 0:
            raise BadInput(
                f"link target {target!r} has negative block pos {candidate}",
                next="block positions are zero-indexed non-negative ints",
            )
        block = store.chunks.get_chunk(ref.id, pos=candidate)
        if block is None:
            raise NotFound(
                f"link target {target!r} - no block at pos={candidate} in {kind}:{identifier}",
                next=f"check available blocks: {render_verb('get', kind, id=identifier)}",
            )
        pos = candidate
    else:
        # Block slug. Block slugs are unique within a ref
        # (UNIQUE constraint on `(ref_id, slug)`).
        block = store.chunks.get_chunk(ref.id, slug=selector)
        if block is None:
            raise NotFound(
                f"link target {target!r} - no block with slug={selector!r} "
                f"in {kind}:{identifier}",
                next=f"check available blocks: {render_verb('get', kind, id=identifier)}",
            )
        pos = block.ord

    return LinkTarget(
        ref_id=ref.id, pos=pos, kind=kind, raw=target, redirected_from=redirected_from
    )


def _resolve_part_pin(
    store: Store, ref: Any, target: str, identifier: str, selector: str
) -> LinkTarget:
    """Resolve ``part:<C#>~<pin>`` to the datasheet chunk citing that pin's
    pin-table row. An unknown pin quotes the valid pins; a pin with no
    page-cited provenance can't be a selector target at all."""
    from precis.vendor import datasheet_facts as pf

    facts = pf.part_facts_for_ref(store, ref.id)
    if facts is None:
        raise BadInput(
            f"link target {target!r}: part {identifier} has no extracted "
            "datasheet facts yet",
            next="the datasheet_facts job runs after the pull; then this "
            "selector resolves to the pin's datasheet row",
        )
    try:
        pin = pf.pin_fact(facts, selector)
    except BadInput as exc:
        # Ambiguous across packages: an error, not a coin flip — the
        # single-package selector has no way to name the package.
        raise BadInput(
            f"link target {target!r}: {exc}",
            next=f"link the part itself: part:{identifier}",
        ) from exc
    if pin is None:
        valid = sorted(
            {p.pin for pkg in facts.packages.values() for p in pkg.pins},
            key=lambda s: (len(s), s),
        )
        raise BadInput(
            f"link target {target!r}: part {identifier} has no pin "
            f"{selector!r} in its pin table",
            options=valid or None,
            next="use one of the pin table's pin numbers, or "
            f"link the part itself: part:{identifier}",
        )
    if pin.source is None or pin.source.chunk_id is None:
        raise BadInput(
            f"link target {target!r}: pin {selector!r} of {identifier} has no "
            "page-cited provenance to resolve to",
            next=f"link the part itself: part:{identifier}",
        )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id, ord, page_first FROM chunks "
            "WHERE chunk_id = %s AND retired_at IS NULL",
            (pin.source.chunk_id,),
        ).fetchone()
    if row is None:
        raise BadInput(
            f"link target {target!r}: the cited chunk {pin.source.chunk_id} is gone",
            next=f"link the part itself: part:{identifier}",
        )
    ds_ref_id, ord_, page = int(row[0]), int(row[1]), row[2]
    from precis.hints import Hint

    desc = ", ".join(
        b
        for b in (
            pin.name,
            pin.function,
            f"p.{page or pin.source.page or '?'}",
        )
        if b
    )
    store.emit_hint(
        Hint(
            text=(
                f"{target}: pin {pin.pin} ({desc or 'unnamed'}) cites "
                f"datasheet chunk {pin.source.chunk_id} — the link lands on "
                "that page, not the part ref"
            ),
            topic=f"part.pin.{identifier}.{pin.pin}",
        )
    )
    return LinkTarget(
        ref_id=ds_ref_id,
        pos=ord_,
        kind="datasheet",
        raw=target,
        redirected_from=None,
    )


def mint_lazy_link_target(target: str, *, store: Store, hub: Any = None) -> None:
    """Mint the lazy ref a link target names, if none.

    Add-mode link doors only (``apply_link_ops``, ``NumericRefHandler.link``,
    and a create door's ``put(link=)`` — gr753894), called before
    :func:`parse_link_target`, which never mints: it also serves unlink and
    ``like=``. A C-number absent from the catalog raises
    ``NotFound`` and mints nothing (``precis.handlers.part`` docstring).

    ``hub=`` additionally lets the store-backed file kinds
    (``markdown`` / ``plaintext`` / ``tex``) lazy-mint the file's ref via
    the live handler's ``ensure_ingested`` — a ``markdown:<slug>`` or
    path-form target then resolves on first link, no get first
    (gr516697). A ``python:<qualname>`` target likewise mints its lazy
    anchor ref when the live python index resolves the qualname
    (gr702978); the explicit ``python:<alias>::<qualname>`` form a search
    row prints validates against that named root only, and a
    ``python:<module>::<member>`` target whose dotted left side is no
    registered root mints the joined ``module.member`` qualname instead
    (gr743290) — but only once the caller has rewritten the target with
    :func:`canonical_python_target`; this function does not. An
    ``email:<account>:<folder>/<uidvalidity>/<uid>`` target mints the
    owner-private anchor (gr702976) — only the account's owner, so the
    ``user_secret:``-tagged ref is invisible to every other reader. The
    DB-free index
    kinds carry no refs rows at all; an
    ``md:`` target can never resolve, so the door refuses early with the
    linkable sibling named — otherwise :func:`parse_link_target` reports
    a misleading "no live md ref".
    """
    _lazy_link_target(target, store=store, hub=hub, mint=True)


def pending_lazy_link_target(
    target: str, *, store: Store, hub: Any = None
) -> LinkTarget | None:
    """The dry-run twin of :func:`mint_lazy_link_target`: the anchor a real
    add would mint for ``target``, as a ``pending`` :class:`LinkTarget`, or
    ``None`` when nothing would be minted (the ref exists, or the kind is
    not lazy — :func:`parse_link_target` then decides).

    Never writes and makes no outward call. Same validation as the mint, so
    an unknown skill, symbol or root refuses here exactly as there. One
    difference: a C-number outside the local catalog is refused without the
    live listing lookup the real add makes; the refusal says so.
    """
    kind = _lazy_link_target(target, store=store, hub=hub, mint=False)
    if kind is None:
        return None
    return LinkTarget(ref_id=0, pos=None, kind=kind, raw=target, pending=True)


def _lazy_link_target(target: str, *, store: Store, hub: Any, mint: bool) -> str | None:
    """Body of :func:`mint_lazy_link_target` (``mint=True``, returns
    ``None``) and :func:`pending_lazy_link_target` (``mint=False``: writes
    nothing, returns the kind whose anchor a mint would create, else
    ``None``). One body, so the probe cannot drift from the mint."""
    if not isinstance(target, str):
        return None
    kind, sep, rest = target.strip().partition(":")
    kind = kind.strip()
    if not sep:
        return None
    if kind == "md":
        raise BadInput(
            f"link target {target!r}: 'md' is a read/search index "
            "kind — it has no corpus refs to link",
            next=(
                "link the file's store-backed ref instead: "
                'link=\'markdown:<file-slug>\' (get {"path": "markdown/get"} '
                "lists file slugs)"
            ),
        )
    if kind == "python":
        if getattr(hub, "copied_database", False):
            raise Unsupported(
                "note anchors: not on core yet; Python link targets cannot mint anchors on core",
                next="keep the repo/file.py/symbol@hash reference and its snippet in the note text",
            )
        # Python symbols are file-backed; the anchor row is minted on
        # first link, validated against the live code index — an unknown
        # qualname mints nothing and refuses (gr702978). Search rows
        # print handles as '<alias>::<qualname>' (gr743222), so an
        # alias-prefixed target mints by its bare qualname — the anchor
        # slug carries no alias — and a wrong alias refuses rather than
        # silently anchoring the symbol under another root.
        handler = hub.handler_for(kind) if hub is not None else None
        if handler is None:
            raise NotFound(
                f"link target {target!r}: the python kind is not live on "
                "this hub, so the symbol cannot be validated",
                next="check PRECIS_PYTHON_ROOTS, or link a store-backed kind",
            )
        if "/" in rest:
            alias, identifier = handler.anchor_identifier(rest)
        else:
            alias, identifier = _split_python_identifier(rest.partition("~")[0])
        if not identifier:
            return None
        if alias is not None:
            _require_python_root(target, alias, handler.roots)
        anchor = handler.symbol_anchor(identifier, alias=alias)
        if anchor is None:
            where = f"root {alias!r}" if alias else "any registered python root"
            raise NotFound(
                f"link target {target!r}: no symbol {identifier!r} in {where}",
                next=(
                    'check the qualname: get {"path": "python/get", "id": "<alias>", "view": "toc"}'
                    ', or search {"t": "python", "q": "<name>"}'
                ),
            )
        if not mint:
            return kind if store.python_symbol_ref_id(identifier) is None else None
        store.ensure_python_ref(identifier, alias=anchor[0], file=anchor[1])
        return None
    identifier = rest.partition("~")[0].strip()
    if kind == "email":
        return _email_lazy_link_target(target, identifier, store=store, mint=mint)
    if kind in ("markdown", "plaintext", "tex"):
        handler = hub.handler_for(kind) if hub is not None else None
        if handler is None:
            return None
        from precis.handlers.plaintext import _parse_file_id

        slug, _sel, _view = _parse_file_id(
            identifier,
            extensions=handler._EXTENSIONS,
            views=handler._SUPPORTED_VIEWS,
            aliases=handler._aliases,
        )
        # ``missing_ok=True``: resolving a link target is a read —
        # a live ref whose file isn't under this root must not be
        # retired by the probe (gr659000).
        if not mint:
            unminted = (
                store.get_ref(kind=kind, id=slug) is None
                and handler._path_for_slug(slug).exists()
            )
            return kind if unminted else None
        handler.ensure_ingested(slug, missing_ok=True)
        return None
    if kind not in ("part", "skill"):
        return None
    if kind == "skill":
        # Skills are package-data files; the row is only an anchor, minted
        # on first link. An id absent from the skill index never mints.
        from precis.handlers.skill import skill_exists

        if not identifier:
            return None
        if not skill_exists(identifier):
            raise NotFound(
                f"link target {target!r}: no skill {identifier!r}",
                next='get {"path": "skill/get", "id": "toc"} lists the skill ids',
            )
        if not mint:
            return kind if store.get_ref(kind=kind, id=identifier) is None else None
        store.ensure_skill_ref(identifier)
        return None
    if identifier and handle_registry.parse(identifier) is None:
        # Accept the C-number however it arrives — lowercase, or a pasted
        # lcsc.com/jlcpcb.com product URL (the C-number is extracted, never
        # fetched). On a catalog miss ask the live listing endpoint once
        # (gr485250): the dump lacks the Extended range, so a catalog miss
        # is not proof the part does not exist.
        from precis.vendor import catalog, jlc_api

        key = catalog.lcsc_id(identifier) or identifier
        if not mint:
            if store.part_ref_id(key) is not None:
                return None
            if store.part_row(key.strip().upper()) is None:
                raise NotFound(
                    f"part {key} is not in the local catalog and has no ref",
                    next=(
                        "a dry run does not query the live jlcpcb.com listing; "
                        "the real put does, and mints the part if it is listed"
                    ),
                )
            return kind
        try:
            store.ensure_part_ref(key)
            return None
        except NotFound as exc:
            if catalog.lcsc_id(key) is None:
                raise
            try:
                found = jlc_api.live_lookup(store, key)
            except Exception as live_exc:
                exc.next = [
                    *([exc.next] if isinstance(exc.next, str) else []),
                    f"the live jlcpcb.com lookup failed ({live_exc})",
                ]
                raise exc from live_exc
            if found is None:
                exc.next = [
                    *([exc.next] if isinstance(exc.next, str) else []),
                    f"the live jlcpcb.com listing was checked too — no {key} "
                    "there either",
                ]
                raise
        store.ensure_part_ref(key)
    return None


def _email_target_slug(identifier: str) -> tuple[str, str, str, int, int]:
    """``<account>:<folder>/<uidvalidity>/<uid>`` -> parsed parts + slug.

    Raises BadInput on any malformed shape — the mint and its dry-run twin
    share this, so the probe refuses exactly what the mint refuses.
    """
    account, sep, rest = identifier.partition(":")
    folder, slash1, rest2 = rest.partition("/") if sep else ("", "", "")
    uidvalidity_s, slash2, uid_s = rest2.partition("/") if slash1 else ("", "", "")
    if not account or not folder or not slash2:
        raise BadInput(
            f"link target {identifier!r}: an email target is "
            "'email:<account>:<folder>/<uidvalidity>/<uid>'",
            next=(
                'get {"path": "email/get"} lists accounts; read a message with '
                "id='<folder>/<uid>', then link it as "
                "email:<account>:<folder>/<uidvalidity>/<uid>"
            ),
        )
    try:
        uidvalidity = int(uidvalidity_s)
        uid = int(uid_s)
    except ValueError:
        raise BadInput(
            f"link target {identifier!r}: uidvalidity and uid must be integers",
            next="link='email:<account>:<folder>/<uidvalidity>/<uid>'",
        ) from None
    from precis.store._email_ops import email_ref_slug

    return (
        account,
        folder,
        email_ref_slug(account, folder=folder, uidvalidity=uidvalidity, uid=uid),
        uidvalidity,
        uid,
    )


def _email_account_for_target(store: Store, account: str) -> Any:
    """The account row, or raise the same NotFound a missing ref gives.

    An account the caller does not own, an unowned legacy row, and a caller
    with no authenticated principal all read as ``not found`` — a wrong
    owner never learns the address is configured (gr702976: the anchor is
    private to the mailbox owner).
    """
    from precis.user_context import current_principal

    row = store.get_email_account(account)
    principal = current_principal()
    if (
        row is None
        or row.owner_id is None
        or principal is None
        or principal.user_id != row.owner_id
    ):
        raise NotFound(
            f"link target {account!r} not found",
            next='get {"path": "email/get"} lists the caller\'s own accounts',
        )
    return row


def _email_lazy_link_target(
    target: str, identifier: str, *, store: Store, mint: bool
) -> str | None:
    """Mint (``mint=True``) the owner-private ``kind='email'`` anchor.

    gr702976: the anchor is keyed on account + folder + uidvalidity + uid
    so a mailbox resync never re-keys it; ``ensure_email_ref`` tags it
    ``user_secret:<owner>`` in the same transaction, and ``parse_link_target``
    then resolves it only for that owner — other viewers get the same
    ``not found`` an unminted slug gives. ``mint=False`` is the dry-run
    probe: same validation, no write, returns ``"email"`` when a real add
    would mint and ``None`` when the anchor already exists.
    """
    account, folder, slug, uidvalidity, uid = _email_target_slug(identifier)
    row = _email_account_for_target(store, account)
    if not mint:
        return "email" if store.email_ref_id(slug) is None else None
    owner = store.get_web_user_by_id(int(row.owner_id or 0))
    if owner is None:
        raise NotFound(f"link target {target!r} not found")
    store.ensure_email_ref(
        account=account,
        folder=folder,
        uidvalidity=uidvalidity,
        uid=uid,
        owner_login=owner.login,
        owner_abbrev=owner.abbrev,
    )
    return None


def _split_python_identifier(identifier: str) -> tuple[str | None, str]:
    alias, delimiter, qualname = identifier.partition("::")
    if not delimiter:
        return None, identifier.strip()
    alias = alias.strip()
    qualname = qualname.strip()
    if not alias or not qualname:
        raise BadInput(
            "an explicit python target requires a root alias and a qualname",
            next="use 'python:<alias>::<qualname>' or 'python:<qualname>'",
        )
    return alias, qualname


def _require_python_root(target: str, alias: str, roots: Collection[str]) -> None:
    if alias not in roots:
        raise NotFound(
            f"link target {target!r}: no python root {alias!r}",
            next=f"registered roots: {', '.join(sorted(roots)) or '(none)'}",
        )


def _require_available_python_root(
    target: str, alias: str, raw_roots: str | None
) -> None:
    """Refuse an alias the roots setting configures whose checkout is gone.

    :func:`precis.handlers._roots.parse_alias_roots` drops a root whose
    directory is missing, so the live roots alone cannot tell a
    configured-but-unavailable alias from a module path — and reading it
    as a module path re-points the address at the joined anchor
    (gr743290). Runs after the live-root check: a registered alias wins,
    a configured but unavailable one refuses.
    """
    from precis.handlers._roots import configured_alias_names

    if alias in configured_alias_names(raw_roots):
        raise NotFound(
            f"link target {target!r}: python root {alias!r} is configured "
            "but its checkout is unavailable",
            next=(
                "the alias names a root whose directory is missing — restore "
                "the checkout, or fix PRECIS_PYTHON_ROOTS"
            ),
        )


def _configured_python_roots(hub: Any) -> str | None:
    """The roots setting the live hub was booted with, else the process config.

    ``boot(python_roots=...)`` may carry a setting the process config does
    not (an explicit argument rather than ``PRECIS_PYTHON_ROOTS``), and
    re-reading :func:`precis.config.load_config` there would miss a
    configured alias whose checkout is gone — the resolver would treat it
    as a module path and re-point the anchor at the join (gr743290).
    """
    if hub is not None:
        raw = getattr(hub, "python_roots", None)
        if raw is not None or getattr(hub, "python_roots_from_boot", False):
            return raw
    from precis.config import load_config

    return load_config().python_roots


def canonical_python_target(
    target: str,
    *,
    hub: Any = None,
    store: Any = None,
    remove: bool = False,
) -> str:
    """Rewrite a ``python:<module>::<member>`` target to ``python:<module>.<member>``.

    The pytest-style spelling (gr743290) joins a dotted module path to its
    member with ``::``. A dotted left side is read that way whenever it is
    no registered root alias: the joined qualname is returned when it is a
    live symbol in the index — or, with ``remove=True``, an already-stored
    anchor, so an edge whose symbol left the index can still be unlinked —
    and refused like any unregistered root when the join rescues nothing.
    Passing the original spelling to :func:`parse_link_target` would drop
    the left side and resolve the member alone — a different symbol,
    silently, and read doors (list/count ``link=`` filters) run no later
    root check to catch it. The rewritten bare target then flows through
    mint, alias check and lookup unchanged, so every door acts on the one
    symbol validated here. Anything else — registered roots, undotted
    aliases, no ``::`` — passes through for the root checks to accept or
    refuse.

    A registered alias always wins over the module-path read, including a
    dotted one (``python:root.a::pkg.mod.fn`` names ``pkg.mod.fn`` under
    root ``root.a``, never ``root.a.pkg.mod.fn``). An alias the roots
    setting configures whose checkout is missing refuses instead: the
    parser drops it from the live roots, and reading it as a module path
    would silently re-point the address at the joined anchor. Use the
    bound handler's roots when available and the configured roots for
    stored-anchor lookups without a handler; "configured" is the setting
    :func:`precis.dispatch.boot` was given (recorded on the hub), falling
    back to the process config for hand-built hubs. A booted hub whose
    boot registered no python handler is authoritative for that state: a
    configured dotted alias refuses even if its checkout appears on disk
    later — list/count reads must not resurrect a root the hub never had.
    Only a hand-built hub (no boot record) keeps the on-disk probe, it
    being the sole signal of what roots exist.
    """
    if not isinstance(target, str):
        return target
    kind, sep, rest = target.strip().partition(":")
    if not sep or kind.strip() != "python":
        return target
    handler = hub.handler_for("python") if hub is not None else None
    if "/" in rest and handler is not None:
        alias, identifier = handler.anchor_identifier(rest)
        return f"python:{alias}::{identifier}"
    body, tilde, suffix = rest.partition("~")
    alias, identifier = _split_python_identifier(body)
    if alias is None or "." not in alias or not identifier:
        return target
    handler = hub.handler_for("python") if hub is not None else None
    joined = f"{alias}.{identifier}"
    if handler is None:
        raw_roots = _configured_python_roots(hub)
        if hub is not None and getattr(hub, "python_roots_from_boot", False):
            # The booted hub is authoritative for its roots: one booted
            # without a python handler registered none, and a checkout that
            # appears on disk after boot does not change that. Never
            # re-probe the filesystem here — otherwise list/count link=
            # filters would accept the dotted alias and report the
            # right-hand symbol's edges under a root the hub never had
            # (td777008 review). A configured alias names a root the hub
            # never registered; anything else is a module path.
            from precis.handlers._roots import configured_alias_names

            if alias in configured_alias_names(raw_roots):
                raise NotFound(
                    f"link target {target!r}: python root {alias!r} is "
                    "configured but not live on this hub — the hub booted "
                    "without registering it",
                    next=(
                        "re-boot the hub with the checkout present to "
                        "register the root; until then this address refuses"
                    ),
                )
            return f"python:{joined}{tilde}{suffix}"
        from precis.handlers.python import parse_python_roots

        if alias in parse_python_roots(raw_roots):
            return target
        _require_available_python_root(target, alias, raw_roots)
        return f"python:{joined}{tilde}{suffix}"
    if alias in handler.roots:
        return target
    _require_available_python_root(target, alias, _configured_python_roots(hub))
    found = handler.symbol_anchor(joined) is not None
    if not found and remove:
        if store is None:
            store_probe = getattr(handler, "_store_or_none", None)
            store = store_probe() if store_probe is not None else None
        found = (
            store is not None
            and store.get_ref(kind="python", id=joined, include_deleted=True)
            is not None
        )
    if found:
        return f"python:{joined}{tilde}{suffix}"
    # Not a registered root and the join rescued nothing — refuse the way
    # the write doors' root check does (gr743290).
    _require_python_root(target, alias, handler.roots)
    return target


def check_python_alias(target: str, *, hub: Any = None) -> None:
    """Refuse ``python:<alias>::<qualname>`` naming an unregistered root.

    The remove-mode twin of the alias check in :func:`mint_lazy_link_target`:
    unlink skips the mint, so without this check a wrong alias would resolve
    by the bare qualname (:func:`parse_link_target`) where the same
    target is refused for on add. A symbol that left the index is still
    removable — only the root name is checked. Bare qualnames can remove
    stored edges even when the python kind is unavailable. Run
    :func:`canonical_python_target` first: it resolves the
    ``module::member`` form before this check sees it.
    """
    if not isinstance(target, str):
        return
    kind, sep, rest = target.strip().partition(":")
    if not sep or kind.strip() != "python":
        return
    alias, _ = _split_python_identifier(rest.partition("~")[0])
    if alias is None:
        return
    handler = hub.handler_for("python") if hub is not None else None
    _require_python_root(target, alias, handler.roots if handler is not None else ())


def _kind_is_numeric(kind: str, *, store: Store) -> bool:
    """Look up `kinds.is_numeric` for the given kind slug.

    Raises BadInput with the available options if the kind is not
    registered. Encapsulated here so the parser stays a single
    flat function from the caller's perspective.

    The "available options" list filters to kinds that actually
    have at least one live ref — the realistic link targets in
    this build. The ``kinds`` schema table also carries entries
    for handler-less kinds (file kinds whose dark-switch-gated handler
    isn't loaded), and surfacing them led an agent into a
    contradiction loop where the link error advertised
    ``markdown`` but ``get(kind='markdown', ...)`` then errored
    with ``unknown kind`` (MCP critic MAJOR-C 2026-05-02).
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT is_numeric FROM kinds WHERE slug = %s", (kind,)
        ).fetchone()
        if row is not None:
            return bool(row[0])
        # Bad kind — enumerate plausible link targets for the agent.
        # "Plausible" = kinds with at least one live ref. Empty corpora
        # fall back to the registered-kinds list so a fresh install
        # still gives the agent a non-empty hint.
        options = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT k.slug FROM kinds k "
                "JOIN refs r ON r.kind = k.slug "
                "WHERE r.retired_at IS NULL "
                "ORDER BY k.slug"
            ).fetchall()
        ]
        if not options:
            options = [
                r[0]
                for r in conn.execute("SELECT slug FROM kinds ORDER BY slug").fetchall()
            ]
    raise BadInput(
        f"unknown kind {kind!r} in link target",
        options=options,
        next="check the kind name; link='kind:identifier'",
    )


__all__ = [
    "LinkTarget",
    "canonical_python_target",
    "check_python_alias",
    "mint_lazy_link_target",
    "parse_link_target",
    "pending_lazy_link_target",
]
