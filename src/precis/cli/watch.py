"""``precis ingest --watch`` (legacy CLI name: ``precis watch``) — directory
watcher that auto-ingests dropped PDFs (unrelated to the `level:recurring`
todo **watch** — see glossary).

Loops over a directory using ``watchdog``. For every PDF that arrives
(new file event, or an existing file at startup with ``--backfill``):
(1) wait for the file size to stabilise (debounce, avoids partially-
written downloads); (2) call :func:`precis.ingest.add.precis_add` with
a :class:`PdfInput`; (3) on success, move to
``<corpus>/<letter>/<cite_key>.pdf`` (one-letter lower-case shard); (4)
on failure, move to ``<watch_dir>/errors/<YYYYMMDD-HHMMSS>/`` with a
sibling ``<filename>.error.txt`` traceback.

Every successful ingest appends a TSV line to ``<corpus>/ingest.log``
("who added what when"). Idempotency hits (``inserted=False``) get
``status=existed`` instead of ``inserted`` and move to
``errors/duplicates/`` (already known, not useless).

``watchdog`` is a direct dep (pyproject cleanup promoted it off the
transitive ``acatome-extract[embeddings]`` pull so resolution survives
the acatome dep being dropped).
"""

from __future__ import annotations

import argparse
import atexit
import getpass
import hashlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any

from psycopg import OperationalError
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from precis.alert_ids import RULES_BY_ID
from precis.alerts import notify_critical_alert, raise_alert
from precis.cli._common import resolve_dsn
from precis.corpus_layout import corpus_pdf_dest
from precis.errors import DraftExportRefused
from precis.ingest.add import (
    IngestResult,
    MarkupInput,
    MarkupTriggerSpent,
    PdfInput,
    PresInput,
    TalkPhotosInput,
    precis_add,
)
from precis.ingest.fetch_sidecar import (
    SIDECAR_SUFFIX,
    FetchSidecar,
    clear_sidecar,
    read_sidecar,
)
from precis.ingest.pres import PHOTO_BATCH_SOURCE, kebab_slug
from precis.store import Store

log = logging.getLogger(__name__)

# Default debounce — wait this many seconds between size-stability
# checks before declaring a file "settled" and ready to process.
# Conservative: a 5 s window absorbs network stalls during slow
# copies (Wi-Fi pauses, NFS/SMB retries, AirDrop ramp-up) at the
# cost of an extra 5 s of latency between drop and ingest start.
# That trade is right for our workflow — Marker takes minutes per
# paper anyway, so 5 s of front-end debounce is invisible against
# the back-end work. Bumped from 0.1 s on 2026-05-31.
DEFAULT_DEBOUNCE = 5.0
# Polling-observer interval — only matters when watchdog falls back
# off inotify (network mounts, some macOS edge cases). Native inotify
# events fire instantly regardless of this knob. 15 s is fine because
# Marker takes minutes per paper anyway; aggressive polling just
# clobbers the filesystem with stat() calls for zero throughput gain.
# Bumped from 1.0 s on 2026-05-31.
DEFAULT_POLL_INTERVAL = 15.0

# Subdirectories of the watch dir that are managed by precis-watch
# itself; events on these never trigger ingest. Explicit list so
# operators can drop cooperative dirs without breaking anything.
# ``.staging`` (dotted, matching the on-disk name) holds fetch_oa's
# not-yet-published markup triggers (gr170349) — never watcher-visible.
# ``.uploads`` (also dotted) was the signed-upload route's staging
# dir (gr517423 slice 6) — staging moved out of the watched tree to
# ``PRECIS_UPLOAD_STAGING`` (feat-a2 MF1: the out-of-repo
# acatome-extract watcher scans this inbox too), but the name stays
# managed as a second guard: ingesting a stray staged PDF directly
# would mint an unbound paper and move the file away before its
# ``pdf_upload`` attach could run.
_MANAGED_DIRS: frozenset[str] = frozenset(
    {"errors", "completed", ".staging", ".uploads"}
)

_TALK_PHOTO_DIR = "talk-photos"
_TALK_READY = ".ready"

# Inbox sub-trees that select the ingest kind. Files outside any of
# these go through the paper pipeline (back-compat with the flat
# layout the watcher saw before this routing landed).
_KIND_DIRS: frozenset[str] = frozenset(
    {"papers", "books", "presentations", "cfp", "datasheets"}
)

# Sentinel segment inside any kind subtree: components *after* this
# segment become ``topic:<kebab-slug>`` open tags on the ingested
# ref. So ``inbox/papers/tagging/matthias-quantum/foo.pdf`` adds
# ``topic:matthias-quantum``; nested ``inbox/papers/tagging/
# matthias-quantum/lecture-3/foo.pdf`` adds both ``topic:matthias-
# quantum`` and ``topic:lecture-3``.
_TAGGING_SENTINEL: str = "tagging"


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def add_parser(sub: argparse._SubParsersAction) -> None:
    """Register ``precis ingest`` on ``sub`` (legacy command name: ``watch``).

    ``--watch`` is required today (the only mode this subcommand offers is
    the long-running directory watcher) — a flag rather than baking the verb
    into the subcommand name, so a future one-shot (non-watching) ingest
    mode has somewhere to land without another CLI rename.
    """
    p = sub.add_parser(
        "ingest",
        help="Watch a directory and auto-ingest PDFs into the v2 schema.",
        description=(
            "Long-running watcher: every PDF dropped into <watch-dir> is "
            "ingested via precis_add() and moved to the corpus on success "
            "or to <watch-dir>/errors/ on failure. Publish "
            "talk-photos/<talk>/.ready after copying a finished slide photo batch."
        ),
    )
    p.add_argument(
        "--watch",
        action="store_true",
        required=True,
        help="Run the long-running directory watcher (the only mode today).",
    )
    p.add_argument(
        "watch_dir",
        type=Path,
        help="Directory to monitor for new PDFs.",
    )
    p.add_argument(
        "--corpus-dir",
        type=Path,
        default=None,
        help=(
            "Where to move paper PDFs after successful ingest. "
            "Defaults to ~/work/corpus/."
        ),
    )
    p.add_argument(
        "--corpus-pres-dir",
        type=Path,
        default=None,
        help=(
            "Where to move slide-deck PDFs ingested from "
            "inbox/presentations/ after successful ingest. Defaults "
            "to <corpus-dir>.parent / corpus_pres."
        ),
    )
    p.add_argument(
        "--no-backfill",
        action="store_true",
        help="Skip processing of PDFs already present at startup.",
    )
    p.add_argument(
        "--no-recursive",
        action="store_true",
        help="Don't watch subdirectories.",
    )
    p.add_argument(
        "--polling",
        action="store_true",
        help=(
            "Force the polling observer (use on network mounts or "
            "containers where inotify isn't reliable)."
        ),
    )
    p.add_argument(
        "--debounce",
        type=float,
        default=DEFAULT_DEBOUNCE,
        help="Seconds to wait for file size to stabilise before processing.",
    )
    p.add_argument(
        "--user",
        default="",
        help="Operator name written to ingest.log (defaults to OS user).",
    )
    p.add_argument(
        "--database-url",
        default=None,
        help="Override PRECIS_DATABASE_URL.",
    )
    p.add_argument(
        "--subprocess-batch-size",
        type=int,
        default=0,
        help=(
            "If positive, run startup backfill in subprocesses of N PDFs "
            "each — each subprocess exits and reclaims accumulated Marker "
            "memory before the next batch. Default 0 (in-process). "
            "Suggested value: 1 for repeatable leak-isolated ingest."
        ),
    )
    p.add_argument(
        "--subprocess-concurrency",
        type=int,
        default=1,
        help=(
            "Number of parallel subprocess shards during backfill. "
            "Candidates are partitioned round-robin by index; each shard "
            "runs its own subprocess sequence on a dedicated thread. "
            "K * (Marker resident ~3 GB + per-PDF leak) must fit under "
            "the container memory cap. K * 9 cores ≤ host nproc for "
            "Marker to stay CPU-saturated. Default 1 (serial)."
        ),
    )
    p.add_argument(
        "--marker-timeout-s",
        type=float,
        default=900.0,
        help=(
            "Kill and fall back to fitz if a single live Marker extraction "
            "(new-file / moved-file event) runs longer than this many "
            "seconds — a wedged torch forward pass never returns control "
            "to the interpreter, so only killing the OS process can "
            "interrupt it (P2-3). Runs Marker in a spawned child process "
            "when positive. 0 disables the guard (in-process, unguarded — "
            "pre-P2-3 behavior). Default 900. Batch-subprocess backfill "
            "(--subprocess-batch-size) bounds the whole batch's wall clock "
            "instead of guarding each PDF individually."
        ),
    )


def add_batch_parser(sub: argparse._SubParsersAction) -> None:
    """Hidden internal subcommand: process a list of PDFs and exit.

    Spawned by :func:`_PdfHandler.backfill` when
    ``--subprocess-batch-size`` is positive. Not user-facing — the
    surface area is unstable on purpose so we can adjust the
    parent/child contract without a CHANGELOG churn.
    """
    p = sub.add_parser(
        "_watch_batch_ingest",
        help=argparse.SUPPRESS,
        description=(
            "Internal: ingest a batch of PDFs into the v2 schema and "
            "exit. Memory leaks accumulated inside Marker / surya are "
            "reclaimed at process exit. "
        ),
    )
    p.add_argument("pdfs", nargs="+", type=Path)
    p.add_argument("--watch-dir", type=Path, required=True)
    p.add_argument("--corpus-dir", type=Path, required=True)
    p.add_argument("--corpus-pres-dir", type=Path, required=True)
    p.add_argument("--errors-dir", type=Path, required=True)
    p.add_argument("--duplicates-dir", type=Path, required=True)
    p.add_argument("--debounce", type=float, default=DEFAULT_DEBOUNCE)
    p.add_argument("--user", default="")
    p.add_argument("--database-url", default=None)


