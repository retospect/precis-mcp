"""Shared worker-side selection, configured HTTP MCP sessions and seal review."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content

from precis.errors import Upstream
from precis.flow import steps, transcript, vendors
from precis.flow.host import Host
from precis.load import overlay_store
from precis.load.availability import Pick, Wait, pick_offering
from precis.utils.llm.accounts import list_pools
from precis_jobrun.slots import active_accounts

if TYPE_CHECKING:
    from precis.workers.executors._context import DispatchContext

# Provisioned read-only for the session account. Neither secret nor DSN is an argument.
_CONFIG = "/etc/precis/flow/mcp.json"
_BOOT = """
import json,os,sys
from pathlib import Path
from urllib.parse import urlsplit
path=Path("/etc/precis/flow/mcp.json")
service=json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
if set(service)!={"precis"}:
    raise SystemExit("One shared MCP endpoint is required")
server=service["precis"]
url=server["url"]
parsed=urlsplit(url)
if server.get("type")!="http" or set(server)!={"type","url","headers"} or server["headers"]!={"Authorization":"Bearer ${PRECIS_MCP_TOKEN}"}:
    raise SystemExit("Invalid MCP configuration")
if not parsed.hostname or parsed.username or parsed.query or parsed.fragment or not (parsed.scheme=="https" or (parsed.scheme=="http" and parsed.hostname in ("127.0.0.1","::1"))):
    raise SystemExit("Expected HTTPS or loopback MCP endpoint")
token=path.with_name("mcp.token")
if token.stat().st_mode & 0o007:
    raise SystemExit("Check token permissions")
value=token.read_text(encoding="utf-8").strip()
if not value or any(c.isspace() for c in value):
    raise SystemExit("Missing MCP configuration")
env={k:os.environ[k] for k in ("PATH","HOME","LANG") if k in os.environ}
env["PRECIS_MCP_TOKEN"]=value
args=sys.argv[1:]
if args[0]=="codex":
    args[-1:]=["-c","mcp_servers.precis.url="+json.dumps(url),"-c",'mcp_servers.precis.bearer_token_env_var="PRECIS_MCP_TOKEN"',"-"]
os.execvpe(args[0],args,env)
"""


class Deferred(Exception):
    def __init__(self, until: datetime, adapter: str | None = None):
        self.until = until
        self.adapter = adapter
        super().__init__("No offering is available now")


def command(pick: Pick, *, writable: bool) -> list[str]:
    argv = vendors.session_argv(
        pick.provider, pick.model, pick.effort, writable=writable
    )
    if pick.provider == "claude":
        argv[argv.index("--mcp-config") + 1] = _CONFIG
        if not writable:
            argv[argv.index("--tools") + 1] = ""
        if pick.effort:
            argv.extend(["--effort", pick.effort])
    else:
        argv[argv.index("--sandbox") + 1] = (
            "workspace-write" if writable else "read-only"
        )
        argv[-1:-1] = [
            "--ignore-user-config",
            "--ignore-rules",
            "--disable",
            "multi_agent",
        ]
        if not writable:
            argv[-1:-1] = ["--disable", "shell_tool"]
    return ["python3", "-I", "-c", _BOOT, *argv]


def account(key: str) -> str:
    pieces = key.partition("@")[2].split("/")
    return pieces[1] if len(pieces) > 1 else ""


def permitted(conn: Any, offerings: Any, run: int) -> set[str]:
    """Serialize admission with the run's initial offering stamp."""
    rows = conn.execute("""SELECT name,adapter,concurrency FROM llm_account
        WHERE enabled AND parked_reason IS NULL AND adapter IN ('claude_p','codex_exec')
        ORDER BY name FOR UPDATE""").fetchall()
    active = active_accounts(conn, exclude=run)
    free = {(name, adapter) for name, adapter, cap in rows if active.get(name, 0) < cap}
    return {
        o.key
        for o in offerings
        if (account(o.key), o.key.partition("@")[2].split("/")[0]) in free
    }


