"""RandomHandler — random pick from the corpus.

Default ``get(kind='random')`` picks a single undeleted embedded
block at random and returns its canonical handle with a drill-down
hint. Useful for discovery, inspiration, stumbling-into-content, or
agent warmup after a long dry spell.

Design notes:

- No DSL on the corpus-pick path. Earlier iterations exposed a
  dice / int / choice / neighbor / chunk mini-language; the user
  collapsed it back to this one shape. Dice rolls are cheap to
  do in calc or any other tool.
- No filter on the corpus pick. ``kind=`` / ``tag=`` filtering is
  deferred — adding it later is a pure additive change.
- Blocks, not refs. A ref without embedded blocks is skipped.
"""

from __future__ import annotations

from typing import Any, ClassVar

from precis.dispatch import Hub, InitError
from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec, tolerates_extra_kwargs
from precis.response import Response
from precis.store import Store
from precis.utils import handle_registry
from precis.utils.next_block import render_next_section


class RandomHandler(Handler):
    # Keep the args passthrough for dispatch, with no corpus-specific keys.
    ARGS: ClassVar[dict[str, ArgsSpec]] = {"get": ArgsSpec()}

    #: generates values; stores nothing: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True
    spec: ClassVar[KindSpec] = KindSpec(
        kind="random",
        title="Random",
        description=(
            "Return the canonical handle of one undeleted embedded block "
            'for a follow-up get {"path": "<kind>/get", "id": "<id>"}.'
        ),
        supports_get=True,
        is_numeric=False,
        id_required=False,
        placement="system",
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("random: store required")
        self.hub = hub
        self.store: Store = hub.store

    @tolerates_extra_kwargs
    def get(
        self,
        *,
        view: str | None = None,
        args: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> Response:
        # ``id=`` / ``q=`` are deliberately ignored — accepting
        # ``**_kw`` keeps us lenient for agents that pass defaults
        # through every call. (gr334695: explicitly opted out of the
        # dispatch strictness gate rather than left ambiguous.)
        if view not in (None, "", "block"):
            raise BadInput(
                f"unknown random view {view!r}",
                next=(
                    'get {"path": "random/get"} picks a corpus block; '
                    'get {"path": "random/slug"} generates a short identifier'
                ),
            )
        picked = self.store.chunks.random_embedded_chunk()
        if picked is None:
            raise NotFound(
                "corpus has no embedded blocks to pick from",
                next=(
                    "ingest papers / oracles / memories first; "
                    "random needs at least one block with an embedding"
                ),
            )
        block, ref = picked

        handle = _handle(ref, block)
        preview = _preview(block.text)

        body = f"# random\n`{handle}`"
        if preview:
            body += f"\n\n{preview}"
        # Drill-down uses the SAME handle just printed in the body (see
        # ``_handle``) instead of separately re-deriving a
        # ``kind='<slug>~<ord>'`` call — either self-identifies its kind
        # at dispatch (universal 2-char-code handles via
        # ``_maybe_infer_kind_from_handle``, or the colon form via
        # ``_maybe_split_prefixed_id``, both in ``runtime/dispatch.py``),
        # so nothing is lost, and the reader can now visually match the
        # hint against what's on the page.
        body += render_next_section(
            [
                (f"{render_verb('get', None, id=handle)}", "read this block"),
                ('get {"path": "random/get"}', "another random pick"),
            ]
        )
        return Response(body=body)


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _handle(ref: Any, block: Any) -> str:
    """Universal handle for the picked block — this is ALSO what the
    drill-down hint advertises, so the two must always agree (a reader
    who can't visually match the body's handle against the trailer's
    call reads a correct hint as a wrong one).

    Three forms, in preference order:

    1. The computed chunk handle (``pc<chunk_id>``) for a kind with a
       chunk code — self-identifying, no ``kind=`` needed on dispatch
       (``_maybe_infer_kind_from_handle``).
    2. For a code-less **slug** kind (e.g. ``oracle``), the colon form
       ``kind:slug~pos`` — also self-identifying (the colon-prefix
       grammar, ``_maybe_split_prefixed_id``) and the ``~pos`` selector
       is real (the kind supports fetching one block by position).
    3. For a code-less **numeric** kind (e.g. ``memory``), the colon
       form WITHOUT a selector: ``kind:ref_id``. Numeric kinds render
       the whole ref on ``get`` regardless of which block was picked
       and don't parse a ``~pos`` suffix on ``id=`` — a trailing
       ``~{block.ord}`` here would print a handle that then 400s if
       pasted, which is worse than the mismatch this function exists
       to fix.
    """
    universal = handle_registry.try_format(ref.kind, block.id, chunk=True)
    if universal is not None:
        return universal
    if ref.slug is None:
        return f"{ref.kind}:{ref.id}"
    return f"{ref.kind}:{ref.slug}~{block.ord}"


def _preview(text: str, *, max_chars: int = 160) -> str:
    """First non-empty line clipped to ``max_chars``.

    Keeps the response body short; the full block content is one
    ``get()`` away via the drill-down hint. An empty preview is
    rendered as an empty string so the caller's f-string can
    skip it cleanly.
    """
    for line in text.splitlines():
        s = line.strip()
        if s:
            if len(s) > max_chars:
                return s[: max_chars - 1].rstrip() + "…"
            return s
    return ""
