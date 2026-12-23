"""Private, best-effort model exchanges attached to one claimed task run.

The reader must authorize the parent separately. Never put this data in job
events, diagnostics, generic executor metadata or model context.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal, get_args

from mcp_dispatch_pg import Content

from precis import jobrun
from precis.utils.secret_scan import mask_secrets
from precis.workers import claim_holds

if TYPE_CHECKING:
    from collections.abc import Callable

    from psycopg import Connection

    from precis.workers.executors._context import DispatchContext

_Role = Literal["input", "output", "tool_call", "tool_result"]
_TYPES = {"llm_task", "llm_ro", "llm_code"}
_REDACTED = "<redacted>"
_PRIVATE = re.compile(
    r"reasoning(?:_?content|_?text)?|(?:redacted_?)?thinking|think|analysis|chain_?of_?thought",
    re.I,
)
_SENSITIVE = re.compile(
    r"(?!(?:max|input|output|total)_tokens\b)"
    r"(?:[\w.-]*(?:password|passwd|passphrase|secret|credential|token|authori[sz]ation|cookie|session[_-]?id|"
    r"headers?|(?:api|private|access|auth)[_-]?key)|(?:[\w.-]+[._-])?"
    r"(?:env(?:ironment)?(?:_?var(?:iable)?)?|pwd|key|auth|bearer|session))s?",
    re.I,
)
_BLOCK = re.compile(
    r"(?is)<(think(?:ing)?|reasoning|analysis)\b[^>]*>.*?(?:</\1\s*>|\Z)"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/\-=]+")
_HEADER = re.compile(
    r"(?im)^([ \t]*(?:cookie|set-cookie|(?:proxy-)?authorization|x-api-key):)[^\n]*"
)
_QUOTED = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
_FLAG = re.compile(rf"(?i)(--(?:{_SENSITIVE.pattern})(?:=|[ \t]+))(?:{_QUOTED}|[^\s]+)")
_ASSIGN = re.compile(
    rf"""(?i)(?<![\w.-])({_SENSITIVE.pattern}|{_PRIVATE.pattern})(["']?[ \t]*[:=][ \t]*)"""
    rf"(?:{_QUOTED}|<redacted>|[^\n,;}}&]+)"
)
# Tool results can be bare credentials without a field name. Never keep
# output of a credential or environment read, even if the scanner sees no key.
_PRIVATE_TOOL = re.compile(
    r"(?i)(?:\b(?:printenv|env|set|export|keychain|keyring|credentials?|secrets?)\b"
    r"|(?:\.ssh|\.aws|\.netrc|\.npmrc|\.pgpass|/proc/\S+/environ|mcp\.token)"
    r"|\b(?:api[_-]?key|[\w-]+_(?:token|password|secret|key))\b)"
)


@dataclass(frozen=True, repr=False)
class Message:
    role: _Role
    text: str
    name: str = ""


@dataclass(frozen=True, repr=False)
class Exchange:
    model: str
    messages: tuple[Message, ...]


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        if any(_PRIVATE.fullmatch(str(value.get(key, ""))) for key in ("type", "role")):
            return _REDACTED
        sensitive_name = _SENSITIVE.fullmatch(str(value.get("name", "")))
        return {
            mask(key): _REDACTED
            if _SENSITIVE.fullmatch(key) or (sensitive_name and key == "value")
            else _clean(item)
            for key, item in value.items()
            if not _PRIVATE.fullmatch(key)
        }
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return mask(value) if isinstance(value, str) else value


def mask(text: str) -> str:
    """Mask structured arguments and free text without logging either."""
    try:
        if text.lstrip().startswith(("{", "[")):
            try:
                raw = json.loads(text)
            except json.JSONDecodeError:
                pass
            else:
                clean = _clean(raw)
                return text if clean == raw else json.dumps(clean, ensure_ascii=False)
        text = _BLOCK.sub("", text)
        text = re.sub(r"(?is)^.*?</(?:think(?:ing)?|reasoning|analysis)\s*>", "", text)
        text = _HEADER.sub(r"\1 <redacted>", text)
        text = _FLAG.sub(r"\1<redacted>", text)
        text = _BEARER.sub(_REDACTED, text)
        text = _ASSIGN.sub(r"\1\2<redacted>", text)
        return mask_secrets(text, warn=False)
    except (ValueError, RecursionError, TypeError, UnicodeError):
        return _REDACTED


def _withhold(name: str, text: str, permitted: Callable[[str], bool] | None) -> bool:
    """Keep record results only when their precise source can be checked."""
    verb = name.lower().split("__")[-1].split("/")[-1]
    if verb == "search":
        return True
    if verb == "get":
        try:
            args = json.loads(text)
        except ValueError:
            return True
        ref = args.get("id") if isinstance(args, dict) else None
        if not isinstance(ref, str) or not re.fullmatch(
            r"(td|gr|me|al)[1-9][0-9]{0,17}", ref
        ):
            return True
        return permitted is not None and not permitted(ref)
    return (
        bool(_PRIVATE_TOOL.search(text))
        if verb in {"read", "bash", "grep", "glob", "shell", "command_execution"}
        else False
    )


def _exchange(data: Any, permitted: Callable[[str], bool] | None = None) -> Exchange:
    if (
        not isinstance(data, dict)
        or data.keys() != {"model", "messages"}
        or not isinstance(data["model"], str)
        or not data["model"].strip()
        or not isinstance(data["messages"], (tuple, list))
        or not data["messages"]
    ):
        raise ValueError
    messages = []
    withheld: set[str] = set()
    for row in data["messages"]:
        if (
            not isinstance(row, dict)
            or row.keys() != {"role", "text", "name"}
            or row["role"] not in get_args(_Role)
            or not isinstance(row["text"], str)
            or not isinstance(row["name"], str)
        ):
            raise ValueError
        role, text, name = row["role"], row["text"], row["name"]
        if role == "tool_call" and _withhold(name, text, permitted):
            # Parallel calls can have the same name and arrive out of order.
            # A position is insufficient to identify their results.
            withheld.add(name)
            if name.lower().split("__")[-1].split("/")[-1] == "get":
                text = "[Record unavailable]"
        if role == "tool_result" and name in withheld:
            text = "[Tool result withheld]"
        messages.append(Message(role, mask(text), mask(name)))
    return Exchange(mask(data["model"]), tuple(messages))


def _identity(run: jobrun.Run) -> dict[str, Any]:
    return {
        "run": run.id,
        "parent": run.parent,
        "generation": run.claim_generation,
        "kind": run.job_type,
    }


def read(
    run: jobrun.Run, *, permitted: Callable[[str], bool] | None = None
) -> tuple[Exchange, ...]:
    """Reject copied, stale, malformed or cancelled captures as absent."""
    data = run.data.get("task_log") if isinstance(run.data, dict) else None
    if (
        not isinstance(data, dict)
        or run.job_type not in _TYPES
        or run.state not in {"running", "succeeded", "failed", "timed-out"}
        or data.keys() != {"run", "parent", "generation", "kind", "exchanges"}
        or not isinstance(data["exchanges"], list)
        or any(
            type(data[k]) is not int or data[k] <= 0
            for k in ("run", "parent", "generation")
        )
        or any(data[key] != value for key, value in _identity(run).items())
    ):
        return ()
    try:
        return tuple(_exchange(item, permitted) for item in data["exchanges"])
    except (TypeError, ValueError, RecursionError):
        return ()


def _held(ctx: DispatchContext, conn: Connection) -> jobrun.Run | None:
    grant = claim_holds.captured(ctx.meta)
    if grant is None or not claim_holds.valid_grant(ctx.ref_id, grant):
        return None
    # Optional logging may never hold up cancellation or model execution.
    conn.execute("SET LOCAL lock_timeout = '250ms'")
    run = jobrun.try_hold(conn, ctx.ref_id)
    if (
        run is None
        or run.job_type not in _TYPES
        or run.state != "running"
        or not run.parent
    ):
        return None
    content = Content(conn, actor=run.created_by)
    if not content.lock(run.parent):
        return None
    rows = content.get(run.parent, follow=False, mark=None, view="keywords")
    if (
        not rows
        or rows[0].id != run.parent
        or rows[0].type not in ("todo", "gripe")
        or rows[0].root is not None
        or rows[0].retired_at
        or rows[0].replaced_by
        or not claim_holds.authorized(conn, run, grant)
    ):
        return None
    return run


def eligible(ctx: DispatchContext) -> bool:
    """Verify the actual queue and parent without retaining locks during inference."""
    try:
        if claim_holds.captured(ctx.meta) is None:
            return False
        with ctx.store.tx() as conn:
            return _held(ctx, conn) is not None
    except Exception:  # noqa: BLE001 - optional capture must never fail the task
        return False


def save(ctx: DispatchContext, exchange: Exchange) -> None:
    """Append under the run lock, rechecking the parent and the current grant."""
    try:
        clean = _exchange(asdict(exchange))
        with ctx.store.tx() as conn:
            run = _held(ctx, conn)
            if run is None:
                return
            items = [asdict(item) for item in (*read(run), clean)]
            data = _identity(run) | {"exchanges": items}
            jobrun.data_put(conn, run.id, {"task_log": data})
    except Exception:  # noqa: BLE001 - discard optional telemetry, never log its body
        return