def choose(
    conn: Any,
    pools: Any,
    providers: Collection[str],
    exclude: Collection[str],
    *,
    tiers: tuple[str, ...],
    work_class: str,
    run: int = 0,
    aside: Mapping[str, str] | None = None,
) -> Pick:
    overlay = overlay_store.read_overlay(conn)
    now = datetime.now(UTC)
    available = permitted(conn, overlay.offerings, run)
    choice = pick_offering(
        overlay,
        pools,
        now,
        classes=tiers,
        providers=providers,
        work_class=work_class,
        exclude_vendors=exclude,
        available_keys=available,
        set_aside=aside,
    )
    if isinstance(choice, Wait):
        elsewhere = pick_offering(
            overlay,
            pools,
            now,
            classes=tiers,
            providers=set(vendors.PROVIDERS) - set(providers),
            work_class=work_class,
            exclude_vendors=exclude,
            available_keys=available,
            set_aside=aside,
        )
        if isinstance(elsewhere, Pick):
            raise Deferred(now + timedelta(seconds=60), elsewhere.provider)
        raise Deferred(choice.until)
    return choice


def notes(conn: Any, pick: Pick) -> tuple[str, dict[str, Any]]:
    content = Content(conn, actor="system")

    def memory(alias: str) -> str:
        rows = content.get([alias], follow=True)
        if (
            not rows
            or rows[0].type != "memory"
            or rows[0].retired_at is not None
            or not rows[0].text
        ):
            raise ValueError(f"Missing live prompt configuration {alias}")
        return str(rows[0].text)

    axioms = memory("config:axioms")
    hub = memory("config:model-notes")
    family = {"codex": "Codex", "claude": "Claude"}[pick.provider]
    match = re.search(r"(?im)^\s*(?:\d+[.)]\s*)?" + family + r"\b.*?\[(me\d+)\]", hub)
    if not match:
        raise ValueError("No matching family in config:model-notes")
    note = memory(match[1])
    card = (
        "\n".join(line for line in axioms.splitlines() if re.match(r"^\d+[.)]\s", line))
        or axioms
    )

    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    return card + "\n" + note, {
        "model_note_rev": digest(note),
        "axiom_rev": digest(axioms),
        "offering_key": pick.key,
        "model": pick.model,
        "vendor_class": pick.vendor,
        "effort": pick.effort,
        "flow_account": account(pick.key),
    }


def ask(
    host: Host,
    cwd: Path,
    pick: Pick,
    prompt: str,
    outcomes: Collection[str],
    *,
    writable: bool = False,
    timeout: float = 300,
    tick: Callable[[], bool] | None = None,
    ctx: DispatchContext | None = None,
    task_input: Callable[[], str] | None = None,
) -> dict[str, Any]:
    argv = command(pick, writable=writable)
    capture = transcript.start(ctx, pick, argv, task_input)
    ran = host.confined(
        argv,
        cwd=cwd,
        writable=writable,
        timeout_s=timeout,
        stdin=prompt,
        tick=tick,
    )
    if ran.stopped:
        raise steps.RunnerError("Session stopped or timed out")
    now = datetime.now(UTC)
    reply = (
        capture.reply(ran, now)
        if capture
        else vendors.read_reply(pick.provider, ran, now)
    )
    if not reply.text:
        if transcript.QUOTA.search(reply.error or ""):
            raise Deferred(reply.retry_at or now + timedelta(minutes=15))
        raise steps.RunnerError("The session adapter did not return an answer")
    answer = vendors.answer(reply.text, outcomes)
    if answer is None:
        raise ValueError("Expected one structured answer from the selected offering")
    return answer


def verify(
    *, prompt: str, exclude_vendors: frozenset[str], store: Any
) -> dict[str, Any]:
    """A standalone verdict has no generated provenance fields."""
    try:
        host = steps._host()
        providers = vendors.installed(host)
        pools = list_pools(store)
        with store.tx() as conn:
            pick = choose(
                conn,
                pools,
                providers,
                exclude_vendors,
                tiers=("plan", "exec"),
                work_class="interactive",
            )
            context, meta = notes(conn, pick)
        cwd = host.workdir("verify")
        try:
            answer = ask(
                host,
                cwd,
                pick,
                context
                + "\n"
                + prompt
                + "\nReturn JSON with outcome OK or BLOCK and a summary.",
                {"OK", "BLOCK"},
            )
            return {**meta, "outcome": answer["outcome"], "answer": answer}
        finally:
            host.remove(cwd)
    except (OSError, ValueError, steps.RunnerError, Deferred) as exc:
        raise Upstream(
            "Independent review unavailable",
            next="check worker configuration, prompt aliases and available offerings",
        ) from exc
