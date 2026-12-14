"""``precis jobs ingest-oracles`` — load oracle wisdom into the store.

V2 port of v1's ``precis-ingest-oracle``. Reads YAML files from
``src/precis/data/oracle/traditions/`` (or a user-supplied directory) and
ingests each one as an :class:`oracle` ref with one block per entry.

Schema (per YAML file, one tradition per file)::

    slug: iching            # → ref slug (kind='oracle' is implicit)
    title: I-Ching          # → ref title
    description: ...        # → ref meta.description
    tags: [i-ching, ...]    # → open tags ('built-in' is added)
    entries:
      - title: ...          # → block meta.section_path[0]
        body: |             # → block text body
          ...
        extra_section_path: [...]    # → appended to section_path
        original: ...       # → tail line `_original_: ...`
        pinyin: ...
        lang: ...
        source: ...
        trigrams: ...       # i-ching only
        binary: ...

The ``oracle`` corpus is created on demand so oracles stay visually
separate from papers/markdown (which live in ``default``).

Modes:

- ``--dry-run``: report what would be ingested; no DB writes.
- ``--overwrite``: replace existing refs (full re-ingest of all
  blocks). Default is to skip refs that already exist.
- ``--from <DIR>``: directory of YAML files; default is the bundled
  ``data/oracle/traditions/``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mcp_dispatch
import yaml

from precis.data.oracle import TRADITIONS, OracleFiles
from precis.embedder import Embedder
from precis.store import Store
from precis.store.types import ChunkInsert, Tag
from precis.utils.timeutil import now_iso

if TYPE_CHECKING:
    from psycopg import Connection

log = logging.getLogger(__name__)


# Tag every ingested oracle with this open marker so operators can
# filter built-in traditions from custom ones via
# ``search(kind='oracle', tags=['built-in'])`` once a per-source
# tag is meaningful. ``oracle`` itself is the kind, not a tag, so
# we drop the redundant v1 tag.
_BUILTIN_TAG = "built-in"


# ---------------------------------------------------------------------------
# Path discovery
# ---------------------------------------------------------------------------


def bundled_oracle_dir() -> Path | None:
    """Locate the installed sources independently of the working directory."""
    return TRADITIONS if TRADITIONS.is_dir() else None


def read_sources(src_dir: Path) -> Mapping[Path, bytes]:
    """Capture each source once. The digest and the parser use the same bytes."""
    if src_dir == TRADITIONS and hasattr(OracleFiles, "package_files"):
        # A dry run must not initialize handlers or the model router.
        registry = mcp_dispatch.Registry(builtin_skills=False, skill_search="words")
        registry.register("oracle", OracleFiles)
        if not hasattr(registry, "files"):
            raise ValueError("the installed dispatcher lacks a file directory")
        directory = registry.files
        return {
            src_dir / name.removeprefix("oracle/"): directory.read_bytes(name)
            for name in directory.names("oracle")
            if name.count("/") == 1 and name.endswith((".yaml", ".yml"))
        }
    # User-selected directories are private to the import job.
    return {
        path: path.read_bytes()
        for pattern in ("*.yaml", "*.yml")
        for path in sorted(src_dir.glob(pattern))
    }


# ---------------------------------------------------------------------------
# Body rendering — readable markdown with structured tail
# ---------------------------------------------------------------------------


_TAIL_KEYS: tuple[str, ...] = (
    "original",
    "pinyin",
    "source",
    "lang",
    "trigrams",
    "binary",
)


def render_chunk_body(entry: dict[str, Any]) -> str:
    """Compose the block text from an entry's body + structured tail.

    Body is taken verbatim (already markdown). Each of ``original /
    pinyin / source / lang / trigrams / binary`` adds a ``_key_:
    value`` tail line so the data is searchable in the ts-vector
    column and visible without consulting block.meta.
    """
    body = (entry.get("body") or "").strip()
    tail_lines: list[str] = []
    for key in _TAIL_KEYS:
        val = entry.get(key)
        if val is None or val == "":
            continue
        tail_lines.append(f"_{key}_: {val}")
    if tail_lines:
        return f"{body}\n\n" + "\n".join(tail_lines)
    return body


def section_path(entry: dict[str, Any]) -> list[str]:
    """Build the section_path list for a block.

    ``[title]`` plus any ``extra_section_path`` items, deduped while
    preserving order. Empty / sentinel ``"—"`` entries are dropped.
    """
    head = (entry.get("title") or "").strip()
    extras = list(entry.get("extra_section_path") or [])
    out = [head] if head else []
    for x in extras:
        s = str(x).strip()
        if s and s not in out and s not in ("—", "-"):
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


def _validate_doc(yaml_path: Path, doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ValueError(f"{yaml_path}: top-level must be a mapping")
    for required in ("slug", "title", "entries"):
        if required not in doc:
            raise ValueError(f"{yaml_path}: missing required key {required!r}")
    if not isinstance(doc.get("entries") or [], list):
        raise ValueError(f"{yaml_path}: 'entries' must be a list")
    return doc


def ingest_paper(
    yaml_path: Path,
    *,
    source: bytes | None = None,
    store: Store | None,
    embedder: Embedder | None,
    overwrite: bool = False,
    dry_run: bool = False,
    conn: Connection | None = None,
) -> dict[str, int]:
    """Ingest one tradition's YAML into ``oracle:<slug>``.

    Returns stats: ``{created, replaced, chunks, skipped, errors}``.
    Writes are skipped when ``dry_run=True``.

    ``conn`` — when supplied, all writes participate in the caller's
    transaction and exceptions **propagate** (so an atomic multi-file
    re-ingest rolls back as a unit). When ``None`` (the standalone CLI
    case) each file gets its own ``store.tx()`` and per-file errors are
    swallowed into ``stats['errors']`` so one bad file can't abort a
    whole directory run.
    """
    raw = yaml_path.read_bytes() if source is None else source
    doc = yaml.safe_load(raw.decode("utf-8"))
    doc = _validate_doc(yaml_path, doc)

    slug = str(doc["slug"]).strip()
    title = str(doc["title"]).strip()
    description = str(doc.get("description") or "")
    user_tags = [str(t).strip() for t in (doc.get("tags") or []) if str(t).strip()]
    entries: list[dict[str, Any]] = list(doc.get("entries") or [])

    # Always tag with the built-in marker plus the tradition-supplied
    # user tags. Open tags only — the oracle kind doesn't allow any
    # closed axes (see store/types.py::_KIND_ALLOWED_AXES).
    open_tags: list[str] = []
    if _BUILTIN_TAG not in user_tags:
        open_tags.append(_BUILTIN_TAG)
    open_tags.extend(t for t in user_tags if t != _BUILTIN_TAG)

    stats = {
        "created": 0,
        "replaced": 0,
        "chunks": 0,
        "skipped": 0,
        "errors": 0,
    }

    if dry_run:
        stats["created"] = 1
        stats["chunks"] = len(entries)
        return stats

    # Past the dry-run guard the DB is always live (only dry-run passes None).
    assert store is not None
    existing = store.get_ref(kind="oracle", id=slug)
    if existing is not None and not overwrite:
        stats["skipped"] = 1
        return stats

    # Compose blocks. Embedding is best-effort: when no embedder is
    # configured (e.g. unit tests without sentence-transformers), the
    # blocks land without vectors — semantic search across them is
    # then a no-op, but lexical search via tsvector still works.
    block_texts: list[str] = []
    block_metas: list[dict[str, Any]] = []
    for i, entry in enumerate(entries):
        text = render_chunk_body(entry)
        block_texts.append(text)
        meta: dict[str, Any] = {"section_path": section_path(entry)}
        # Surface a few high-signal entry keys in block meta so
        # forensic queries don't have to re-parse the body. Skip
        # falsy values to keep meta lean.
        for key in _TAIL_KEYS:
            val = entry.get(key)
            if val:
                meta[key] = val
        block_metas.append(meta)

    embeddings: list[list[float] | None]
    if embedder is not None and block_texts:
        vecs = embedder.embed(block_texts)
        embeddings = list(vecs)
    else:
        embeddings = [None] * len(block_texts)

    # Block positions are **1-indexed** for oracles. For traditions
    # with an inherent numbering scheme (I-Ching: 64 hexagrams) this
    # makes ``iching~49`` resolve to "Hexagram 49" exactly, instead
    # of the off-by-one ``iching~48`` that 0-indexing produced.
    # Other traditions (stoic, zen, ...) have no inherent ordering,
    # so 1-indexing is harmless there — and uniform across the kind
    # is cheaper to remember than per-tradition exceptions.
    inserts = [
        ChunkInsert(
            ord=i + 1,
            text=text,
            embedding=emb,
            token_count=len(text.split()),
            meta=meta,
        )
        for i, (text, emb, meta) in enumerate(zip(block_texts, embeddings, block_metas))
    ]

    ref_meta = {
        "tradition": slug,
        "description": description,
        "ingested_at": now_iso(),
    }

    def _write(c: Connection) -> None:
        if existing is not None:
            # Idempotent in-place overwrite: keep the ref_id (and its
            # cite_key) STABLE. Two wins over the old delete-and-recreate:
            # (1) the oracle's ``or<id>`` handle survives a corpus
            # re-ingest, so citations/links pointing at an entry don't
            # dangle every corpus bump; (2) concurrent racers converge on
            # the one row instead of minting duplicate refs whose cite_key
            # insert then silently no-ops (`ON CONFLICT DO NOTHING`),
            # leaving a slug-less orphan. Body blocks are replaced
            # wholesale — DELETE+INSERT is the sanctioned "update a chunk"
            # path (it re-runs the embed/summary cascade).
            store.update_ref(existing.id, title=title, meta_patch=ref_meta, conn=c)
            c.execute("DELETE FROM chunks WHERE ref_id = %s", (existing.id,))
            ref_id = existing.id
        else:
            # provider stays NULL: oracle YAMLs aren't sourced from any
            # of the registered upstream providers (arxiv, crossref, …).
            # Origin is encoded via the ``built-in`` open tag instead.
            ref = store.insert_ref(
                kind="oracle",
                slug=slug,
                title=title,
                meta=ref_meta,
                conn=c,
            )
            ref_id = ref.id
        store.chunks.insert_chunks(ref_id, inserts, conn=c)
        for tag_str in open_tags:
            store.add_tag(ref_id, Tag.open(tag_str), set_by="system", conn=c)

    def _record_success() -> None:
        stats["replaced" if existing is not None else "created"] = 1
        stats["chunks"] = len(inserts)

    # Shared-conn (atomic multi-file) mode: let exceptions propagate so
    # the caller's transaction rolls back the whole re-ingest.
    if conn is not None:
        _write(conn)
        _record_success()
        return stats

    # Standalone mode: own tx, swallow per-file errors.
    try:
        with store.tx() as own_conn:
            _write(own_conn)
        _record_success()
    except Exception as exc:
        log.error("ingest failed for oracle %r: %s", slug, exc)
        stats["errors"] += 1

    return stats


def ingest_directory(
    src_dir: Path | Mapping[Path, bytes],
    *,
    store: Store | None,
    embedder: Embedder | None,
    overwrite: bool = False,
    dry_run: bool = False,
    conn: Connection | None = None,
) -> dict[str, Any]:
    """Ingest every ``*.yaml`` / ``*.yml`` file under ``src_dir``.

    ``conn`` — when supplied, every file's writes run inside the caller's
    single transaction (atomic all-or-nothing re-ingest); exceptions
    propagate. See :func:`ingest_paper`.

    Returns aggregate stats with a per-file breakdown:

        {
          "files": int,
          "created": int, "replaced": int, "chunks": int,
          "skipped": int, "errors": int,
          "per_file": {<filename>: <stats dict>, …},
        }
    """
    yaml_files = read_sources(src_dir) if isinstance(src_dir, Path) else src_dir
    if not yaml_files:
        raise FileNotFoundError(f"no YAML files in {src_dir}")

    aggregate: dict[str, Any] = {
        "files": 0,
        "created": 0,
        "replaced": 0,
        "chunks": 0,
        "skipped": 0,
        "errors": 0,
        "per_file": {},
    }
    for yp, content in yaml_files.items():
        stats = ingest_paper(
            yp,
            source=content,
            store=store,
            embedder=embedder,
            overwrite=overwrite,
            dry_run=dry_run,
            conn=conn,
        )
        aggregate["files"] += 1
        for k in ("created", "replaced", "chunks", "skipped", "errors"):
            aggregate[k] += stats[k]
        aggregate["per_file"][yp.name] = stats
    return aggregate