def run_batch(args: argparse.Namespace) -> None:
    """Top-level handler for ``precis _watch_batch_ingest``."""
    dsn = resolve_dsn(args.database_url)
    from precis.store.migrate import check_schema_at_startup

    check_schema_at_startup(dsn)
    store = Store.connect(dsn)
    log.info(
        "precis _watch_batch_ingest: processing %d PDF(s) in this subprocess",
        len(args.pdfs),
    )
    try:
        for pdf in args.pdfs:
            try:
                process_pdf(
                    pdf,
                    store=store,
                    watch_dir=args.watch_dir,
                    corpus_dir=args.corpus_dir,
                    corpus_pres_dir=args.corpus_pres_dir,
                    errors_dir=args.errors_dir,
                    duplicates_dir=args.duplicates_dir,
                    debounce=args.debounce,
                    user=args.user or getpass.getuser(),
                )
            except Exception:
                log.exception("batch ingest: process_pdf failed for %s", pdf)
    finally:
        store.close()


def run(args: argparse.Namespace) -> None:
    """Top-level handler for ``precis ingest --watch``."""
    dsn = resolve_dsn(args.database_url)
    # Startup schema gate — long-running watcher; refuse (or self-heal
    # under PRECIS_AUTO_MIGRATE) when the packaged migrations are ahead.
    from precis.store.migrate import check_schema_at_startup

    check_schema_at_startup(dsn)
    corpus_dir = args.corpus_dir or (Path.home() / "work" / "corpus")
    corpus_pres_dir = args.corpus_pres_dir
    user = args.user or getpass.getuser()

    store = Store.connect(dsn)
    try:
        watch(
            watch_dir=args.watch_dir,
            corpus_dir=corpus_dir,
            corpus_pres_dir=corpus_pres_dir,
            store=store,
            backfill=not args.no_backfill,
            recursive=not args.no_recursive,
            use_polling=args.polling,
            debounce=args.debounce,
            user=user,
            subprocess_batch_size=args.subprocess_batch_size,
            subprocess_concurrency=args.subprocess_concurrency,
            database_url=args.database_url,
            marker_timeout_s=args.marker_timeout_s,
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Public watch() — used by both the CLI and (eventually) tests.
# ---------------------------------------------------------------------------


def watch(
    watch_dir: Path,
    *,
    corpus_dir: Path,
    store: Store,
    corpus_pres_dir: Path | None = None,
    backfill: bool = True,
    recursive: bool = True,
    use_polling: bool = False,
    debounce: float = DEFAULT_DEBOUNCE,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    user: str = "",
    subprocess_batch_size: int = 0,
    subprocess_concurrency: int = 1,
    database_url: str | None = None,
    marker_timeout_s: float = 900.0,
) -> None:
    """Run the watcher in the calling process; blocks until
    SIGINT/SIGTERM. Each PDF is processed exactly once —
    ``_processing_lock`` in the handler coalesces duplicate FS events
    for the same path.

    ``subprocess_batch_size > 0`` switches the startup backfill to spawn
    ``precis _watch_batch_ingest`` subprocesses of N PDFs each, bounding
    Marker/surya memory leaks per batch instead of accumulating in the
    long-running watcher. ``database_url`` is plumbed to the subprocess
    as ``--database-url`` so the child opens a fresh Store without
    relying on env-var inheritance.

    ``corpus_pres_dir`` is where ingested slide decks land (default:
    ``corpus_pres`` sibling of ``corpus_dir``) — kept separate so
    ``ls corpus_pres/`` stays useful as the paper corpus grows.

    ``marker_timeout_s`` (P2-3) guards every PDF this process runs
    Marker on *directly* (live watchdog events, and startup backfill
    when ``subprocess_batch_size`` is 0) by running Marker in a spawned,
    killable child; ``0`` disables the guard. When
    ``subprocess_batch_size > 0``, PDFs inside a batch child stay
    unguarded (re-paying Marker's ~15s model load per PDF would defeat
    batching) — instead the *parent* bounds each batch subprocess's
    wall clock to ``len(batch) * marker_timeout_s`` and kills+continues
    on expiry.
    """
    watch_dir = Path(watch_dir).resolve()
    corpus_dir = Path(corpus_dir).resolve()
    if corpus_pres_dir is None:
        corpus_pres_dir = corpus_dir.parent / "corpus_pres"
    corpus_pres_dir = Path(corpus_pres_dir).resolve()
    if not watch_dir.is_dir():
        raise FileNotFoundError(f"Watch directory not found: {watch_dir}")

    errors_dir = watch_dir / "errors"
    duplicates_dir = errors_dir / "duplicates"
    errors_dir.mkdir(exist_ok=True)
    duplicates_dir.mkdir(exist_ok=True)
    # ``errors/superseded/`` holds the corpus occupant an attach-only drop
    # displaced (gr519746) — moved aside, never deleted.
    (errors_dir / "superseded").mkdir(exist_ok=True)
    corpus_dir.mkdir(parents=True, exist_ok=True)
    corpus_pres_dir.mkdir(parents=True, exist_ok=True)

    user = user or getpass.getuser()

    log.info(
        "precis ingest starting: watch=%s corpus=%s corpus_pres=%s recursive=%s",
        watch_dir,
        corpus_dir,
        corpus_pres_dir,
        recursive,
    )

    handler = _PdfHandler(
        watch_dir=watch_dir,
        corpus_dir=corpus_dir,
        corpus_pres_dir=corpus_pres_dir,
        errors_dir=errors_dir,
        duplicates_dir=duplicates_dir,
        store=store,
        debounce=debounce,
        user=user,
        subprocess_batch_size=subprocess_batch_size,
        subprocess_concurrency=subprocess_concurrency,
        database_url=database_url,
        marker_timeout_s=marker_timeout_s,
    )

    observer_cls = PollingObserver if use_polling else Observer
    observer: Any = observer_cls(timeout=poll_interval)
    observer.schedule(handler, str(watch_dir), recursive=recursive)
    observer.start()

    stop = Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        log.info("precis ingest: received signal %d, shutting down", signum)
        stop.set()
        # gr171254: force-reap any in-flight batch subprocess group NOW,
        # rather than passively waiting for its natural completion (which
        # `stop.set()` alone does nothing to speed up — the backfill/shard
        # loop only checks `stop` BETWEEN batches). Bounds shutdown to the
        # grace window even under a launchd/systemd deploy bounce whose own
        # kill-grace would otherwise elapse first and SIGKILL this process
        # (leaving the batch's detached surya grandchild orphaned).
        reap_tracked_process_groups()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        if backfill:
            handler.backfill()
        while not stop.wait(timeout=1.0):
            pass
    finally:
        observer.stop()
        observer.join()
        log.info("precis ingest: stopped")


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


class _PdfHandler(FileSystemEventHandler):
    """watchdog handler that coalesces duplicate FS events and routes
    each PDF through :func:`process_pdf` exactly once."""

    def __init__(
        self,
        *,
        watch_dir: Path,
        corpus_dir: Path,
        corpus_pres_dir: Path,
        errors_dir: Path,
        duplicates_dir: Path,
        store: Store,
        debounce: float,
        user: str,
        subprocess_batch_size: int = 0,
        subprocess_concurrency: int = 1,
        database_url: str | None = None,
        marker_timeout_s: float = 900.0,
    ) -> None:
        super().__init__()
        self.watch_dir = watch_dir
        self.corpus_dir = corpus_dir
        self.corpus_pres_dir = corpus_pres_dir
        self.errors_dir = errors_dir
        self.duplicates_dir = duplicates_dir
        self.store = store
        self.debounce = debounce
        self.user = user
        self.subprocess_batch_size = subprocess_batch_size
        self.subprocess_concurrency = max(1, subprocess_concurrency)
        self.database_url = database_url
        self.marker_timeout_s = marker_timeout_s
        self._processing_lock = Lock()
        self._inflight: set[Path] = set()

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        if not _is_ingestable(path):
            return
        if _should_skip(path, self.watch_dir):
            return
        self._enqueue(path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        # ``dest_path`` exists for FileMovedEvent; coerce to Path.
        dest = getattr(event, "dest_path", None)
        if not dest:
            return
        path = Path(str(dest))
        if not _is_ingestable(path):
            return
        if _should_skip(path, self.watch_dir):
            return
        self._enqueue(path)

    def backfill(self) -> None:
        """Process PDFs that were already present when the watcher
        started. Called once at startup; respects the same skip rules
        as live events.

        Files are processed **smallest-first** by byte size. Two
        reasons: (1) small files clear quickly, populating the corpus
        early so search starts working before the long tail finishes;
        (2) if a giant PDF OOMs the watcher, only the giant blocks —
        the small files behind it have already been ingested. Stat
        errors (broken symlinks, race-condition deletions) sort
        last so they fail loudly rather than aborting the whole
        backfill.
        """

        def _size_key(p: Path) -> int:
            try:
                return p.stat().st_size
            except OSError:
                # Push errors to the end without crashing the sort.
                return 2**63 - 1

        # One managed-dir-pruning, error-tolerant walk feeds both scans, so a
        # single inaccessible subtree (e.g. an NFS ``.staging`` the daemon uid
        # can't traverse) can never crash-loop the watcher — see
        # :func:`_walk_unmanaged_files`. ``_should_skip`` stays as a secondary
        # result filter (nested managed-named dirs / symlinks).
        all_files = _walk_unmanaged_files(self.watch_dir)
        candidates = sorted(
            (
                p
                for p in all_files
                if _is_pdf(p) and not _should_skip(p, self.watch_dir)
            ),
            key=_size_key,
        )

        # Markup triggers left over across a restart. Enqueued *before*
        # PDFs (below) so the markup body wins the has_body race for any
        # co-present bundle, and always through the direct path — markup
        # ingest is cheap (no Marker), so it doesn't need the subprocess
        # isolation the PDF backfill uses.
        markup_candidates = sorted(
            (
                p
                for p in all_files
                if _is_markup(p) and not _should_skip(p, self.watch_dir)
            ),
            key=_size_key,
        )
        if markup_candidates:
            log.info(
                "precis ingest: backfilling %d markup trigger(s)",
                len(markup_candidates),
            )
            for markup in markup_candidates:
                self._enqueue(markup)

        for path in all_files:
            if path.name == _TALK_READY and not _should_skip(path, self.watch_dir):
                self._enqueue(path)

        if self.subprocess_batch_size > 0:
            k = self.subprocess_concurrency
            log.info(
                "precis ingest: backfilling %d PDF(s) in %d parallel shard(s), "
                "subprocess batches of %d",
                len(candidates),
                k,
                self.subprocess_batch_size,
            )
            # Round-robin partition: candidates[i::k] for i in [0, k).
            # Each path lands in exactly one shard so no two shards
            # ever fight over the same file. Sort order (smallest-
            # first) is preserved within each shard, so each shard
            # also clears its small PDFs early.
            shards = [candidates[i::k] for i in range(k)]
            self._run_backfill_shards(shards)
            return

        for pdf in candidates:
            self._enqueue(pdf)

    def _run_backfill_shards(self, shards: list[list[Path]]) -> None:
        """Run K shards of subprocess batches in parallel.

        Each shard owns a thread that loops through its assigned PDFs,
        spawning ``precis _watch_batch_ingest`` subprocesses
        sequentially. Threads themselves only block on
        ``subprocess.run``, so the GIL doesn't matter — actual work
        happens in the child processes which run independently.

        Concurrency safety relies on three properties:

        * Each PDF path appears in exactly one shard (round-robin
          partition above), so no two subprocesses race on the same
          file move.
        * Lock files are content-hashed from absolute path, so two
          subprocesses can't collide on the same lock name.
        * DB writes use ``probe_existing`` inside the transaction
          plus ``ON CONFLICT DO NOTHING`` on ``ref_identifiers``, so
          two shards independently discovering byte-different copies
          of the same paper still produce one ref with both
          ``pdf_sha256`` rows pointing at it.
        """
        from concurrent.futures import ThreadPoolExecutor

        def _drain_shard(shard: list[Path]) -> None:
            for start in range(0, len(shard), self.subprocess_batch_size):
                batch = shard[start : start + self.subprocess_batch_size]
                _spawn_batch_subprocess(
                    batch,
                    watch_dir=self.watch_dir,
                    corpus_dir=self.corpus_dir,
                    corpus_pres_dir=self.corpus_pres_dir,
                    errors_dir=self.errors_dir,
                    duplicates_dir=self.duplicates_dir,
                    debounce=self.debounce,
                    user=self.user,
                    database_url=self.database_url,
                    marker_timeout_s=self.marker_timeout_s,
                )

        with ThreadPoolExecutor(max_workers=len(shards)) as pool:
            futures = [pool.submit(_drain_shard, s) for s in shards]
            for f in futures:
                f.result()

    def _enqueue(self, path: Path) -> None:
        # Idempotent against duplicate FS events: at most one in-flight
        # call per path, even if the editor / browser fires "created"
        # plus several "modified" while writing.
        with self._processing_lock:
            if path in self._inflight:
                return
            self._inflight.add(path)
        try:
            if path.name == _TALK_READY:
                self._ingest_talk_batch(path)
                return
            process_pdf(
                path,
                store=self.store,
                watch_dir=self.watch_dir,
                corpus_dir=self.corpus_dir,
                corpus_pres_dir=self.corpus_pres_dir,
                errors_dir=self.errors_dir,
                duplicates_dir=self.duplicates_dir,
                debounce=self.debounce,
                user=self.user,
                marker_timeout_s=self.marker_timeout_s,
            )
        finally:
            with self._processing_lock:
                self._inflight.discard(path)

    def _ingest_talk_batch(self, marker: Path) -> None:
        if not marker.is_file():
            return
        try:
            result = precis_add(
                TalkPhotosInput(photos_dir=marker.parent.resolve()),
                store=self.store,
                marker_timeout_s=self.marker_timeout_s,
            )
            if result is None:
                return
            if result.kind == "pres":
                ref = self.store.get_ref(kind="pres", id=result.ref_id)
                if ref is None:
                    return
                meta = ref.meta or {}
                if meta.get("source") == PHOTO_BATCH_SOURCE and not meta.get(
                    "slide_references_complete"
                ):
                    # Backfill can retry the harvest from the stored OCR.
                    return
            marker.unlink(missing_ok=True)
            log.info("precis ingest: talk %s → %s", marker.parent.name, result.cite_key)
        except Exception:
            log.exception("precis ingest: talk batch failed: %s", marker.parent)


#: gr162364/gr162363 regression guard: fetcher:elsevier can return a
#: clean, complete (``%PDF-``-prefixed) response that is nonetheless only
#: the entitlement-limited preview page — title, affiliations,
#: highlights, keywords, a truncated abstract, no article body — with no
#: error anywhere in the pipeline to say so. A paper this thin from a
#: payload this large is suspicious enough to flag loudly rather than
#: silently accept as a successful full-text ingest.
_ELSEVIER_FETCH_SOURCE = "fetcher:elsevier"
#: gr162364's own reference incident (pa162036) landed 9 chunks from a
#: 647KB payload — a bar of 5 would let that exact recurrence straight
#: through with no alert. Set above the observed incident, not just above
#: a guessed "normal" floor.
_ELSEVIER_TRUNCATION_MIN_CHUNKS = 15
_ELSEVIER_TRUNCATION_MIN_PAYLOAD_BYTES = 100_000
#: gr465468 — both stuck refs (463425, 464484) were genuine 1- and 2-page
#: entitlement-preview PDFs (``pdfs.page_count``), chunked correctly; no
#: parser defect. At or below this many pages the thin chunk count is the
#: preview itself, not an extraction failure.
_ELSEVIER_PREVIEW_MAX_PAGES = 2


def _pdf_page_count(pdf: Path) -> int | None:
    """Page count of ``pdf``, or ``None`` when it can't be read."""
    try:
        import fitz  # PyMuPDF; a paper-extra, imported lazily like elsewhere.

        with fitz.open(pdf) as doc:
            return int(doc.page_count)
    except Exception:
        return None


def _stamp_source_url(
    sidecar: FetchSidecar | None, result: IngestResult, *, store: Store
) -> None:
    """Persist an agent-supplied download's URL as ``meta.source_url``
    (gr478881: where the folded paper's body came from). Best-effort."""
    if sidecar is None or not sidecar.url or sidecar.role == "supplement":
        return
    if result.kind != "paper" or sidecar.source != "agent_url":
        return
    try:
        store.update_ref(result.ref_id, meta_patch={"source_url": sidecar.url})
    except Exception:  # provenance only; never fail the ingest
        log.warning("precis ingest: could not stamp source_url on %s", result.ref_id)


def _check_elsevier_truncation(
    pdf: Path,
    sidecar: FetchSidecar | None,
    result: IngestResult,
    *,
    store: Store,
) -> None:
    """Flag a paper that looks like a silently-truncated Elsevier fetch.

    Only fires for a fresh insert (``inserted=True``) whose sidecar
    names ``fetcher:elsevier`` as the source (the PDF-view leg in
    :mod:`precis.workers.fetch_oa` — the one implicated in gr162364).
    Compares the *downloaded* file's size (still on disk at this point,
    before :func:`_handle_success` moves it) against the paper's
    resulting chunk count: a payload over 100KB that still produced
    fewer than ``_ELSEVIER_TRUNCATION_MIN_CHUNKS`` chunks (cards + body)
    is the signature of that bug class (the reference incident,
    pa162036, landed exactly 9 — the bar is set above that, not at a
    guessed "normal" floor) — raises a ``critical`` alert (``kind=
    'alert'``) and pages once per new occurrence
    (:func:`precis.alerts.notify_critical_alert`), so it surfaces even
    if nobody is tailing the worker log or browsing ``/alerts``.
    Best-effort: any failure here (missing file, alert-raise error) is
    swallowed — this is a detector, it must never fail the ingest it's
    checking.
    """
    if not result.inserted or sidecar is None:
        return
    if sidecar.source != _ELSEVIER_FETCH_SOURCE:
        return
    try:
        size_bytes = pdf.stat().st_size
    except OSError:
        return
    if size_bytes <= _ELSEVIER_TRUNCATION_MIN_PAYLOAD_BYTES:
        return
    if result.chunks_written >= _ELSEVIER_TRUNCATION_MIN_CHUNKS:
        return
    log.error(
        "precis ingest: fetcher:elsevier ref_id=%s produced only %d chunks "
        "from a %d-byte payload — looks like a truncated/preview-only "
        "fetch (gr162364); flagging.",
        result.ref_id,
        result.chunks_written,
        size_bytes,
    )
    pages = _pdf_page_count(pdf)
    title = f"Elsevier fetch under-chunked (ref_id={result.ref_id})"
    if pages is not None and pages <= _ELSEVIER_PREVIEW_MAX_PAGES:
        verdict = (
            f"The PDF has {pages} page(s): an entitlement-limited preview, "
            "not a chunker defect. Re-fetch for the full article "
            "(docs/runbooks/elsevier-preview-pdf-remediation.md)."
        )
    elif pages is not None:
        verdict = (
            f"The PDF has {pages} pages, so this is NOT a one-page preview: "
            "suspect extraction (Marker/fitz) on this payload."
        )
    else:
        verdict = (
            "Page count unreadable; inspect the payload to tell a preview "
            "from an extraction defect."
        )
    detail = (
        f"fetcher:elsevier produced only {result.chunks_written} "
        f"chunks from a {size_bytes}-byte cached payload "
        f"(paper_id={result.paper_id!r}, cite_key={result.cite_key!r}"
        f"). {verdict} See gr162364/gr465468."
    )
    fingerprint = f"elsevier-truncation:{result.ref_id}"
    try:
        _ref, is_new = raise_alert(
            store,
            source=_ELSEVIER_TRUNCATION_ALERT_SOURCE,
            fingerprint=fingerprint,
            title=title,
            detail=detail,
            severity="critical",
            subject_ref_id=result.ref_id,
        )
        # Page exactly once per condition (mirrors quota_check/nursery) —
        # raise_alert alone only writes the alert ref, it does not push.
        if is_new:
            notify_critical_alert(store, title, detail, fingerprint=fingerprint)
    except Exception:  # pragma: no cover — defensive, never fail the ingest
        log.exception(
            "precis ingest: failed to raise elsevier-truncation alert for ref_id=%s",
            result.ref_id,
        )


#: gr236139 — stable (source, fingerprint) so every host's fallback
#: sighting dedups onto the *same* open alert row (raise_alert's own
#: reraise throttle, ~15 min by default) instead of minting one row per
#: PDF. A single alert whose ``seen_count`` keeps climbing is exactly the
#: "this has become a 100%-fallback regime" signal an operator needs —
#: weeks of per-PDF ``log.warning`` calls rotted unseen (the incident
#: this hardens against: surya-ocr 0.22.1's new hard llama-server
#: requirement broke every Marker invocation on the agent host for weeks and
#: ingest silently kept eating PDFs via the fitz fallback).
_MARKER_FALLBACK_ALERT_SOURCE = RULES_BY_ID[
    "ingest:marker-fallback/marker-fallback"
].rule
_MARKER_FALLBACK_ALERT_FINGERPRINT = "marker-fallback"

_ELSEVIER_TRUNCATION_ALERT_SOURCE = RULES_BY_ID[
    "watch:elsevier_truncation/elsevier-truncation:{ref_id}"
].rule


def _check_marker_fallback(pdf: Path, result: IngestResult, *, store: Store) -> None:
    """Raise a rate-limited ops alert when this ingest fell back to fitz.

    Fires whenever :func:`precis.ingest.pipeline.extract_paper` took the
    Marker → fitz fallback branch (``result.used_marker_fallback``) on a
    fresh insert. The fitz fallback itself is correct defense-in-depth
    and is left unchanged — this only makes a *standing* fallback
    regime visible instead of rotting in the Marker module's
    ``log.warning`` (marker.py has no :class:`~precis.store.Store` at
    that seam; the watcher is the nearest caller that does, mirroring
    :func:`_check_elsevier_truncation`). Best-effort: any failure here
    is swallowed — a detector must never fail the ingest it's checking.
    """
    if not result.inserted or not result.used_marker_fallback:
        return
    title = "Marker extraction falling back to fitz"
    detail = (
        f"{pdf.name} (ref_id={result.ref_id}) fell back from Marker to "
        "fitz page-level extraction. The fitz fallback is correct "
        "defense-in-depth, but a standing fallback regime silently "
        "degrades every ingest's full-text quality — see gr236139 (the "
        "surya-ocr 0.22.1 llama-server-binary incident)."
    )
    try:
        raise_alert(
            store,
            source=_MARKER_FALLBACK_ALERT_SOURCE,
            fingerprint=_MARKER_FALLBACK_ALERT_FINGERPRINT,
            title=title,
            detail=detail,
            severity="warn",
            subject_ref_id=result.ref_id,
        )
    except Exception:  # pragma: no cover — defensive, never fail the ingest
        log.exception(
            "precis ingest: failed to raise marker-fallback alert for ref_id=%s",
            result.ref_id,
        )


def _file_vanished(exc: BaseException) -> bool:
    """True when a :class:`FileNotFoundError` sits anywhere in ``exc``'s
    ``__cause__``/``__context__`` chain.

    The mid-ingest vanish on a shared inbox surfaces directly when the
    failed ``open`` propagates, but a layer in between (Marker, the
    extractor) may re-raise it inside its own exception — then only the
    chain still records the vanished file.
    """
    seen: set[int] = set()
    stack = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, FileNotFoundError):
            return True
        stack.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    return False


def process_pdf(
    pdf: Path,
    *,
    store: Store,
    watch_dir: Path,
    corpus_dir: Path,
    corpus_pres_dir: Path,
    errors_dir: Path,
    duplicates_dir: Path,
    debounce: float = DEFAULT_DEBOUNCE,
    user: str = "",
    marker_timeout_s: float | None = None,
) -> Path | None:
    """Process one PDF end-to-end. Returns the post-move path on
    success/dedup, ``None`` on error or when another host owns the
    claim for this PDF's content.

    ``marker_timeout_s`` (P2-3) forwards to :func:`precis_add` — ``None``
    (default; used by the batch-subprocess child, ``run_batch``)
    preserves the original in-process, unguarded Marker call; the live
    watchdog-event path passes its configured guard through.

    Order: (1) wait for the file to settle (size stable across
    ``debounce`` s), ``None`` if it disappears during the wait; (2)
    route by path — ``inbox/presentations/`` builds a
    :class:`PresInput`, ``inbox/books/``/``inbox/papers/``/flat-inbox
    build :class:`PdfInput` (any ``tagging/`` segment becomes a
    ``topic:<slug>`` open tag; ``books/`` also gets
    ``subtype:book``+``topic:book``); (3) call :func:`precis_add`, which
    acquires a Postgres advisory-lock claim keyed on ``pdf_sha256``
    before running Marker — if another host already holds the claim,
    returns ``None`` and leaves the file in place; (4) on
    ``inserted=True`` move to corpus (``corpus_dir``/``corpus_pres_dir``)
    — *unless* ``result.fallback_empty_body`` (gr236139: Marker→fitz
    fallback yielded 0 body chunks on a ≥1-page PDF), which routes to
    ``errors/`` instead and leaves the sidecar unconsumed; any
    ``result.used_marker_fallback`` also raises a rate-limited ops alert
    (:func:`_check_marker_fallback`); gr510690 generalises that guard:
    ANY paper-PDF ingest that leaves its ref with no body chunks
    (``result.ref_has_body is False``) routes to ``errors/`` at ERROR
    level — ``printable_only`` companions and SI files are exempt since
    they carry no body by design; (5) on ``inserted=False`` move to
    ``errors/duplicates`` — unless the corpus lacks the file
    (``status=recovered``), this call wrote the ref's first body chunks
    (``status=filled``, gr510690: a bodiless ref is fillable, not a
    duplicate), or this call promoted ``refs.pdf_sha256`` onto a
    previously sha-less ref (``status=attached``, gr519746: the new file
    takes the cite_key corpus path and the displaced occupant moves to
    ``errors/superseded/``); (6) on exception write ``.error.txt`` next to
    the PDF in ``errors/<ts>/`` and swallow — contained so the watcher
    loop survives a single bad PDF.
    """
    if not _wait_stable(pdf, debounce=debounce):
        log.warning("precis ingest: file disappeared before stable: %s", pdf)
        return None

    routing = route_pdf(pdf, watch_dir)
    # OA-fetch acquisition manifest (if any): its ``ref_id`` is the stub
    # this PDF was fetched for. Threaded into the PdfInput so ingest folds
    # into that stub deterministically instead of minting a duplicate when
    # Marker's extracted DOI is truncated/missing. Absent for manual drops
    # (``None`` → identity re-derivation, unchanged). Pres decks never carry
    # a sidecar, so the hint is paper/cfp-only.
    sidecar = read_sidecar(pdf)
    fold_ref_id = sidecar.ref_id if sidecar is not None else None
    printable_only = bool(sidecar is not None and sidecar.printable_only)
    input_: PdfInput | PresInput | MarkupInput
    if _is_markup(pdf):
        # Markup-first: chunks come from the structured source, no Marker.
        # The companion PDF (if any) is tagged ``printable_only`` in its own
        # sidecar (gr161905) — it ingests independently through the PDF
        # path but never runs Marker, so it can never become a second,
        # order-dependent body candidate; it attaches as the printable via
        # the db_writer has_body guard regardless of processing order. If
        # this markup fails to parse, ``add.py::_recover_markup_parse_failure``
        # un-marks that companion (or OCRs the already-attached copy) as
        # the deterministic fallback. Reunification is by DOI or the shared
        # sidecar fold_ref_id.
        fmt = _infer_markup_fmt(pdf, sidecar)
        if fmt is None:
            log.warning(
                "precis ingest: cannot infer markup format for %s; skipping",
                pdf.name,
            )
            return None
        as_kind = (
            routing.kind if routing.kind in ("paper", "cfp", "datasheet") else "paper"
        )
        log.info(
            "precis ingest: routing %s as markup (fmt=%s, as_kind=%s)",
            pdf.name,
            fmt,
            as_kind,
        )
        input_ = MarkupInput(
            markup_path=pdf,
            fmt=fmt,
            extra_tags=routing.extra_tags,
            as_kind=as_kind,
            fold_ref_id=fold_ref_id,
            # gr453913: arxiv_html/latex have no in-document identifier and
            # previously derived their arXiv id ONLY from source_url, which
            # this watcher never sets — so real ingest of those two formats
            # always raised MarkupParseError. The OA-fetch sidecar already
            # carries doi/arxiv/s2/cite_key in `identifiers`
            # (precis.workers.fetch_oa._run_markup_cascade writes it); thread
            # it through so extract_paper_from_markup can fall back to it.
            identifiers=sidecar.identifiers if sidecar is not None else None,
        )
    elif routing.kind == "pres":
        input_ = PresInput(pdf_path=pdf, extra_tags=routing.extra_tags)
    elif routing.kind == "cfp":
        input_ = PdfInput(
            pdf_path=pdf,
            extra_tags=routing.extra_tags,
            as_kind="cfp",
            fold_ref_id=fold_ref_id,
            printable_only=printable_only,
        )
    elif routing.kind == "datasheet":
        input_ = PdfInput(
            pdf_path=pdf,
            extra_tags=routing.extra_tags,
            as_kind="datasheet",
            fold_ref_id=fold_ref_id,
            printable_only=printable_only,
        )
    else:
        # ``role='supplement'`` sidecar (SI fetched by the si_fetch pass, or a
        # hand drop): ``ref_id`` is the PARENT, not a stub to fold into —
        # ingest mints the SI as its own linked ref (add._ingest_supplement).
        is_supplement = sidecar is not None and sidecar.role == "supplement"
        input_ = PdfInput(
            pdf_path=pdf,
            extra_tags=routing.extra_tags,
            fold_ref_id=None if is_supplement else fold_ref_id,
            printable_only=printable_only,
            supplement_of=fold_ref_id if is_supplement else None,
            supplement_info=sidecar.si if is_supplement and sidecar else None,
        )

    try:
        result = precis_add(input_, store=store, marker_timeout_s=marker_timeout_s)
    except MarkupTriggerSpent as exc:
        # Terminal markup parse failure: the ``.xml`` (or ``.tex``/``.html``)
        # trigger is unparseable and always will be. precis_add already ran
        # the companion-PDF OCR recovery, so the paper's body is handled
        # elsewhere — but the spent trigger + its sidecar must leave the inbox
        # or they pile up and get re-scanned on every backfill (the litter
        # leak). A fetched trigger (carries a sidecar) is an *expected*
        # markup→PDF fallback, retired quietly; a manual drop (no sidecar) is
        # a real "your file didn't parse" the operator should see in errors/.
        if sidecar is not None:
            retired = _retire_markup_trigger(pdf, watch_dir)
            log.info(
                "precis ingest: retired unparsed %s markup trigger %s to %s "
                "(body recovered via companion PDF)",
                exc.fmt or "markup",
                pdf.name,
                retired.parent.name,
            )
        else:
            log.warning(
                "precis ingest: manual markup drop %s failed to parse (%s); "
                "moving to errors/",
                pdf.name,
                exc,
            )
            _handle_failure(pdf, exc, errors_dir=errors_dir)
        clear_sidecar(pdf)
        return None
    except DraftExportRefused as exc:
        # gr634048: precis's own draft export, not a paper — precis_add
        # refused before any DB write. Park the file in errors/ (it
        # leaves the inbox, nothing is minted) and consume the sidecar
        # so the drop doesn't re-qualify; a routine refusal, not a
        # traceback-worthy fault.
        log.warning("precis ingest: %s — routing to errors/", exc)
        _handle_failure(pdf, exc, errors_dir=errors_dir)
        clear_sidecar(pdf)
        return None
    except OperationalError as exc:
        # Transient DB outage (server restart, network blip,
        # connection reaper). Leave the PDF in place so the next
        # backfill pass retries — moving to errors/ would require
        # manual recovery for what is almost always a self-healing
        # condition.
        log.warning(
            "precis ingest: transient DB error for %s (%s); leaving in inbox for retry",
            pdf.name,
            exc,
        )
        return None
    except Exception as exc:
        # Race on a shared inbox: another host ingested this PDF and
        # moved it between our ``_wait_stable`` success and the read
        # inside ``precis_add`` — the FileNotFoundError reaches us bare
        # or wrapped in a higher-level exception's
        # ``__cause__``/``__context__``. The other host is handling it;
        # don't synthesize an error file for a non-event. (Source-PDF
        # still present here would be a genuine bug — surface it
        # normally.)
        if _file_vanished(exc) and not pdf.exists():
            log.info(
                "precis ingest: %s vanished mid-ingest — another host owns it, skipping",
                pdf.name,
            )
            return None
        log.exception("precis ingest: ingest failed for %s", pdf.name)
        _handle_failure(pdf, exc, errors_dir=errors_dir)
        clear_sidecar(pdf)
        return None

    if result is None:
        # Claim contention: another host is processing this content
        # right now (advisory lock held in the DB). Leave the file — and
        # its sidecar — in place so the owning host folds correctly and
        # clears the manifest on its own success.
        return None

    _check_marker_fallback(pdf, result, store=store)

    if result.inserted and result.fallback_empty_body:
        # gr236139 — the fitz fallback ran and produced 0 body chunks on
        # a ≥1-page PDF (image-only/scanned, the fallback can't OCR).
        # The ref/card row is already committed (precis_add's write is
        # atomic per-call, and by this point it has already returned) —
        # but reporting *this ingest* as a success would be exactly the
        # silent data loss gr236139 hardens against: the PDF would move
        # to corpus, ingest.log would say "inserted", and — worse — the
        # one-shot OA-fetch sidecar would be consumed, so a later re-fetch
        # attempt for the same stub is permanently foreclosed even though
        # no usable body text was ever captured. Route to errors/ instead
        # and deliberately skip clear_sidecar below so the fold stays
        # retryable.
        log.error(
            "precis ingest: %s used the fitz fallback and yielded 0 body "
            "chunks (ref_id=%d) — routing to errors/ instead of "
            "reporting success; sidecar left in place for retry",
            pdf.name,
            result.ref_id,
        )
        try:
            raise RuntimeError(
                f"extraction fell back to fitz and produced 0 body chunks "
                f"for {pdf.name} (ref_id={result.ref_id}, "
                f"paper_id={result.paper_id!r}); likely an image-only/"
                "scanned PDF Marker couldn't run OCR on — see gr236139"
            )
        except RuntimeError as exc:
            _handle_failure(pdf, exc, errors_dir=errors_dir)
        return None

    _check_elsevier_truncation(pdf, sidecar, result, store=store)
    _stamp_source_url(sidecar, result, store=store)

    if (
        isinstance(input_, PdfInput)
        and not printable_only
        and input_.supplement_of is None
        and result.ref_has_body is False
    ):
        # gr510690 — the general form of the gr236139 guard above: ANY
        # paper-PDF ingest that leaves its ref with no body chunks is a
        # failure, not a success — a fresh insert whose extractor
        # returned nothing, a stub fold that still produced no body, or a
        # dedup-hit fill of a bodiless ref that yielded none again. The
        # DB rows are already committed, but the *reported* marks —
        # corpus move, "inserted"/"recovered" ingest.log line, sidecar
        # consumption — would be the same silent data loss gr236139
        # hardened against. Route to errors/ with an ERROR line; the
        # sidecar stays so a re-upload or re-fetch can retry the fold.
        # ``printable_only`` companions and SI files never carry body
        # chunks by design and are exempt.
        log.error(
            "precis ingest: %s left ref_id=%d with 0 body chunks "
            "(inserted=%s) — routing to errors/ instead of reporting "
            "success; sidecar left in place for retry",
            pdf.name,
            result.ref_id,
            result.inserted,
        )
        try:
            raise RuntimeError(
                f"ingest produced 0 body chunks for {pdf.name} "
                f"(ref_id={result.ref_id}, paper_id={result.paper_id!r}, "
                f"inserted={result.inserted}) — the ref stays bodiless "
                "(gr510690)"
            )
        except RuntimeError as exc:
            _handle_failure(pdf, exc, errors_dir=errors_dir)
        return None

    dest = _handle_success(
        pdf,
        result,
        store=store,
        corpus_dir=corpus_dir,
        corpus_pres_dir=corpus_pres_dir,
        duplicates_dir=duplicates_dir,
        user=user,
    )
    # This host moved the PDF out of the inbox; the manifest has served its
    # purpose (fold target already threaded into the ingest). Idempotent —
    # a racing loser that also reaches here just no-ops.
    clear_sidecar(pdf)
    return dest


#: Statuses whose ``dest`` is the file's new *canonical* home in the corpus
#: (as opposed to ``existed*`` re-drops parked under ``duplicates/``). Only
#: these rewrite ``pdfs.storage_path`` — see :func:`_handle_success`.
_CORPUS_PLACING_STATUSES = frozenset(
    {
        "inserted",
        "inserted_pres",
        "recovered",
        "recovered_pres",
        "filled",
        "filled_pres",
        "attached",
        "attached_pres",
        "refinement_attached",
    }
)


def _handle_success(
    pdf: Path,
    result: IngestResult,
    *,
    store: Store,
    corpus_dir: Path,
    corpus_pres_dir: Path,
    duplicates_dir: Path,
    user: str,
) -> Path:
    """Move the PDF based on ``result.inserted`` + ``result.kind``
    and append a TSV log line. Returns the post-move path.

    For ``kind='pres'`` the destination is ``corpus_pres_dir`` and
    the slug (``result.cite_key`` carries the pres slug uniformly
    across slug-addressed kinds) is the filename. Status strings
    on the log line carry a ``_pres`` suffix so operators grepping
    ingest.log can distinguish kinds without joining against the DB.

    The ingest writer recorded ``pdfs.storage_path`` as the *inbox* path
    the file arrived on; the move above relocates it into the sharded
    corpus. We rewrite ``storage_path`` to the post-move ``dest`` here so
    the authoritative path never goes stale (otherwise every resolver — the
    web reader, ``corpus_reconcile`` — falls back to the drift-prone cite_key
    convention). Only corpus-placing statuses rewrite; a duplicate re-drop
    parked under ``duplicates/`` must leave ``storage_path`` on the canonical
    copy.
    """
    is_pres = result.kind == "pres"
    if result.inserted:
        if is_pres:
            dest = _move_to_pres_corpus(
                pdf, slug=result.cite_key, corpus_pres_dir=corpus_pres_dir
            )
            status = "inserted_pres"
        else:
            dest = _move_to_corpus(pdf, cite_key=result.cite_key, corpus_dir=corpus_dir)
            status = "inserted"
        log.info(
            "precis ingest: ingested %s as %s (ref_id=%d, kind=%s)",
            pdf.name,
            result.cite_key,
            result.ref_id,
            result.kind,
        )
    else:
        # ``inserted=False`` means the *ref* already existed. Three cases:
        #
        #  (a) the corpus already holds this paper's file → a genuine
        #      duplicate re-drop; park it in errors/duplicates.
        #  (b) the ref is held but the corpus has *no* file for it →
        #      this PDF is the canonical copy that belongs in the
        #      corpus. This happens when a metadata-only stub (created
        #      by dream / chase) gets its first PDF: precis_add promotes
        #      the stub (sets pdf_sha256, writes chunks) yet still
        #      returns inserted=False because the ref pre-existed. Older
        #      builds shunted that PDF to errors/duplicates, leaving the
        #      web viewer showing "held but the file isn't where the
        #      server looked" forever. Treat it as a recovery: move it
        #      into the corpus. Re-dropping a previously-stranded file
        #      flows through here too, so the inbox is a valid recovery
        #      channel for the backlog of stranded PDFs.
        #  (c) the corpus holds a file AND this call wrote the ref's first
        #      body chunks → gr510690: a bodiless ref is fillable, not a
        #      duplicate — the dropped file is the body source and joins
        #      the corpus (``status=filled``) instead of parking under
        #      errors/duplicates while the earlier, extraction-empty copy
        #      stays canonical.
        #  (d) this call promoted ``refs.pdf_sha256`` onto a ref that held
        #      no PDF sha (``result.pdf_promoted``) while writing no body
        #      chunks — the gr519746 attach-only case: the dropped file IS
        #      the ref's new canonical printable, so it takes the cite_key
        #      corpus path and the file sitting there (an older, superseded
        #      copy — e.g. the ``drop_body``/``pdf_cleared`` survivor)
        #      moves aside to ``errors/superseded/``, never deleted.
        target_root = corpus_pres_dir if is_pres else corpus_dir
        corpus_dest = (
            _corpus_pdf_dest(result.cite_key, target_root) if result.cite_key else None
        )
        if corpus_dest is not None and not corpus_dest.exists():
            if is_pres:
                dest = _move_to_pres_corpus(
                    pdf, slug=result.cite_key, corpus_pres_dir=corpus_pres_dir
                )
            else:
                dest = _move_to_corpus(
                    pdf, cite_key=result.cite_key, corpus_dir=corpus_dir
                )
            status = "recovered_pres" if is_pres else "recovered"
            log.info(
                "precis ingest: recovered held-but-missing %s as %s "
                "(ref_id=%d existed, corpus had no file, kind=%s)",
                pdf.name,
                result.cite_key,
                result.ref_id,
                result.kind,
            )
        elif result.pdf_refinement_attached and corpus_dest is not None:
            dest = _move_to_corpus(pdf, cite_key=result.cite_key, corpus_dir=corpus_dir)
            status = "refinement_attached"
        elif result.body_chunks_written > 0 and corpus_dest is not None:
            # gr510690 — the ref already has a corpus file, but this call
            # wrote the ref's *first* body chunks: it filled a bodiless
            # ref rather than duplicating a bodied one. The dropped file
            # is the body source and belongs in the corpus alongside the
            # earlier (preview/bodiless-producing) copy —
            # ``_move_to_corpus`` timestamp-disambiguates.
            if is_pres:
                dest = _move_to_pres_corpus(
                    pdf, slug=result.cite_key, corpus_pres_dir=corpus_pres_dir
                )
            else:
                dest = _move_to_corpus(
                    pdf, cite_key=result.cite_key, corpus_dir=corpus_dir
                )
            status = "filled_pres" if is_pres else "filled"
            log.info(
                "precis ingest: filled bodiless ref with %s as %s "
                "(ref_id=%d existed with a file but 0 body chunks; "
                "+%d body chunks this ingest, kind=%s)",
                pdf.name,
                result.cite_key,
                result.ref_id,
                result.body_chunks_written,
                result.kind,
            )
        elif result.pdf_promoted and corpus_dest is not None:
            # (d) above — the corpus_dest check in the ``recovered`` branch
            # guarantees a file sits at the cite_key path here.
            superseded, superseded_sha = _move_aside_superseded(
                corpus_dest,
                cite_key=result.cite_key,
                # ``errors/superseded/``, next to ``errors/duplicates/``.
                dest_dir=duplicates_dir.parent / "superseded",
            )
            if is_pres:
                dest = _move_to_pres_corpus(
                    pdf, slug=result.cite_key, corpus_pres_dir=corpus_pres_dir
                )
            else:
                dest = _move_to_corpus(
                    pdf, cite_key=result.cite_key, corpus_dir=corpus_dir
                )
            status = "attached_pres" if is_pres else "attached"
            log.info(
                "precis ingest: attached %s as %s (ref_id=%d was sha-less; "
                "superseded prior corpus file to %s, kind=%s)",
                pdf.name,
                result.cite_key,
                result.ref_id,
                superseded,
                result.kind,
            )
            # Journal the displacement — the moved-aside file keeps its
            # bytes addressable for forensics even though no pdfs row
            # points at it anymore.
            try:
                # The old sha's pdfs row (when one exists) followed its
                # bytes — repoint it at the superseded spot so it no
                # longer names the corpus path the new file now holds.
                if superseded_sha is not None:
                    store.set_pdf_storage_path(superseded_sha, str(superseded))
                store.append_event(
                    result.ref_id,
                    source="ingest:watch",
                    event="pdf_superseded",
                    payload={
                        "superseded": superseded.name,
                        "superseded_sha256": superseded_sha,
                        "attached": dest.name,
                        "pdf_sha256": result.pdf_sha256,
                    },
                )
            except Exception:  # journalling is best-effort post-commit
                log.warning(
                    "precis ingest: could not journal pdf_superseded for ref_id=%d",
                    result.ref_id,
                )
        else:
            dest = _move_to(pdf, duplicates_dir)
            status = "existed_pres" if is_pres else "existed"
            log.info(
                "precis ingest: duplicate %s (existing ref_id=%d, cite_key=%s, kind=%s)",
                pdf.name,
                result.ref_id,
                result.cite_key,
                result.kind,
            )

    if result.pdf_sha256 and status in _CORPUS_PLACING_STATUSES:
        store.set_pdf_storage_path(result.pdf_sha256, str(dest))

    _append_ingest_log(corpus_dir, user=user, result=result, pdf=pdf, status=status)
    return dest


#: Process groups currently in flight, keyed by pgid (== the group leader's
#: pid, since every entry was spawned ``start_new_session=True``). Populated
#: by :func:`_run_in_process_group` immediately after spawn and drained in
#: its own ``finally`` — so at any instant this reflects exactly the batch
#: subprocesses (and their surya grandchildren) a signal/atexit teardown
#: still needs to reap (gr171254). Guarded by ``_inflight_lock`` — the
#: signal handler runs on the main thread but a concurrent
#: ``subprocess_concurrency`` shard's ``finally`` can be draining the same
#: dict from a worker thread at the same moment.
_inflight_pgids: set[int] = set()
_inflight_lock = Lock()


def _track_pgid(pgid: int) -> None:
    with _inflight_lock:
        _inflight_pgids.add(pgid)


def _untrack_pgid(pgid: int) -> None:
    with _inflight_lock:
        _inflight_pgids.discard(pgid)


def reap_tracked_process_groups(grace_s: float = 5.0) -> None:
    """Force-reap every currently-tracked batch process group: TERM,
    wait up to ``grace_s`` for a clean exit, then KILL any survivor.

    ``_run_in_process_group``'s own ``finally`` already ``killpg``s a
    batch (and its detached surya grandchild) once ``proc.wait()``
    returns — but only if this PARENT process lives long enough to
    reach it. A deploy bounce (launchd/systemd ``bootout``/``stop``)
    sends SIGTERM then escalates to SIGKILL after its own grace window,
    which this process can't catch or clean up after — if a batch
    (Marker OCR, potentially minutes) is still in flight, the
    tracked-but-not-yet-reaped pgid (incl. any detached surya server) is
    orphaned, reparented to init, and leaks for good (gr171254). Calling
    this EAGERLY from the SIGTERM/SIGINT handler (not waiting for the
    natural ``proc.wait()``) bounds shutdown to ``grace_s`` regardless of
    the in-flight batch's length, so every tracked child dies with the
    process well inside a typical deploy's kill-grace window. Also
    registered via ``atexit`` as a belt-and-suspenders sweep for any
    exit path that skips the signal handler.
    """
    with _inflight_lock:
        pgids = list(_inflight_pgids)
    if not pgids:
        return
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            log.debug("precis ingest: teardown SIGTERM killpg(%d) denied", pgid)
    deadline = time.monotonic() + grace_s
    remaining = set(pgids)
    while remaining and time.monotonic() < deadline:
        for pgid in list(remaining):
            try:
                os.killpg(pgid, 0)  # probe: raises if the whole group is gone
            except ProcessLookupError:
                remaining.discard(pgid)
            except PermissionError:
                remaining.discard(pgid)
        if remaining:
            time.sleep(0.1)
    for pgid in remaining:
        try:
            os.killpg(pgid, signal.SIGKILL)
            log.warning(
                "precis ingest: teardown KILLed process group %d after %.1fs grace",
                pgid,
                grace_s,
            )
        except ProcessLookupError:
            pass
        except PermissionError:
            log.debug("precis ingest: teardown SIGKILL killpg(%d) denied", pgid)


atexit.register(reap_tracked_process_groups)


def _run_in_process_group(
    cmd: list[str], env: dict[str, str], *, timeout_s: float | None = None
) -> int | None:
    """Spawn *cmd* in its own session/process group and reap the whole
    group on every exit path, returning the child's exit code, or
    ``None`` if ``timeout_s`` elapsed and the group was killed instead
    of exiting naturally (P2-3 batch-level wall-clock guard).

    marker-pdf 2.0 runs ``surya`` as a *detached* inference server; if
    this batch subprocess is OOM-killed, that server reparents to init
    and keeps holding ~19 GB of unified memory — an unbounded leak that
    thrash-locks the host (root-caused on a GB10 GPU node: global kernel OOM +
    NVRM GPU-memory exhaustion). ``start_new_session=True`` makes *cmd*
    (and any grandchildren, including a detached surya) a new
    session/group leader, so the group id equals its pid — a ``killpg``
    on that id always reaps the whole tree on every exit path. The pgid
    is also TRACKED (gr171254) for the wait's duration, so a
    SIGTERM/atexit teardown firing mid-``proc.wait()`` can reap it
    eagerly instead of relying on a ``finally`` that may never run
    (:func:`reap_tracked_process_groups`).

    ``timeout_s=None`` (default) blocks forever — a wedged Marker/torch
    call inside the batch child can't be interrupted any other way
    (P2-3); PDF metadata write-back's lock-file recovery handles the PDF
    in flight when this fires.
    """
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    pgid = proc.pid  # stable identifier for the group even after the leader dies
    _track_pgid(pgid)
    timed_out = False
    try:
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # empty group = clean exit, nothing leaked (the happy path)
        except PermissionError:
            log.debug("precis ingest: killpg(%d) denied permission", pgid)
        if timed_out:
            # killpg killed the OS processes, but the Popen still needs a
            # wait() to reap the leader's exit status — otherwise every
            # timed-out batch leaves a defunct PID parked on
            # subprocess._active until some later Popen() sweeps it.
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover — D-state
                log.warning("precis ingest: killed batch %d not reaped", pgid)
        _untrack_pgid(pgid)
    return None if timed_out else proc.returncode


def _spawn_batch_subprocess(
    pdfs: list[Path],
    *,
    watch_dir: Path,
    corpus_dir: Path,
    corpus_pres_dir: Path,
    errors_dir: Path,
    duplicates_dir: Path,
    debounce: float,
    user: str,
    database_url: str | None,
    marker_timeout_s: float | None = None,
) -> None:
    """Run ``precis _watch_batch_ingest`` in a child process for one
    batch of PDFs, wait for it to finish, return.

    Sequential, not concurrent — we want the OS to fully reclaim the
    subprocess's heap before the next batch starts, which is the whole
    point. Parallelism here would defeat the leak isolation. If the
    child OOMs the kernel SIGKILLs *just the child*; the parent keeps
    running. Any per-PDF advisory-lock claims held by the dead child
    auto-release when the Postgres session closes — no filesystem
    recovery sweep needed.

    ``marker_timeout_s`` (P2-3), when positive, bounds this *whole
    batch's* wall clock to ``len(pdfs) * marker_timeout_s`` rather than
    guarding each PDF inside the child individually — a per-PDF
    subprocess inside the batch child would re-pay Marker's ~15s model
    load per file, exactly what marker-leak mitigation's batching exists to avoid.
    On expiry the batch's process group is killed and this returns;
    PDF metadata write-back's lock-file recovery handles the PDF that was in flight.
    """
    if not pdfs:
        return
    cmd: list[str] = [
        sys.executable,
        "-m",
        "precis",
        "_watch_batch_ingest",
        "--watch-dir",
        str(watch_dir),
        "--corpus-dir",
        str(corpus_dir),
        "--corpus-pres-dir",
        str(corpus_pres_dir),
        "--errors-dir",
        str(errors_dir),
        "--duplicates-dir",
        str(duplicates_dir),
        "--debounce",
        str(debounce),
    ]
    if user:
        cmd += ["--user", user]
    cmd += [str(p) for p in pdfs]

    # Pass the DSN through the environment instead of argv so it
    # doesn't surface in /proc/<pid>/cmdline for the lifetime of the
    # subprocess. The child resolves it via ``resolve_dsn(None)`` →
    # ``cfg.database_url`` → ``PRECIS_DATABASE_URL``.
    env = os.environ.copy()
    if database_url:
        env["PRECIS_DATABASE_URL"] = database_url

    batch_timeout_s: float | None = None
    if marker_timeout_s and marker_timeout_s > 0:
        batch_timeout_s = len(pdfs) * marker_timeout_s

    log.info("precis ingest: spawning batch subprocess for %d PDF(s)", len(pdfs))
    returncode = _run_in_process_group(cmd, env, timeout_s=batch_timeout_s)
    if returncode is None:
        # batch_timeout_s is guaranteed non-None here: _run_in_process_group
        # only returns None when a timeout fired, which requires timeout_s
        # (== batch_timeout_s) to have been set in the first place.
        log.warning(
            "precis ingest: batch subprocess for %d PDF(s) exceeded its "
            "%.0fs wall-clock budget (marker-timeout-s=%.0f x batch size) "
            "and was killed; the in-flight PDF's lock file is recovered "
            "per PDF metadata write-back, remaining PDFs retried on the next backfill",
            len(pdfs),
            batch_timeout_s or 0.0,
            marker_timeout_s or 0.0,
        )
    elif returncode != 0:
        log.warning(
            "precis ingest: batch subprocess exited with code %d "
            "(advisory-lock claim auto-released; the next watcher run "
            "will retry any unmoved files)",
            returncode,
        )


def _handle_failure(
    pdf: Path,
    exc: Exception,
    *,
    errors_dir: Path,
) -> None:
    """Move the failed PDF into ``errors/<ts>/`` and write a sibling
    ``.error.txt``. Returns ``None`` (the caller's contract for the
    error path)."""
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    bucket = errors_dir / ts
    bucket.mkdir(parents=True, exist_ok=True)
    moved = _move_to(pdf, bucket)
    _write_error(bucket, moved, exc)
    return None


# ---------------------------------------------------------------------------
# Filesystem helpers (kept module-level so tests can exercise them
# without spinning up a watchdog observer).
# ---------------------------------------------------------------------------


def _is_pdf(path: Path) -> bool:
    """True iff the path's suffix is ``.pdf`` (case-insensitive)."""
    return path.suffix.lower() == ".pdf"


#: Markup trigger extensions (single-suffix) and the tarball suffixes we
#: treat as LaTeX e-print bundles. See `gr690306`.
_MARKUP_SUFFIXES: frozenset[str] = frozenset({".xml", ".tex", ".ltx", ".html", ".htm"})
_MARKUP_TARBALL_SUFFIXES: tuple[str, ...] = (".tar.gz", ".tgz", ".tar")


def _is_markup(path: Path) -> bool:
    """True iff ``path`` is a structured-markup trigger (XML/HTML/TeX/tarball)."""
    name = path.name.lower()
    if name.endswith(SIDECAR_SUFFIX):
        return False
    if name.endswith(_MARKUP_TARBALL_SUFFIXES):
        return True
    return path.suffix.lower() in _MARKUP_SUFFIXES


def _is_ingestable(path: Path) -> bool:
    """True iff the watcher should treat ``path`` as an ingest trigger.

    Recognizes PDFs, markup files and talk batch markers. The route
    guard checks where the trigger was published.
    """
    if path.name.endswith(SIDECAR_SUFFIX):
        return False
    return path.name == _TALK_READY or _is_pdf(path) or _is_markup(path)


def _infer_markup_fmt(path: Path, sidecar: Any | None) -> str | None:
    """Resolve the markup format for a trigger file.

    The sidecar's ``source_format`` is authoritative (the fetcher knows
    exactly which API served the bytes); manual drops fall back to an
    extension heuristic. Returns ``None`` when the format can't be
    determined (caller logs + skips).
    """
    from precis.ingest.markup import MARKUP_FORMATS, sniff_xml_format

    if sidecar is not None:
        fmt = getattr(sidecar, "source_format", "pdf")
        if fmt in MARKUP_FORMATS:
            return str(fmt)
    name = path.name.lower()
    if name.endswith(_MARKUP_TARBALL_SUFFIXES) or name.endswith((".tex", ".ltx")):
        return "latex"
    if name.endswith((".html", ".htm")):
        return "arxiv_html"
    if name.endswith(".xml"):
        # A hand-dropped .xml has no authoritative sidecar; sniff the root so an
        # Elsevier full-text XML isn't force-parsed by the JATS profile.
        try:
            sniffed = sniff_xml_format(path.read_bytes())
        except OSError:
            sniffed = None
        return sniffed or "jats"
    return None


def _should_skip(path: Path, watch_dir: Path) -> bool:
    """Exclude managed directories and admit only ready markers from talk batches.

    Backfill and live events both use this guard. The talk-photo subtree
    admits ``talk-photos/<talk>/.ready`` after the batch is complete and
    keeps its assembled PDF out of the regular PDF path.
    """
    try:
        rel = path.resolve().relative_to(watch_dir.resolve())
    except ValueError:
        return True  # outside the watch dir
    parts = rel.parts
    if path.name == _TALK_READY:
        return (
            len(parts) != 3 or parts[0] != _TALK_PHOTO_DIR or parts[-1] != _TALK_READY
        )
    return bool(parts) and parts[0] in _MANAGED_DIRS | {_TALK_PHOTO_DIR}


def _walk_unmanaged_files(watch_dir: Path) -> list[Path]:
    """Return every regular file under ``watch_dir``, **pruning** the
    ``_MANAGED_DIRS`` subtrees (``errors``/``completed``/``.staging``/
    ``.uploads``) at the directory level so the walk never descends
    into them.

    This replaces ``Path.rglob`` in :meth:`_PdfHandler.backfill`, which walked
    the *entire* tree — ``_should_skip`` filters the *results* but cannot stop
    ``rglob`` from descending. Two failure modes that used to crash-loop the
    whole watcher on startup are closed here:

    * ``.staging`` on the shared NFS inbox is the fetcher's not-yet-published
      staging area (gr170349) and is routinely owned by a *different* uid; a
      daemon that couldn't traverse it got ``PermissionError`` from ``rglob``
      and the daemon exited, launchd re-spawned it, and it looped (a real
      incident: Errno 1 on the inbox, ~16k restarts over ~6 days). Pruning
      managed dirs means the descent — and the error — never happens.
    * Any *other* unreadable subtree (broken mount, a raced deletion) is now
      tolerated via ``os.walk``'s ``onerror`` hook: logged and skipped, never
      fatal to the backfill.
    """
    out: list[Path] = []

    def _onerror(exc: OSError) -> None:
        log.warning("precis ingest: backfill skipping unreadable path (%s)", exc)

    for dirpath, dirnames, filenames in os.walk(watch_dir, onerror=_onerror):
        if Path(dirpath) == watch_dir:
            # Managed dirs are direct children of the watch dir — prune them
            # here so os.walk never recurses into them.
            dirnames[:] = [d for d in dirnames if d not in _MANAGED_DIRS]
        for name in filenames:
            out.append(Path(dirpath) / name)
    return out


# ---------------------------------------------------------------------------
# Path → ingest input routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Routing:
    """How to ingest a PDF based on its position in the inbox tree.

    * ``kind`` — ``"paper"``, ``"pres"``, ``"cfp"``, or ``"datasheet"``.
      Determines which ``precis_add`` input variant the watcher builds
      (``cfp``/``datasheet`` are a :class:`PdfInput` with the matching
      ``as_kind``) and which corpus directory the file moves to on success
      (paper corpus for everything but ``pres``).
    * ``extra_tags`` — open tags to apply post-commit. Always
      contains the ``books/`` sentinel tags when relevant, plus
      one ``topic:<slug>`` per component after a ``tagging/``
      segment.
    """

    kind: str
    extra_tags: tuple[str, ...]


def route_pdf(pdf: Path, watch_dir: Path) -> _Routing:
    """Decide kind + extra tags from a PDF's position under ``watch_dir``.

    Layout convention: ``inbox/papers/...``→:class:`PdfInput`;
    ``inbox/books/...``→:class:`PdfInput`+``subtype:book``+``topic:book``;
    ``inbox/cfp/...``→:class:`PdfInput` with ``as_kind="cfp"`` (same
    Marker→chunks pipeline as a paper, stamped spec-role ``cfp``);
    ``inbox/datasheets/...``→:class:`PdfInput` with
    ``as_kind="datasheet"`` (evidence-role, read at
    ``/datasheets/<slug>``); ``inbox/presentations/...``→:class:`PresInput`
    (one chunk per slide, ``subtype:slides``); anywhere under a
    ``tagging/`` segment, each remaining path component becomes a
    ``topic:<kebab-slug>`` open tag; files flat in ``inbox/`` (no kind
    dir, or unrecognized first segment) fall back to :class:`PdfInput`.

    Computed purely from the path — no FS reads, no DB hits — so it's
    cheap from both the live event handler and the subprocess batch path.
    """
    try:
        rel = pdf.resolve().relative_to(watch_dir.resolve())
    except ValueError:
        # Outside the watch dir entirely (shouldn't happen in
        # production but defensive for tests). Treat as paper.
        return _Routing(kind="paper", extra_tags=())

    parts = list(rel.parts[:-1])  # drop the filename itself
    extra_tags: list[str] = []
    kind = "paper"

    if parts and parts[0] in _KIND_DIRS:
        first = parts.pop(0)
        if first == "presentations":
            kind = "pres"
        elif first == "cfp":
            # Call-for-proposal / requirements doc → spec-role ``cfp``
            # kind via the same Marker pipeline (see ingest/add.py).
            kind = "cfp"
        elif first == "datasheets":
            # Component datasheet → evidence-role ``datasheet`` kind via
            # the same Marker pipeline (PdfInput as_kind="datasheet").
            kind = "datasheet"
        elif first == "books":
            extra_tags.extend(["subtype:book", "topic:book"])

    if _TAGGING_SENTINEL in parts:
        idx = parts.index(_TAGGING_SENTINEL)
        for seg in parts[idx + 1 :]:
            slug = kebab_slug(seg)
            if slug:
                extra_tags.append(f"topic:{slug}")

    return _Routing(kind=kind, extra_tags=tuple(extra_tags))


def _wait_stable(path: Path, *, debounce: float) -> bool:
    """Wait until the file's size is stable across two consecutive
    polls. Returns ``False`` if the file disappears during the wait.

    NFS retry: a single ``path.exists()`` miss on a network mount can
    be a stale negative attribute cache, especially right after the
    parent watcher just read the directory at high frequency. Sleep
    briefly and re-check before declaring the file gone — saves the
    "disappeared before stable" false-negative storm when running
    backfill over an NFS inbox.
    """
    prev_size = -1
    while True:
        if not path.exists():
            time.sleep(0.5)
            if not path.exists():
                return False
        size = path.stat().st_size
        if size == prev_size and size > 0:
            return True
        prev_size = size
        time.sleep(debounce)


def _move_to(src: Path, dest_dir: Path) -> Path:
    """Move ``src`` into ``dest_dir``. On filename conflict, append a
    UTC timestamp before the suffix so the original isn't clobbered.
    Returns the post-move path; or the destination it would have
    taken if ``src`` was already moved (race on a shared SMB inbox
    where two hosts both see the same file)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        dest = dest_dir / f"{src.stem}_{ts}{src.suffix}"
    try:
        shutil.move(str(src), str(dest))
    except FileNotFoundError:
        # Race: another host moved ``src`` between our check and our
        # move. That's exactly the multi-host case we're meant to
        # tolerate — the other host is handling the file, just
        # report the would-be destination.
        log.info("precis ingest: %s already moved by another host", src.name)
    return dest


#: Where a spent (unparseable) markup trigger is retired to. Under
#: ``completed/`` — a ``_MANAGED_DIRS`` member, so ``_should_skip`` keeps
#: both backfill and live events from ever re-enqueuing it.
_MARKUP_UNPARSED_SUBDIR = ("completed", "markup-unparsed")


def _retire_markup_trigger(pdf: Path, watch_dir: Path) -> Path:
    """Move a spent markup trigger out of the live inbox into
    ``<watch_dir>/completed/markup-unparsed/``.

    The trigger parsed-failed terminally (see
    :class:`~precis.ingest.add.MarkupTriggerSpent`); its paper, if any, was
    recovered from the companion PDF. Parking it in a managed subdir (skipped
    by :func:`_should_skip`) stops the every-backfill re-scan while keeping
    the file for forensics rather than deleting it. Returns the post-move
    path; tolerates a concurrent multi-host move like :func:`_move_to`."""
    return _move_to(pdf, watch_dir.joinpath(*_MARKUP_UNPARSED_SUBDIR))


def _move_aside_superseded(
    old: Path, *, cite_key: str, dest_dir: Path
) -> tuple[Path, str | None]:
    """Park the displaced corpus occupant under ``errors/superseded/`` as
    ``<cite_key>-<sha8|mtime>.pdf`` — moved, never deleted (gr519746).

    The tag is the old file's own content sha8 when its bytes still read
    (the name stays meaningfully tied to the superseded copy), else its
    mtime — matching the "old sha8 or mtime" ruling for the web-upload
    attach lane. A same-name collision (the same bytes superseded twice)
    timestamp-disambiguates like :func:`_move_to`. Tolerates the
    multi-host vanish race the same way: logs and reports the would-be
    destination. Returns ``(dest, old_sha256)`` — the full content sha
    when the old bytes read, else ``None`` (mtime tag path), so the
    caller can repoint the old sha's ``pdfs.storage_path`` at the
    superseded spot it now actually lives."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    old_sha: str | None = None
    try:
        old_sha = hashlib.sha256(old.read_bytes()).hexdigest()
        tag = old_sha[:8]
    except OSError:
        try:
            stamp = old.stat().st_mtime
        except OSError:
            stamp = time.time()
        tag = datetime.fromtimestamp(stamp, UTC).strftime("%Y%m%d%H%M%S")
    dest = dest_dir / f"{cite_key}-{tag}.pdf"
    if dest.exists():
        ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        dest = dest_dir / f"{cite_key}-{tag}_{ts}.pdf"
    try:
        shutil.move(str(old), str(dest))
    except FileNotFoundError:
        log.info(
            "precis ingest: superseded %s already moved by another host",
            old.name,
        )
    return dest, old_sha


def _move_to_pres_corpus(pdf: Path, *, slug: str, corpus_pres_dir: Path) -> Path:
    """Move a slide deck PDF into ``<corpus_pres_dir>/<letter>/<slug>.pdf``.

    Mirrors :func:`_move_to_corpus` but uses the pres slug (already
    suffix-resolved by :func:`write_pres`) instead of a cite_key.
    A separate corpus root keeps the ``ls corpus_pres/m/`` listing
    useful — pres slugs are time-prefixed and look distinct from
    author-year paper cite_keys.
    """
    letter = slug[0].lower() if slug and slug[0].isalnum() else "_"
    bucket = corpus_pres_dir / letter
    bucket.mkdir(parents=True, exist_ok=True)
    dest = bucket / f"{slug}{pdf.suffix.lower()}"
    if dest.exists() and dest.resolve() != pdf.resolve():
        ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        dest = bucket / f"{slug}_{ts}{pdf.suffix.lower()}"
    try:
        shutil.move(str(pdf), str(dest))
    except FileNotFoundError:
        log.info(
            "precis ingest: %s already moved by another host (pres slug=%s)",
            pdf.name,
            slug,
        )
    return dest


#: Canonical on-disk PDF path — the one definition lives in
#: :mod:`precis.corpus_layout`; re-exported here under the historical name
#: (used by :func:`_move_to_corpus` and the held-but-missing recovery
#: branch in :func:`_handle_success`).
_corpus_pdf_dest = corpus_pdf_dest


def _move_to_corpus(pdf: Path, *, cite_key: str, corpus_dir: Path) -> Path:
    """Move ``pdf`` to ``<corpus_dir>/<letter>/<cite_key>.pdf``. The
    letter shard is the lower-case first character of ``cite_key``,
    or ``_`` if it isn't ASCII alphanumeric — matches the layout
    described in ``pip-merge`` (git-only).

    Tolerates ``FileNotFoundError`` on the rename: another host on a
    shared inbox may have moved the same file between our existence
    check and our shutil.move call (rare but possible). Logs and
    returns the would-be destination in that case."""
    dest = _corpus_pdf_dest(cite_key, corpus_dir, suffix=pdf.suffix.lower())
    bucket = dest.parent
    bucket.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.resolve() != pdf.resolve():
        ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        dest = bucket / f"{cite_key}_{ts}{pdf.suffix.lower()}"
    try:
        shutil.move(str(pdf), str(dest))
    except FileNotFoundError:
        log.info(
            "precis ingest: %s already moved by another host (cite_key=%s)",
            pdf.name,
            cite_key,
        )
    return dest


def _write_error(errors_dir: Path, pdf: Path, error: Exception) -> Path:
    """Write a sibling ``<stem>.error.txt`` next to the failed PDF
    with the exception message, traceback, and a UTC timestamp.
    Returns the error file's path."""
    error_file = errors_dir / f"{pdf.stem}.error.txt"
    error_file.write_text(
        f"PDF: {pdf.name}\n"
        f"Time: {datetime.now(UTC).isoformat()}\n"
        f"Error: {error}\n\n"
        f"Traceback:\n{traceback.format_exc()}",
        encoding="utf-8",
    )
    return error_file


def _append_ingest_log(
    corpus_dir: Path,
    *,
    user: str,
    result: IngestResult,
    pdf: Path,
    status: str,
) -> None:
    """Append a TSV line to ``<corpus_dir>/ingest.log``.

    Format: ``<ts>\\t<user>\\t<cite_key>\\t<ref_id>\\t<status>\\t<pdf_name>``

    Greppable by user (``grep '\\towner\\t' ingest.log``) or by status
    (``grep -c '\\tinserted\\t' ingest.log``). Created on first append."""
    log_file = corpus_dir / "ingest.log"
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    line = f"{ts}\t{user}\t{result.cite_key}\t{result.ref_id}\t{status}\t{pdf.name}\n"
    try:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError as exc:
        # Logging-only failure — don't fail the ingest because we
        # couldn't open the log file (read-only mount, etc.).
        log.warning("precis ingest: failed to append ingest.log: %s", exc)


__all__ = [
    "DEFAULT_DEBOUNCE",
    "DEFAULT_POLL_INTERVAL",
    "add_parser",
    "process_pdf",
    "run",
    "watch",
]


if __name__ == "__main__":  # pragma: no cover
    sys.stderr.write("Use `precis ingest --watch …` instead of running this module.\n")
    sys.exit(2)
