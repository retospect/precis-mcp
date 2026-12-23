"""Supervise host-local services independently of the worker rotation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from precis.embedder_wire import PATH_EMBED, EmbedRequest, EmbedResponse
from precis.store import Store
from precis.workers.admission import Footprint, hold_service

log = logging.getLogger(__name__)
_CONFIG_DIR = Path("/opt/precis")
_RETRY_S = 30.0
_RENEW_S = 30.0
_EXIT_CHECK_S = 1.0


@dataclass(frozen=True)
class LocalService:
    name: str
    argv: Sequence[str]
    env: Mapping[str, str]
    footprint: Footprint
    probe: Callable[[], Awaitable[None]]
    interval_s: float
    startup_grace_s: float
    probe_timeout_s: float = 15.0


def _embedder_service(path: Path) -> LocalService:
    config = json.loads(path.read_text(encoding="utf-8"))
    url = config["url"].rstrip("/") + PATH_EMBED
    cpu_milli, mem_mb = int(config["cpu_milli"]), int(config["mem_mb"])
    if min(cpu_milli, mem_mb) <= 0:
        raise ValueError("the embedder needs positive CPU and memory budgets")

    async def probe() -> None:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(url, json=EmbedRequest(["hello"]).to_dict())
            response.raise_for_status()
            result = EmbedResponse.from_dict(response.json())
            if (
                len(result.vectors) != 1
                or not result.dim
                or len(result.vectors[0]) != result.dim
            ):
                raise ValueError("the embedder probe returned an invalid vector")

    return LocalService(
        name="embedder",
        argv=config["argv"],
        env=config["env"],
        footprint=Footprint(cpu_milli=cpu_milli, mem_mb=mem_mb),
        probe=probe,
        interval_s=120,
        startup_grace_s=240,
    )


_SERVICE_FACTORIES: tuple[tuple[str, Callable[[Path], LocalService]], ...] = (
    ("embedder", _embedder_service),
)


def _record_health(store: Store, host: str, service: str, *, healthy: bool) -> None:
    key = f"worker_service_down:{host}:{service}"
    try:
        with store.pool.connection() as conn, conn.transaction():
            if healthy:
                conn.execute("DELETE FROM app_state WHERE key = %s", (key,))
            else:
                conn.execute(
                    "INSERT INTO app_state (key, value) VALUES (%s, '') "
                    "ON CONFLICT (key) DO NOTHING",
                    (key,),
                )
    except Exception:
        log.warning("worker service %s: saving health failed", service, exc_info=True)


async def _probe_service(spec: LocalService) -> None:
    async with asyncio.timeout(spec.probe_timeout_s):
        await spec.probe()


def _watch(
    proc: subprocess.Popen[bytes],
    spec: LocalService,
    stop: threading.Event,
    renew: Callable[[], None],
    healthy: Callable[[], None],
) -> str | None:
    started = time.monotonic()
    probe_at = started + spec.startup_grace_s
    renew_at = started + _RENEW_S
    while not stop.is_set():
        exit_code = proc.poll()
        if exit_code is not None:
            return f"exited with status {exit_code}"
        now = time.monotonic()
        if now >= renew_at:
            renew()
            renew_at = now + _RENEW_S
        if now >= probe_at:
            try:
                asyncio.run(_probe_service(spec))
            except TimeoutError:
                return f"liveness probe exceeded {spec.probe_timeout_s:g}s"
            except Exception as exc:
                log.warning(
                    "worker service %s: liveness probe failed",
                    spec.name,
                    exc_info=True,
                )
                return f"liveness probe failed: {exc}"
            healthy()
            probe_at = time.monotonic() + spec.interval_s
        stop.wait(_EXIT_CHECK_S)
    return None


def _supervise(
    store: Store, host: str, spec: LocalService, stop: threading.Event
) -> None:
    def mark_up() -> None:
        _record_health(store, host, spec.name, healthy=True)

    env = {key: os.environ[key] for key in ("HOME", "PATH") if key in os.environ}
    while not stop.is_set():
        _record_health(store, host, spec.name, healthy=False)
        try:
            with hold_service(
                store, host, spec.name, spec.footprint, spec.argv, {**env, **spec.env}
            ) as child:
                if child is None:
                    log.info("worker service %s: waiting for host admission", spec.name)
                else:
                    proc, renew = child
                    reason = _watch(proc, spec, stop, renew, mark_up)
                    if reason is not None:
                        log.warning(
                            "worker service %s: restarting after %s", spec.name, reason
                        )
                        _record_health(store, host, spec.name, healthy=False)
        except Exception:
            log.exception("worker service %s: supervision failed", spec.name)
            _record_health(store, host, spec.name, healthy=False)
        stop.wait(_RETRY_S)


def _start_service(
    store: Store,
    host: str,
    stop: threading.Event,
    name: str,
    path: Path,
    factory: Callable[[Path], LocalService],
) -> threading.Thread:
    def run() -> None:
        import fcntl  # POSIX worker service hosts

        try:
            with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
                while not stop.is_set():
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        stop.wait(_RETRY_S)
                if not stop.is_set():
                    _supervise(store, host, factory(path), stop)
        except Exception:
            log.exception("worker service %s: could not initialize", name)
            _record_health(store, host, name, healthy=False)

    thread = threading.Thread(target=run, name=f"worker-service-{name}", daemon=True)
    thread.start()
    return thread


def _config_path(name: str) -> Path:
    path = _CONFIG_DIR / f"worker-{name}.json"
    return path if path.is_file() else Path.home() / ".config" / "precis" / path.name


def check_embedder_config() -> None:
    """Require a readable local definition for an explicitly selected embedder."""
    try:
        spec = _embedder_service(_config_path("embedder"))
        if not (
            isinstance(spec.argv, list)
            and spec.argv
            and all(isinstance(arg, str) for arg in spec.argv)
            and isinstance(spec.env, dict)
            and all(isinstance(v, str) for v in spec.env.values())
        ):
            raise ValueError("invalid embedder command")
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("embedder requires a valid worker-embedder.json") from exc


def start_local_services(
    store: Store, host: str, stop: threading.Event
) -> list[threading.Thread]:
    """Start configured services in the system worker; one owner per service."""
    threads = []
    for name, factory in _SERVICE_FACTORIES:
        path = _config_path(name)
        if path.is_file():
            threads.append(_start_service(store, host, stop, name, path, factory))
    return threads
