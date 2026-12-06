"""``/settings`` — the DB-resident settings editor
(:mod:`precis.settings`), sibling of the ``/secrets`` vault editor and the
``/budget`` cap editor.

The key-memory editor follows the signed-in account's stable pointer and
uses the memory handler's write pipeline and audit events. Browser saves
and restores share the MCP body, derived data, and history. Each save
checks its body snapshot so an edit from another writer survives.

Unlike ``/secrets`` this page is **not** write-only: settings values aren't
secrets (the redact-rule from `gr690347` —
"would you redact it in a log line?" no → settings), so the current
resolved value is shown and pre-fills each row's edit field.

``set`` refuses an unregistered key and validates the submitted value
against the registered type (:func:`precis.cli.settings.coerce_for_write`
— shared with the CLI so the two surfaces enforce identically) before
writing; a rejected write re-renders the page with an error banner rather
than silently no-op'ing or storing junk.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from urllib.parse import quote_plus

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from precis import settings as psettings
from precis.acting_user import actor_for
from precis.cli.settings import coerce_for_write
from precis.errors import BadInput, Gone, NotFound, Upstream
from precis.handle_words import to_words
from precis.handlers.memory import MemoryHandler
from precis.key_memory import instructions
from precis.store import Ref
from precis.users import WebUser
from precis_web.auth import current_user
from precis_web.deps import get_runtime, get_store, human_write_context, templates

router = APIRouter(prefix="/settings", tags=["settings"])
_PRIVATE = {"Cache-Control": "no-store"}


@dataclass(frozen=True)
class _KeyMemory:
    user: WebUser
    ref: Ref
    handler: MemoryHandler


def _key_memory(request: Request) -> _KeyMemory | None:
    from precis.content import stood_down

    if message := stood_down("memory", "settings memory editor"):
        import logging

        logging.getLogger(__name__).info(message)
        return None

    authenticated = current_user(request)
    if authenticated is None:
        return None
    store = get_store(request)
    user = store.get_web_user_by_id(authenticated.id)
    if user is None or not user.enabled or user.key_memory_id is None:
        return None
    ref = store.get_ref(kind="memory", id=user.key_memory_id)
    if ref is None or ref.owner_login != user.login:
        return None
    handler = get_runtime(request).hub.handler_for("memory")
    if not isinstance(handler, MemoryHandler):
        return None
    return _KeyMemory(user, ref, handler)


def _render(
    request: Request, *, error: str = "", memory_error: str = "", status: int = 200
) -> HTMLResponse:
    store = get_store(request)
    from precis.content import stood_down

    memory_error = memory_error or stood_down("memory", "settings memory editor") or ""
    key_memory = _key_memory(request)
    editor = None
    if key_memory is not None:
        user, ref, handler = key_memory.user, key_memory.ref, key_memory.handler
        body, revision = handler.editor_body(ref)
        history = store.events_for(ref.id, event="body_replaced", limit=10)
        editor = {
            "id": ref.id,
            "words": to_words(ref.id),
            "instructions": instructions(user),
            "body": body,
            "revision": revision,
            "history": [
                {
                    "id": event.event_id,
                    "source": event.source,
                    "at": event.ts.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
                    "previous": event.payload["old_text"],
                }
                for event in history
                if "old_text" in event.payload
            ],
        }
    return templates.TemplateResponse(
        request,
        "settings/index.html.j2",
        {
            "active_tab": "settings",
            "rows": psettings.list_settings(store=store),
            "error": error,
            "memory_error": memory_error,
            "key_memory": editor,
        },
        status_code=status,
        headers=_PRIVATE,
    )


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def index(request: Request, error: str = "") -> HTMLResponse:
    """Render the registered inventory + the per-row set/clear editor."""
    return _render(request, error=error)


@router.post("/key-memory")
def save_key_memory(
    request: Request,
    revision: str = Form(...),
    text: str = Form(""),
    restore: int | None = Form(None, ge=1, le=2**63 - 1),
) -> Response:
    from precis.content import stood_down

    if message := stood_down("memory", "settings memory save"):
        return Response(
            message, status_code=503, media_type="text/plain", headers=_PRIVATE
        )
    key_memory = _key_memory(request)
    if key_memory is None:
        raise HTTPException(403, "Your key memory is unavailable.", headers=_PRIVATE)
    user, ref, handler = key_memory.user, key_memory.ref, key_memory.handler
    reason = None
    if restore is not None:
        events = get_store(request).events_for(
            ref.id, event="body_replaced", event_id=restore, limit=1
        )
        if not events or "old_text" not in events[0].payload:
            raise HTTPException(404, "Key memory edit not found.", headers=_PRIVATE)
        text = events[0].payload["old_text"] or ""
        reason = f"Restore body before edit {restore} from settings"
    try:
        with human_write_context(request):
            handler.save_editor_body(
                ref,
                text,
                revision=revision,
                source=actor_for(user.abbrev),
                reason=reason,
            )
    except BadInput as exc:
        return _render(request, memory_error=exc.cause, status=409)
    except (NotFound, Gone) as exc:
        raise HTTPException(404, exc.cause, headers=_PRIVATE) from exc
    except Upstream as exc:
        return _render(request, memory_error=exc.cause, status=503)
    return RedirectResponse("/settings#key-memory", status_code=303, headers=_PRIVATE)


@router.post("/set")
async def set_setting(
    request: Request,
    key: str = Form(...),
    value: str = Form(""),
) -> Response:
    """Write a DB override. Refuses an unregistered key or a value that
    doesn't parse as the registered type — redirects back with the reason
    rather than a silent no-op."""
    key = key.strip()
    store = get_store(request)
    entry = psettings.REGISTRY.get(key)
    if entry is None:
        msg = quote_plus(f"unregistered key {key!r} — refusing to set")
        return RedirectResponse(f"/settings?error={msg}", status_code=303)
    if entry.ruling_gated:
        msg = quote_plus(
            f"{key} is ruling-gated (gr593140) — write it from the CLI: "
            "precis settings set with --reason/--motivating-ref naming the ruling"
        )
        return RedirectResponse(f"/settings?error={msg}", status_code=303)
    try:
        coerced = coerce_for_write(entry, value)
    except ValueError as exc:
        return RedirectResponse(
            f"/settings?error={quote_plus(str(exc))}", status_code=303
        )
    psettings.set_setting(key, coerced, store=store)
    return RedirectResponse("/settings", status_code=303)


@router.post("/clear")
async def clear_setting(request: Request, key: str = Form(...)) -> Response:
    """Delete one DB override — reverts to the env / compiled default."""
    key = key.strip()
    entry = psettings.REGISTRY.get(key)
    if entry is not None and entry.ruling_gated:
        msg = quote_plus(
            f"{key} is ruling-gated (gr593140) — clear it from the CLI: "
            "precis settings clear with --reason/--motivating-ref naming the ruling"
        )
        return RedirectResponse(f"/settings?error={msg}", status_code=303)
    if key:
        psettings.clear_setting(key, store=get_store(request))
    return RedirectResponse("/settings", status_code=303)
