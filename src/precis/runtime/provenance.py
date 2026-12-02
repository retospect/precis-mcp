"""Reconcile prose mentions after a ref-backed handler write."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from precis.errors import PrecisError
from precis.handlers._memory_link_receipt import MentionSync
from precis.store._secret_scope import secret_fence
from precis.utils import handle_registry
from precis.utils.mentions import NO_REFERENCE_KINDS

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.response import Response
    from precis.store import Store

log = logging.getLogger(__name__)

# These handlers own the text boundaries, transaction and special edge or
# receipt semantics. They use the same mention resolver as this fallback.
_HANDLER_SYNC = frozenset({"checklist", "draft", "finding", "memory", "todo"})


def _address_ref_id(
    store: Store, kind: str, address: Any, conn: Connection
) -> int | None:
    """Resolve a caller-supplied address within the requested kind.

    A handler receipt names a refs PK. An edit may omit it and address
    the ref through the caller's own ``id=`` spelling — and dispatch
    rewrites only a scalar handle before the handler runs, so a batch
    element (``id=['gr1', ...]`` under an explicit ``kind=``), a
    ``kind:``-prefixed handle (``id='taxon:tn42'``) and a plan node's
    ``pe<N>`` chunk handle all arrive here unrewritten. ``get_ref``'s
    string path resolves cite keys only, so those spellings need the
    handle decoder, kind-checked against the write's kind (gr746600
    review: they used to skip reconciliation silently).
    """
    if isinstance(address, int):
        ref = store.get_ref(kind=kind, id=address, conn=conn)
        return ref.id if ref is not None else None
    if not isinstance(address, str):
        return None
    text = address.split("~", 1)[0].strip()
    prefix = f"{kind}:"
    if text.startswith(prefix):
        text = text[len(prefix) :].strip()
    if not text:
        return None
    if text.isascii() and text.isdecimal():
        ref = store.get_ref(kind=kind, id=int(text), conn=conn)
        return ref.id if ref is not None else None
    ref = store.get_ref(kind=kind, id=text, conn=conn)
    if ref is not None:
        return ref.id
    parsed = handle_registry.parse(handle_registry.normalize(text))
    if parsed is None or parsed[0] != kind:
        return None
    resolved = store.resolve_handle(text, conn=conn)
    return int(resolved.ref_id) if resolved is not None else None


def _ref_prose(
    store: Store, ref_id: int, conn: Connection, *, lock: bool
) -> str | None:
    """One ref's full mention-bearing prose (title, hook, definition, chunks).

    ``None`` for a missing/retired ref or a kind that owns its sync.
    ``lock=True`` (the post-write reconcile) serializes against a
    concurrent reconcile; the pre-edit snapshot reads unlocked — it only
    feeds the keep-hint's before/after comparison, never a write.
    """
    row = conn.execute(
        "SELECT kind, title, meta->>'hook', meta->>'definition' "
        "FROM refs WHERE ref_id = %s AND retired_at IS NULL "
        f"AND {secret_fence('refs', path='get')}"
        + (" FOR NO KEY UPDATE" if lock else ""),
        (ref_id,),
    ).fetchone()
    if row is None or row[0] in _HANDLER_SYNC | NO_REFERENCE_KINDS:
        return None
    chunks = store.chunks.list_chunks_for_ref(ref_id, conn=conn)
    return "\n\n".join(
        value for value in (*row[1:], *(chunk.text for chunk in chunks)) if value
    )


def capture_prior_prose(
    store: Store | None,
    kind: str,
    args: dict[str, Any],
    *,
    resolve_node: Callable[[str | int], int] | None = None,
) -> dict[int, str] | None:
    """Snapshot fallback-kind prose before an edit, keyed by ref_id.

    The post-write reconcile runs after the handler commits, when the
    pre-edit prose is gone; without it the keep-hint cannot tell a
    mention this edit removed from one an earlier edit already kept
    (gr826807). Reuse the handler resolver when it owns the address
    grammar, as with taxon names, aliases and paths. A failed snapshot
    only costs the hint, never the write.
    """
    if (
        store is None
        or kind in _HANDLER_SYNC | NO_REFERENCE_KINDS
        or args.get("dry_run")
    ):
        return None
    ident = args.get("id")
    if ident is None:
        return None
    addresses = ident if isinstance(ident, list) else [ident]
    prior: dict[int, str] = {}
    for address in addresses:
        if not isinstance(address, (int, str)):
            continue
        try:
            node_id = resolve_node(address) if resolve_node is not None else None
            with store.pool.connection() as conn:
                ref_id = (
                    node_id
                    if resolve_node is not None
                    else _address_ref_id(store, kind, address, conn)
                )
                if ref_id is None or ref_id in prior:
                    continue
                text = _ref_prose(store, ref_id, conn, lock=False)
                if text is not None:
                    prior[ref_id] = text
        except PrecisError:
            # The edit handler reports invalid or ambiguous addresses.
            continue
        except Exception:
            log.warning(
                "prior-prose snapshot failed for %s:%s", kind, address, exc_info=True
            )
    return prior or None


def sync_write_mentions(
    store: Store | None,
    verb: str,
    kind: str,
    args: dict[str, Any],
    response: Response,
    *,
    previous: dict[int, str] | None = None,
) -> Response:
    """Reconcile the persisted prose of a successful put or edit.

    ``previous`` maps ref_id → pre-edit prose (:func:`capture_prior_prose`)
    so the keep-hint fires only for a mention this edit removed; without
    it dropped-mention edges are still kept, just not hinted.
    """
    if (
        store is None
        or kind in _HANDLER_SYNC | NO_REFERENCE_KINDS
        or args.get("dry_run")
        or response.reused
    ):
        return response
    ident = args.get("id")
    addresses: list[Any]
    if response.ref_id is not None:
        addresses = [response.ref_id]
    elif verb == "edit" or ident is not None:
        addresses = ident if isinstance(ident, list) else [ident]
    else:
        return response
    notices: list[str] = []
    for address in addresses:
        if not isinstance(address, (int, str)):
            continue
        try:
            with store.atomic() as conn:
                # A handler receipt names the result, which may have a
                # different kind (or even PK) after conversion.
                ref_id = response.ref_id
                if ref_id is None:
                    ref_id = _address_ref_id(store, kind, address, conn)
                if ref_id is None:
                    continue
                # Serialize reconciliation for this source. Read the text
                # only after obtaining the lock, so an older dispatch
                # finishing late cannot overwrite a newer edge set.
                text = _ref_prose(store, ref_id, conn, lock=True)
                if text is None:
                    continue
                sync = MentionSync(
                    store,
                    ref_id,
                    replace_links=True,
                    previous_text=(previous or {}).get(ref_id),
                )
                sync.apply(sync.resolve(text), text=text, conn=conn, skip_invalid=True)
                notices.extend(sync.notices)
        except Exception:
            # The handler has already committed. Disclose the failed
            # reconciliation without presenting its write as retryable.
            log.warning("mention sync failed for %s:%s", kind, address, exc_info=True)
            notices.append(f"Could not reconcile mention links for {kind}:{address}.")
    if notices:
        return replace(response, body=response.body + "\n\n" + "\n\n".join(notices))
    return response
