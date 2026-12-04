"""Long-lived precis MCP subprocess client.

asa_bot keeps one ``precis serve`` subprocess running across its
lifetime, talks to it over stdio JSON-RPC. Same transport claude
uses for MCP. Background health-check restarts on crash.

Concurrent callers serialize through an asyncio.Lock so request/
response framing stays sane on the single pipe.

Run attribution (gr540852): the serve subprocess env freezes at spawn,
so a per-turn ``PRECIS_CURRENT_AGENTLOG`` can never reach it that way —
the id rides ``CallToolRequest.params._meta`` instead (the server's
``tools/core._ctx_run_context`` binds it for the call). Callers pass it
explicitly (``call_tool(..., agentlog_id=…)``) or bind it for a whole
turn with :func:`run_context`; ``PRECIS_CURRENT_SOURCE`` goes the other
way — a static ``"asa_bot"`` in the spawn env, since every call this
client makes is daemon work.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
from collections.abc import Iterator
from typing import Any

from asa_bot.config import PrecisConfig
from precis.mcpd.wire import Refusal, to_wire

log = logging.getLogger(__name__)

#: The task-local run context :func:`run_context` binds — an
#: ``{agentlog_id, source}`` dict ``call_tool`` folds into
#: ``params._meta`` so the serve-side ledger stamps the call to the run.
_RUN_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "asa_bot_precis_run", default=None
)


class PrecisToolError(RuntimeError):
    """The ``tools/call`` result carried ``isError: true``.

    The serve renders refusals (``[error:BadInput] …``) as ordinary
    ``content`` text under the error flag, so the message is the
    server's own rendered error. Surfacing it as an exception — rather
    than as result text — keeps a refusal from being rendered like a
    hit list (gr663484: ``/precis status`` showed "(empty)" or an
    error line indistinguishable from data for every kind).
    """


@contextlib.contextmanager
def run_context(
    *, agentlog_id: int | None = None, source: str | None = None
) -> Iterator[None]:
    """Bind run attribution for the calling task's ``call_tool``s.

    Everything the task does within the block — the user-turn capture,
    the preamble reads — carries ``_meta.precis`` naming the turn's
    agentlog. Task-scoped (a ContextVar), so the health-check loop and
    other tasks' calls stay unattributed. Keys left ``None`` are simply
    absent from the meta — the serve falls back to its own env for them.
    """
    token = _RUN_CTX.set({"agentlog_id": agentlog_id, "source": source})
    try:
        yield
    finally:
        _RUN_CTX.reset(token)


def bind_run(agentlog_id: int | str | None = None, source: str | None = None) -> None:
    """Bind run attribution for the calling task until the next bind.

    The persistent companion of :func:`run_context` — asa's turn workers
    are one task per conv that rebind before each turn's first call, so
    a set that outlives its turn never leaks onto another run's calls.
    ``bind_run()`` (no args) clears a stale binding.
    """
    _RUN_CTX.set({"agentlog_id": agentlog_id, "source": source})


def _run_meta(
    *, agentlog_id: int | str | None = None, source: str | None = None
) -> dict[str, Any]:
    """The ``params._meta.precis`` block for one call, or ``{}``.

    Explicit kwargs win over the :func:`run_context` binding; a key with
    no value anywhere is omitted (the serve falls back to its env). A
    non-numeric ``agentlog_id`` is dropped with a warning rather than
    failing the call — attribution must never break the tool call it
    labels, same contract as the server-side readers.
    """
    bound = _RUN_CTX.get() or {}
    log_id = agentlog_id if agentlog_id is not None else bound.get("agentlog_id")
    src = source if source is not None else bound.get("source")
    meta: dict[str, Any] = {}
    if log_id is not None:
        try:
            v = int(str(log_id).strip())
            if v > 0:
                meta["agentlog_id"] = v
        except (TypeError, ValueError):
            log.warning("precis run-context: bad agentlog_id %r", log_id)
    if src is not None and str(src).strip():
        meta["source"] = str(src).strip()
    return {"precis": meta} if meta else {}


class PrecisClient:
    """JSON-RPC client over a long-lived precis MCP subprocess."""

    def __init__(self, cfg: PrecisConfig) -> None:
        self._cfg = cfg
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self._dispatch: bool | None = None
        self._initialized = False
        # Set by _kill: returncode stays None until the loop reaps the
        # child, so it cannot tell the next request the process is dead.
        self._killed = False

    async def start(self) -> None:
        await self._spawn()
        # Kick a tools/list so we know the server actually came up.
        await self.request("tools/list", {})

    async def _spawn(self) -> None:
        env = dict(os.environ)
        env.update(self._cfg.env)
        # config.yaml's DSN beats an inherited (possibly stale agent_rw)
        # PRECIS_DATABASE_URL; only an explicit ``precis.env`` pin outranks it.
        if self._cfg.database_url and "PRECIS_DATABASE_URL" not in self._cfg.env:
            env["PRECIS_DATABASE_URL"] = self._cfg.database_url
        # tool_calls.source on every call this client makes: the
        # producing job is the daemon itself (gr540852). ``setdefault`` —
        # the launchd env or config may pin a different producer.
        env.setdefault("PRECIS_CURRENT_SOURCE", "asa_bot")
        self._proc = await asyncio.create_subprocess_exec(
            *self._cfg.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._initialized = False
        self._killed = False
        self._dispatch = None
        log.info("precis MCP spawned pid=%s", self._proc.pid)

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        # MCP requires an initialize handshake before any other calls.
        await self._send_recv(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "asa-bot", "version": "0.1.0"},
            },
        )
        await self._send_notification("notifications/initialized")
        self._initialized = True

    async def request(
        self, method: str, params: dict[str, Any], *, legacy_call: bool = False
    ) -> Any:
        """Send a JSON-RPC request, return the result or raise.

        Bounded by ``request_timeout_seconds``: the lock is held across the
        response read, so an unbounded read on a hung subprocess wedged
        every later call (gr479812). On timeout the subprocess is killed;
        the next request respawns it. Raw requests pass through verbatim.
        ``call_tool`` sets ``legacy_call`` to translate on the active pipe.
        """
        async with self._lock:
            await self._respawn_if_dead()
            try:
                return await asyncio.wait_for(
                    self._request_locked(method, params, legacy_call=legacy_call),
                    timeout=self._cfg.request_timeout_seconds,
                )
            except TimeoutError:
                log.error(
                    "precis MCP %s timed out after %ss — killing subprocess",
                    method,
                    self._cfg.request_timeout_seconds,
                )
                self._kill()
                raise TimeoutError(
                    f"precis MCP {method} timed out after "
                    f"{self._cfg.request_timeout_seconds:g}s"
                ) from None

    async def _request_locked(
        self, method: str, params: dict[str, Any], *, legacy_call: bool = False
    ) -> Any:
        await self._ensure_initialized()
        if legacy_call:
            # Negotiate under the pipe lock, after any respawn. Translating
            # before acquiring it could send a previous child's call form.
            if self._dispatch is None:
                await self._request_locked("tools/list", {})
            if self._dispatch:
                wire = to_wire(params["name"], params["arguments"])
                if isinstance(wire, Refusal):
                    raise PrecisToolError(wire.reason)
                name, arguments = wire
                params = {**params, "name": name, "arguments": arguments}
        if method == "tools/list":
            listing = await self._send_recv(method, params)
            self._dispatch = any(t["name"] == "create" for t in listing["tools"])
            return listing
        return await self._send_recv(method, params)

    async def _respawn_if_dead(self) -> None:
        proc = self._proc
        if proc is not None and not self._killed and proc.returncode is None:
            return
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5)
        await self._spawn()

    def _kill(self) -> None:
        if self._proc is None:
            return
        self._killed = True
        with contextlib.suppress(ProcessLookupError):
            self._proc.kill()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        agentlog_id: int | str | None = None,
        source: str | None = None,
    ) -> Any:
        """Convenience: invoke an MCP tool, return its content text.

        ``agentlog_id`` / ``source`` declare the call's run context on
        ``params._meta.precis`` — the channel a long-lived serve has for
        per-run attribution (see the module docstring). Explicit kwargs
        win over a :func:`run_context` binding.

        Raises :class:`PrecisToolError` when the result carries
        ``isError`` — the rendered error text becomes the exception
        message; an error envelope with no text content still raises,
        never collapses to a silent ``""``.
        """
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        meta = _run_meta(agentlog_id=agentlog_id, source=source)
        if meta:
            params["_meta"] = meta
        resp = await self.request("tools/call", params, legacy_call=True)
        # MCP tool responses come back as {"content": [{"type": "text",
        # "text": "..."}], "isError": false}.
        content = resp.get("content") if isinstance(resp, dict) else None
        chunks = []
        for c in content or ():
            if isinstance(c, dict) and c.get("type") == "text":
                chunks.append(c.get("text", ""))
        text = "\n".join(chunks)
        if isinstance(resp, dict) and resp.get("isError"):
            raise PrecisToolError(
                text or f"precis {name}: tool error (isError, no detail)"
            )
        return text

    async def _send_recv(self, method: str, params: dict[str, Any]) -> Any:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("precis MCP not started")
        self._next_id += 1
        req_id = self._next_id
        req = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        line = json.dumps(req) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        await self._proc.stdin.drain()
        # Read until we get the matching id. precis MCP may emit
        # notifications interleaved; ignore those.
        while True:
            raw = await self._proc.stdout.readline()
            if not raw:
                raise ConnectionError("precis MCP closed stdout")
            try:
                msg = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                log.warning("precis MCP non-JSON line: %r", raw[:200])
                continue
            if msg.get("id") != req_id:
                # Notification or response to a different request — skip.
                continue
            if "error" in msg:
                raise RuntimeError(f"precis MCP error: {msg['error']}")
            return msg.get("result")

    async def _send_notification(self, method: str) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        msg = {"jsonrpc": "2.0", "method": method, "params": {}}
        self._proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def ping(self) -> bool:
        """Liveness **and** DB-kind health.

        ``tools/list`` alone only proves the subprocess is answering the
        MCP handshake — a precis that came up *without a store* (e.g. it
        was spawned during a reboot boot-race while the DB was
        unreachable) still answers ``tools/list`` cleanly but reports
        every DB-backed kind as unavailable — historically
        ``unknown kind``, since gr779330 ``Unsupported … (store
        required)``. That degraded server
        wipes asa's memory/conv/gripe recall for as long as it lives, and
        a liveness-only check never restarts it. So we also probe a cheap
        store-backed read and treat a "kind unavailable" reply as
        unhealthy, which lets :func:`health_loop` respawn it.
        """
        try:
            await asyncio.wait_for(self.request("tools/list", {}), timeout=5)
            # A one-id batch get is a single primary-key lookup that
            # renders a one-line "not found" block (no list render, no
            # embedder) — it still forces the store path. The old
            # ``/open`` list probe was 58% of all tool_calls (gr492453).
            blob = await asyncio.wait_for(
                self.call_tool("get", {"kind": "gripe", "id": [1]}),
                timeout=10,
            )
        except Exception as e:
            log.warning("precis ping failed: %s", e)
            return False
        if (
            "unknown kind" in blob
            or "no kinds in this build support" in blob
            or "disabled in this build (store required)" in blob
        ):
            log.warning(
                "precis ping: DB kinds unavailable — degraded/storeless "
                "server, forcing restart: %.120s",
                blob.replace("\n", " "),
            )
            return False
        return True

    async def restart(self) -> None:
        """Kill + respawn. Used by the health-check loop.

        Kills *before* taking the lock: a request stuck reading a hung
        subprocess holds the lock, and the kill hands its read an EOF so it
        releases. Taking the lock first deadlocked restart behind that very
        request (gr479812).
        """
        old = self._proc
        self._kill()
        async with self._lock:
            if old is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(old.wait(), timeout=5)
            if self._proc is old:
                # Not already respawned by a request that got the lock first.
                self._proc = None
                await self._spawn()

    async def stop(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.terminate()
            await asyncio.wait_for(self._proc.wait(), timeout=5)
        except (ProcessLookupError, TimeoutError):
            if self._proc is not None:
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass


async def health_loop(client: PrecisClient, interval: int) -> None:
    """Background task: check precis health, restart on failure."""
    while True:
        await asyncio.sleep(interval)
        if not await client.ping():
            log.warning("precis MCP unhealthy — restarting")
            try:
                await client.restart()
            except Exception:
                log.exception("precis restart failed")
