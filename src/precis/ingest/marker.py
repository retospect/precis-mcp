"""Structured block extraction via Marker.

Marker v1.x returns MarkdownOutput with:
  .markdown  — full document as markdown string
  .images    — dict[str, PIL.Image] keyed by e.g. '_page_0_Picture_45.jpeg'
  .metadata  — dict with 'table_of_contents' and 'page_stats'

We parse the markdown into structured blocks, classify each, and attach
images from the .images dict.

Figure alt text and captions are not generated here: marker-pdf's
surya-ocr VLM writes them from its bundled prompt set (PROMPT_MAPPING
inside the surya-ocr dependency). This module only parses what the
markdown carries — a caption-prompt change is a dependency bump, not an
edit in this package (gr514334).

OCR loops are stripped from prose blocks, not just verbatim repeated
sentences (:func:`_strip_ocr_loops`): OCR also emits copies with no
sentence terminator, and runaway stutters whose growing tail defeats
exact matching (gr772145 — pa4541's conclusions stored "Heanwhile STATE
is the sum of the systems of the systems …"). The fitz fallback strips
per PDF text block before chunk merging, so a stutter block cannot take
valid neighbours down with it, then re-runs the exact-copy passes on the
rejoined page so a duplicated content stream still degrades identically.
"""

from __future__ import annotations

import base64
import io
import itertools
import logging
import multiprocessing
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import ftfy

from precis.identity import make_node_id
from precis.ingest.text_chunker import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_TABLE_CHUNK_SIZE,
    enforce_hard_max,
    split_table,
    split_text,
)
from precis.utils.mentions import strip_page_anchor_links

log = logging.getLogger(__name__)

_MARKER_PAGE_SEPARATOR = "-" * 48
_MARKER_PAGE_RE = re.compile(rf"(?m)^\{{(\d+)\}}{_MARKER_PAGE_SEPARATOR}[ \t]*$")
_LEADING_AD_RE = re.compile(
    r"(?im)^\W*(?:advertisements?[ \t]*$|"
    r"4[-‐– ]channel\s+configurable\s+open\s+rf\s+engine\b)"
)
_ABSTRACT_RE = re.compile(r"(?im)^[ \t#*]*abstract\b")
# Match three or more literal copies of a substantial sentence. A pair can
# be intentional, and table cells, equations and code never use this filter.
_OCR_LOOP_RE = re.compile(r"(?<!\S)([^.!?\n]{39,500}[.!?])(?:\s+\1){2,}")

#: Punctuation-free twin of :data:`_OCR_LOOP_RE`. Marker OCR loops and broken
#: text layers also repeat a phrase that never lands a sentence terminator —
#: gr772145 (pa4541, Evans & Winfree 2017) stored conclusions chunks that
#: repeated "Heanwhile STATE is the sum of the systems of the systems …"
#: verbatim on every copy, with no ``.!?`` for the sentence regex to anchor
#: on, so the loop sailed through ingest. The unit must contain a space
#: (checked in code) so repeated symbols, sequences and hashes stay untouched.
_OCR_LOOP_BARE_RE = re.compile(r"(?<!\S)([^.!?\n]{39,500})(?:\s+\1){2,}(?!\S)")

#: Degenerate-stutter detector (gr772145). A runaway OCR stutter repeats a
#: short fragment with a growing tail — "the sum of the systems of the
#: systems of the systems …" — so no exact unit repeats and the backreference
#: regexes above can never match. Instead count word shingles: one shingle
#: recurring in a single contiguous run — each occurrence starting within
#: :data:`_STUTTER_SHINGLE_WORDS` of the previous, a loop's signature — that
#: covers this share of the block's words is pathological. Parallel prose
#: echoing a phrase (the same sentence frame, varying values) repeats a
#: shingle just as often but spread through the block, so it survives; and
#: space-free sequences (DNA, SMILES) never reach the word count.
_STUTTER_SHINGLE_WORDS = 4
_STUTTER_MIN_REPEATS = 4
_STUTTER_MIN_COVER = 0.5

_WORD_EDGE_RE = re.compile(r"^\W+|\W+$")


def _stutter_saturated(text: str) -> bool:
    """True when one word shingle recurs in a single runaway run.

    Words are edge-stripped of punctuation and casefolded so a stutter with
    stray commas or capitalisation wobble still saturates. The evidence bar
    is one *contiguous* run: at least :data:`_STUTTER_MIN_REPEATS`
    occurrences of a shingle, each starting no more than
    :data:`_STUTTER_SHINGLE_WORDS` words after the previous, spanning at
    least :data:`_STUTTER_MIN_COVER` of the block's words. A bare repeat
    count is not enough — parallel prose ("The samples were heated to
    20 °C. … 30 °C. …") repeats a sentence-frame shingle per sentence and
    can reach the coverage bar, but its occurrences are spread out, so it
    survives (gr772145 review). Below the minimum word count the answer is
    always ``False``.
    """
    words = [
        _WORD_EDGE_RE.sub("", w).casefold()
        for w in text.split()
        if _WORD_EDGE_RE.sub("", w)
    ]
    if len(words) < _STUTTER_MIN_REPEATS * _STUTTER_SHINGLE_WORDS * 2:
        return False
    positions: dict[tuple[str, ...], list[int]] = {}
    for i in range(len(words) - _STUTTER_SHINGLE_WORDS + 1):
        shingle = tuple(words[i : i + _STUTTER_SHINGLE_WORDS])
        positions.setdefault(shingle, []).append(i)
    min_span = _STUTTER_MIN_COVER * len(words)
    for starts in positions.values():
        if len(starts) < _STUTTER_MIN_REPEATS:
            continue
        run_start = starts[0]
        run_len = 1
        prev = starts[0]
        for start in starts[1:]:
            if start - prev <= _STUTTER_SHINGLE_WORDS:
                run_len += 1
            else:
                run_start = start
                run_len = 1
            prev = start
            if (
                run_len >= _STUTTER_MIN_REPEATS
                and start + _STUTTER_SHINGLE_WORDS - run_start >= min_span
            ):
                return True
    return False


def _strip_loop_pass(
    text: str, regex: re.Pattern[str], *, strip_truncated_tail: bool
) -> str:
    """Remove each exact-copy run."""
    parts: list[str] = []
    end = 0
    for match in regex.finditer(text):
        if regex is _OCR_LOOP_BARE_RE and " " not in match[1]:
            continue
        parts.append(text[end : match.start()])
        end = match.end()
        if strip_truncated_tail:
            tail = text[end:].strip()
            if tail and match[1].startswith(tail):
                end = len(text)
    parts.append(text[end:])
    return "".join(parts)


def _strip_exact_loops(text: str, *, strip_truncated_tail: bool = True) -> str:
    """Remove runs of punctuated and bare copies.

    Only infer a truncated copy when processing one block. A suffix on
    a merged page can be an intact neighbouring block, such as a heading.
    """
    for regex in (_OCR_LOOP_RE, _OCR_LOOP_BARE_RE):
        text = _strip_loop_pass(text, regex, strip_truncated_tail=strip_truncated_tail)
    return text


def _strip_ocr_loops(text: str) -> str:
    """Remove degenerate repeated OCR output from a prose block.

    Pass order:

    * the runaway-stutter condemnation first — :func:`_stutter_saturated`,
      whose growing tail defeats exact matching — which condemns the whole
      block ("");
    * then the exact-copy passes, which remove only the matched runs:
      punctuated copies (… end in ``.!?``) via :data:`_OCR_LOOP_RE`, then
      bare copies with no sentence terminator via
      :data:`_OCR_LOOP_BARE_RE`.

    A pair of copies can be intentional, so only three or more collapse;
    table cells, equations and code never enter this filter. The stutter
    condemnation is only safe at confirmed block granularity: callers
    holding merged multi-block text must strip per block first, or one
    stutter block takes its valid neighbours down with it (gr772145).
    """
    if _stutter_saturated(text):
        return ""
    return _strip_exact_loops(text).strip()


def _trim_leading_adverts(
    blocks: list[dict[str, Any]], title: str
) -> list[dict[str, Any]]:
    """Drop positively identified advert pages ahead of the article opening.

    The title and abstract must appear on the first non-advert page. A
    publisher cover, a scan, and byline-first front matter can all lack
    the paper title on page one, so title absence alone proves nothing.
    """
    title_words = re.findall(r"\w+", title.casefold())
    if len(title_words) < 3:
        return blocks
    start = 0
    inherited_section: list[str] = []
    for _page, group in itertools.groupby(blocks, key=lambda block: block["page"]):
        page = list(group)
        text = "\n".join(block["text"] for block in page)
        abstract = _ABSTRACT_RE.search(text)
        if abstract:
            head = " ".join(re.findall(r"\w+", text[: abstract.start()].casefold()))
            if f" {' '.join(title_words)} " in f" {head} ":
                if not start:
                    return blocks
                kept = blocks[start:]
                # A plain-text title may still inherit the advert heading.
                for block in kept:
                    if block.get("section_path") != inherited_section:
                        break
                    block["section_path"] = []
                return kept
        if not _LEADING_AD_RE.search(text):
            break
        start += len(page)
        inherited_section = page[-1].get("section_path", [])
    return blocks


# Ligature normalization map
_LIGATURES = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
}


_SPACED_OUT_RE = re.compile(r"(?<![A-Za-z])([A-Za-z](?:\s[A-Za-z]){3,})(?![A-Za-z])")


# ftfy config tuned for **chemistry / scientific** corpora. The default
# ftfy preset is aggressive: it would fold ′ (PRIME, U+2032) into a
# straight apostrophe, normalize ₂ (SUBSCRIPT TWO) into 2 under NFKC, and
# unescape HTML entities that scientific papers sometimes contain
# legitimately ("&lt;1 nm"). All of those are silent corruption hazards
# in this domain.
#
# Chemistry-safe rule of thumb: only repair things that are unambiguously
# *broken* (mis-decoded byte sequences, lossy U+FFFD, surrogate pairs,
# C1-control bytes from cp1252). Leave everything that's intentionally
# typed alone — Greek letters (α β γ Δ Σ μ Ω), arrows (→ ↔ ⇌), sub/super
# scripts (₂ ³⁺), units (°C Å μ ±), math operators (≤ ≥ ≠ ≈ ∫ ∑), and
# primes (′ ″). NFC composition is OK and matches our existing post-
# processing in :func:`_clean_text`; NFKC would corrupt sub/superscripts
# and is explicitly off.
_FTFY_CONFIG = ftfy.TextFixerConfig(
    # Core encoding repairs — what we actually need.
    fix_encoding=True,  # "Ã©" → "é", "â‚‚" → "₂"
    fix_c1_controls=True,  # cp1252-mojibake repair
    fix_surrogates=True,  # UTF-16 surrogate pairs
    decode_inconsistent_utf8=True,
    replace_lossy_sequences=True,  # "?" → original where guessable
    restore_byte_a0=True,
    # Whitespace / line-break hygiene — safe.
    fix_line_breaks=True,
    remove_terminal_escapes=True,
    # NB: ftfy 6.x no longer exposes a ``remove_bom`` switch; BOMs are
    # handled by the encoding-fix pass and (defensively) by our explicit
    # \ufeff strip in :func:`_clean_text` below.
    # Things that would corrupt scientific text — explicitly off.
    fix_latin_ligatures=False,  # we handle ﬁ→fi via _LIGATURES below
    fix_character_width=False,  # don't fold fullwidth/halfwidth
    uncurl_quotes=False,  # ′ ″ have semantic value (primes / minutes)
    unescape_html=False,  # "&lt;1 nm" is legitimate scientific text
    # Use NFC (composes á from a + ́); never NFKC (folds ₂ → 2).
    normalization="NFC",
    # We do our own control-char strip in _clean_text; ftfy's pass would
    # be redundant work.
    remove_control_chars=False,
    # Don't compute per-fix explanations — we apply this thousands of
    # times per paper and the explanation list eats ~1ms each.
    explain=False,
)


def _fix_spaced_out(match: re.Match) -> str:
    """Collapse 'M E T H O D S' → 'METHODS'."""
    return match.group(1).replace(" ", "")


#: C0 control chars stripped by :func:`_clean_text` (all below 0x20 except
#: TAB and LF). Kept as a named pattern so :mod:`precis.ingest.glyph_health`
#: counts exactly what this strip removes.
_C0_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_text(text: str, *, control_stats: dict[str, int] | None = None) -> str:
    """Normalize PDF-extracted text.

    - **ftfy mojibake repair** with a chemistry-safe config (see
      :data:`_FTFY_CONFIG` for the rationale on each switch). Repairs
      ``"Ã©" → "é"``, ``"â‚‚" → "₂"``, etc. without touching intentional
      Unicode (Greek, arrows, sub/superscripts, primes, units).
    - NFC Unicode normalization (also performed by ftfy under our
      config; explicit pass kept here for defense in depth in case
      future ftfy upgrades flip the default).
    - Replace ligatures (\\ufb01 fi, \\ufb02 fl, etc.)
    - Fix spaced-out kerning artifacts ('M E T H O D S' → 'METHODS')
    - Strip control chars < 0x20 except \\n and \\t
    - Replace \\xa0 (non-breaking space), \\xad (soft hyphen), zero-width chars
    - Collapse multiple blank lines into one
    - Strip trailing whitespace per line
    """
    # ftfy first: it can introduce sequences (e.g. composing combining
    # marks) that subsequent ligature / control-char passes need to see
    # in their normalized form. Doing it first also means our cleanup
    # never has to reason about cp1252-mojibake — by the time we hit
    # the ligature map every character is in its true Unicode home.
    text = ftfy.fix_text(text, config=_FTFY_CONFIG)

    # NFC normalization — defensive duplicate of ftfy's NFC pass.
    text = unicodedata.normalize("NFC", text)

    # Ligatures
    for lig, repl in _LIGATURES.items():
        text = text.replace(lig, repl)

    # Spaced-out kerning artifacts: "M E T H O D S" → "METHODS"
    text = _SPACED_OUT_RE.sub(_fix_spaced_out, text)

    # Non-breaking space → space, soft hyphen → empty
    text = text.replace("\xa0", " ")
    text = text.replace("\xad", "")

    # Dehyphenate across line breaks: "under-\nstanding" → "understanding".
    # Heuristic: only join when the left fragment ends in a lowercase
    # ASCII letter AND the right fragment starts with a lowercase ASCII
    # letter. That preserves semantically-significant hyphens (e.g.
    # "Z-scheme\nphotocatalysis" — capital after the break — and
    # "Cu-MOF\nframework" — uppercase before) and never joins across
    # paragraph breaks (handled by the \s*\n\s* match consuming only
    # one newline). Without this fix Marker output of OCR'd PDFs
    # leaves broken tokens that corrupt the verifier's exact-quote
    # search; tracked by gap-3 in the 2026-05-31 ingest audit.
    text = re.sub(r"([a-z])-\s*\n\s*([a-z])", r"\1\2", text)

    # Zero-width chars
    text = text.replace("\ufeff", "")  # BOM / zero-width no-break space
    text = text.replace("\u200b", "")  # zero-width space
    text = text.replace("\u200c", "")  # zero-width non-joiner
    text = text.replace("\u200d", "")  # zero-width joiner

    # Strip control chars < 0x20 except \n (0x0a) and \t (0x09).
    #
    # gr228652: these C0 controls are not noise — for Advent-3B2 "Adv*"
    # subset fonts with no /ToUnicode (mode "b"), a dropped μ/Greek glyph
    # surfaces here as U+0002 &c., and blindly deleting it turns a
    # *detectable* corruption marker into an undetectable one ("6 \x02m" →
    # "6 m"). Count before deleting so the loss is recorded, never silent;
    # the count feeds the per-document glyph_health record. The characters
    # are still stripped (they are not renderable), but the evidence that
    # they were here survives.
    n_controls = len(_C0_CONTROL_RE.findall(text))
    if n_controls:
        if control_stats is not None:
            control_stats["c0_controls_stripped"] = (
                control_stats.get("c0_controls_stripped", 0) + n_controls
            )
        log.debug("_clean_text: stripped %d C0 control char(s)", n_controls)
    text = _C0_CONTROL_RE.sub("", text)

    # Collapse 3+ newlines → 2
    text = re.sub(r"\n{3,}", "\n\n", text)

    # Strip trailing whitespace per line
    text = "\n".join(line.rstrip() for line in text.split("\n"))

    return text.strip()


# Patterns for classifying markdown blocks
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_LIST_RE = re.compile(r"^[-*]\s+")
_DISPLAY_EQ_RE = re.compile(r"^\$\$[\s\S]+\$\$$")
_INLINE_MATH_ONLY_RE = re.compile(r"^\$[^$]+\$$")
_TABLE_RE = re.compile(r"^\|")
#: A figure legend line. Tolerates Marker/publisher dressings the old
#: pattern missed (gr632958): emphasis around the label (``**Figure
#: 1.** …`` — optional ``*_`` runs on either side of the number), the
#: ``FIGURE 3 | caption`` separator, plural ``Figures``/``Figs``, a panel
#: letter on the number, and multi-figure legends (``Figures 6 and
#: 7.``). A separator is still required — bare ``Figure 3 shows …`` is
#: prose, not a legend. The panel letter refuses a following dash: in
#: ``Figure 4h–j present …`` the ``h–j`` is a panel range, not a
#: label-plus-separator (td634883).
_FIGURE_CAPTION_RE = re.compile(
    r"^[*_]*\s*Fig(?:ure)?s?\.?\s*\d+(?:[a-zA-Z](?![\-—–]))?"
    r"(?:\s*(?:,|and)\s*\d+(?:[a-zA-Z](?![\-—–]))?)*"
    r"[*_]*\s*[:.\-—–|][*_]*\s*(.+)",
    re.IGNORECASE,
)
#: A figure legend whose LABEL sits inside a markdown emphasis run:
#: ``**FIGURE 1** (a) …``, ``**Fig. 1 a** …``, ``**FIGURE <sup>6</sup>**
#: …``. The bold run is itself the legend signal — body prose never
#: wraps an inline figure reference in ``**`` — so no separator is
#: required (td634883: the shape half the held-corpus captions wear).
#: Two or more ``*_`` are demanded on both sides so single-emphasis
#: prose (``*Figure 1* shows …``) still refuses. The number tolerates a
#: ``<sup>``/``<sub>`` wrapper and a space before a panel letter.
_FIGURE_BOLD_CAPTION_RE = re.compile(
    r"^[*_]{2,}\s*Fig(?:ure)?s?\.?\s*"
    r"(?:<su[bp]>\s*)?\d+(?:\s*</su[bp]>)?"
    r"(?:\s*[a-zA-Z])?"
    r"(?:\s*(?:,|and)\s*\d+(?:\s*[a-zA-Z])?)*"
    r"\.?[*_]{2,}\s*(.+)",
    re.IGNORECASE,
)
#: Leading Marker page-anchor spans (``<span id="page-N-M"></span>``),
#: possibly repeated, ahead of a block's real first character.
_LEADING_PAGE_SPAN_RE = re.compile(
    r"^(?:\s*<span\s+id=\"page-\d+-\d+\"\s*>\s*</span>\s*)+"
)

# Frontmatter headings that are journal boilerplate, not paper structure.
# Matched case-insensitively against heading text.
_JUNK_HEADING_RE = re.compile(
    r"^(?:"
    r"OPEN\s+ACCESS"
    r"|COPYRIGHT"
    r"|CITATION"
    r"|REVIEWED\s+BY\b"
    r"|EDITED\s+BY\b"
    r"|\*?CORRESPONDENCE\b"
    r"|RECEIVED\s+\d"
    r"|ACCEPTED\s+\d"
    r"|PUBLISHED\s+\d"
    r"|HANDLING\s+EDITOR\b"
    r"|ASSOCIATE\s+EDITOR\b"
    r"|TYPE\s"
    r")",
    re.IGNORECASE,
)

# Markdown link: [text](url)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _release_marker_caches() -> None:
    """Best-effort cleanup between PDFs in a long-running watcher.

    Runs :func:`gc.collect` to break ref cycles the Marker / surya /
    transformers stack tends to leave behind, plus ``empty_cache()``
    on whichever torch backend is active (CUDA on GPU hosts, MPS on
    Apple Silicon if torch is installed with MPS support, no-op on
    CPU-only deployments). All branches are import-and-feature
    guarded so the function is safe to call without torch installed.

    Cost: ~10 ms per call. Effect: cumulative resident-set growth
    across a long backfill is bounded rather than monotonic. Not a
    substitute for subprocess-per-batch isolation (Fix B), which is
    the structural fix; this is the cheap probe to layer on top.
    """
    import gc

    try:
        import torch
    except ImportError:
        gc.collect()
        return

    if getattr(torch, "cuda", None) is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
    mps = getattr(getattr(torch, "backends", None), "mps", None)
    if mps is not None and mps.is_available():
        torch.mps.empty_cache()

    gc.collect()


def _spawn_child_target(
    conn: Connection,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    """Module-level entry point for a timeout-guarded spawn child.

    Runs ``fn(*args, **kwargs)`` and sends ``("ok", result)`` or
    ``("err", <traceback string>)`` back over ``conn``. Must stay
    module-level: the ``spawn`` start method pickles the
    ``multiprocessing.Process`` target by reference (module +
    qualname), so a closure or bound method here would fail to cross
    the process boundary.
    """
    import traceback

    try:
        result = fn(*args, **kwargs)
    except Exception:
        conn.send(("err", traceback.format_exc()))
    else:
        conn.send(("ok", result))
    finally:
        conn.close()


#: Floor on the post-``poll()`` receive budget. Once the child has finished
#: computing, draining even a multi-MB pickle over the pipe takes
#: milliseconds — this only trips when the child stalls mid-``send()``.
_RECV_GRACE_S = 30.0


def _recv_bounded(conn: Connection, deadline: float) -> Any | None:
    """``conn.recv()`` bounded by ``deadline`` (monotonic seconds).

    Runs the blocking ``recv()`` in a daemon thread and waits for the
    remaining budget (with a :data:`_RECV_GRACE_S` floor so a fast child
    that answered near the deadline still gets its payload drained).
    Returns the received object, or ``None`` if the receive didn't finish
    in time — the caller then treats it as a timeout and kills the child,
    which EOFs the stalled thread. Re-raises whatever ``recv()`` raised
    (e.g. ``EOFError`` on a crashed child)."""
    box: list[Any] = []
    err: list[BaseException] = []

    def _r() -> None:
        try:
            box.append(conn.recv())
        except BaseException as exc:  # relayed to the caller below
            err.append(exc)

    t = threading.Thread(target=_r, daemon=True, name="marker-recv")
    t.start()
    t.join(max(deadline - time.monotonic(), _RECV_GRACE_S))
    if t.is_alive():
        return None
    if err:
        raise err[0]
    return box[0]


def _run_in_subprocess_with_timeout[R](
    fn: Callable[..., R],
    args: tuple[Any, ...] = (),
    kwargs: dict[str, Any] | None = None,
    *,
    timeout_s: float,
    label: str = "subprocess call",
) -> R:
    """Run ``fn(*args, **kwargs)`` in a spawned child process, killing it
    if it exceeds ``timeout_s``.

    Generic timeout-guard mechanism factored out of
    :func:`_marker_extract_subprocess` so it is unit-testable without
    Marker/torch installed — call it directly with a module-level test
    function (see ``tests/ingest/test_marker_subprocess_timeout.py``).

    ``fn`` must be a module-level, picklable-by-reference callable — a
    closure, lambda, or bound method will not survive the ``spawn``
    pickling boundary. ``multiprocessing.get_context("spawn")`` is used
    deliberately, never the platform default (``fork`` on Linux):
    forking a torch-loaded process duplicates CUDA/MPS driver and
    allocator state that can deadlock or corrupt the child — exactly
    the failure mode this guard exists to defend against. Spawn always
    starts from a clean interpreter, at the cost of re-paying import
    time per call.

    Raises ``TimeoutError`` (naming ``label`` and ``timeout_s``) if the
    child hasn't reported back within the deadline: the child is
    ``terminate()``-d, given 5s to exit, then ``kill()``-ed if still
    alive. Raises ``RuntimeError`` wrapping the child's traceback if
    ``fn`` raised inside the child. The child process is always joined
    and both pipe ends closed, on every exit path.
    """
    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_spawn_child_target,
        args=(child_conn, fn, args, kwargs or {}),
    )
    proc.start()
    child_conn.close()

    deadline = time.monotonic() + timeout_s
    timed_out = False
    status: str | None = None
    payload: Any = None
    try:
        if parent_conn.poll(timeout_s):
            # poll() returning True only means SOME bytes arrived (the
            # pickle length header) — recv() then blocks until the whole
            # multi-MB payload lands. Bound it too, or a child stalling
            # mid-send (memory pressure) hangs the parent past the
            # deadline with the guard already "passed".
            try:
                got = _recv_bounded(parent_conn, deadline)
            except EOFError:
                status = "err"
                payload = "child process exited without a result (crashed?)"
            else:
                if got is None:
                    timed_out = True
                else:
                    status, payload = got
        else:
            timed_out = True
    finally:
        if timed_out:
            proc.terminate()
            proc.join(5)
            if proc.is_alive():
                proc.kill()
        proc.join()
        parent_conn.close()

    if timed_out:
        raise TimeoutError(f"{label} timed out after {timeout_s}s")
    if status == "err":
        raise RuntimeError(f"{label} failed in subprocess: {payload}")
    return payload


def _marker_extract_subprocess(
    pdf_path: Path,
    paper_id: str,
    timeout_s: float,
    *,
    ocr_context: str | None = None,
    kind: str = "paper",
) -> list[dict[str, Any]]:
    """Run :func:`_marker_extract` in a spawned child, killed if it hangs.

    Marker-leak mitigation's subprocess-per-batch isolation fixed the resident-leak
    case (dense backfill); it left the *live* watchdog-event path
    exposed to a wedged torch forward pass that never returns control
    to the interpreter — no in-process signal/thread watchdog can
    interrupt that, only killing the OS process can (P2-3). Live
    arrivals are rate-limited (unlike dense backfill), so the per-PDF
    model-reload cost this adds is affordable.
    """
    return _run_in_subprocess_with_timeout(
        _marker_extract,
        args=(pdf_path, paper_id),
        kwargs={"ocr_context": ocr_context, "kind": kind},
        timeout_s=timeout_s,
        label=f"Marker extraction of {pdf_path.name}",
    )


def extract_blocks_marker(
    pdf_path: Path,
    paper_id: str,
    *,
    timeout_s: float | None = None,
    fallback_info: dict[str, Any] | None = None,
    glyph_health: dict[str, Any] | None = None,
    ocr_context: str | None = None,
    kind: str = "paper",
    target_title: str = "",
) -> list[dict[str, Any]]:
    """Extract structured blocks from a PDF using Marker.

    Falls back to fitz page-level extraction if Marker fails. Both
    paths feed into :func:`_merge_small_blocks` so the embedding-
    quality fix lands regardless of which extractor produced the
    blocks.

    ``timeout_s``, when truthy and positive, runs Marker in a spawned
    child process via :func:`_marker_extract_subprocess` instead of
    in-process, so a wedged torch call can be killed rather than
    hanging the caller forever (P2-3). ``None``/``0`` (the default)
    preserves the original in-process behavior exactly.

    ``fallback_info`` (gr236139), when given, is mutated in place with
    ``{"used_fallback": True, "reason": <str>}`` iff this call took the
    fitz-fallback branch — the only signal that survives a fallback run
    that itself extracts zero blocks (an image-only/scanned PDF), so a
    caller can't infer "fallback happened" from the returned list alone.
    This module has no :class:`~precis.store.Store` handy at this seam
    to raise an ops alert directly; the caller
    (:func:`precis.ingest.pipeline.extract_paper`) threads the flag
    through ``PaperToWrite.meta`` to the watcher, which does have one —
    see :func:`precis.cli.watch._check_marker_fallback`. ``None`` (the
    default) preserves the original signature/behavior exactly.

    ``glyph_health`` (gr228652), when given, is populated in place with the
    per-document glyph-corruption forensics record
    (:func:`precis.ingest.glyph_health.analyze_pdf`) — font-level detection
    of the Advent-3B2 ``Adv*`` encoding lies that silently destroy μ/Greek,
    plus supporting C0-residue / Greek / "micron"-prose counts. Computed
    from the PDF directly (one extra PyMuPDF pass, robust to whichever
    extractor path ran, including the subprocess one) and never raises. The
    caller stores it on ``PaperToWrite.meta`` so flagged documents can be
    routed to recovery and a grounding audit can tell an ingest scar apart
    from a wrong claim. ``None`` (the default) skips the analysis entirely.

    For papers, ``target_title`` enables advert removal before block merging.
    """
    try:
        if timeout_s and timeout_s > 0:
            blocks = _marker_extract_subprocess(
                pdf_path, paper_id, timeout_s, ocr_context=ocr_context, kind=kind
            )
        else:
            blocks = _marker_extract(
                pdf_path, paper_id, ocr_context=ocr_context, kind=kind
            )
    except TimeoutError as exc:
        log.warning(
            "Marker timed out after %ss on %s (%s), using fitz fallback",
            timeout_s,
            pdf_path.name,
            exc,
        )
        blocks = _fitz_fallback(pdf_path, paper_id)
        if fallback_info is not None:
            fallback_info["used_fallback"] = True
            fallback_info["reason"] = f"timed out after {timeout_s}s: {exc}"
    except Exception as exc:
        log.warning("Marker failed on %s (%s), using fitz fallback", pdf_path.name, exc)
        blocks = _fitz_fallback(pdf_path, paper_id)
        if fallback_info is not None:
            fallback_info["used_fallback"] = True
            fallback_info["reason"] = str(exc)
    if kind == "paper" and target_title:
        blocks = _trim_leading_adverts(blocks, target_title)
    merged = _merge_small_blocks(
        blocks, paper_id=paper_id, preserve_headings=kind == "pres"
    )
    # Printed margin line numbers (gr524015): detect per block page
    # after the merge consolidated the page's text. Idempotent — the
    # fitz fallback's pages arrive already stripped.
    merged = _strip_margin_line_numbers_blocks(merged)
    if glyph_health is not None:
        # gr228652 — deterministic font-level scan for the Advent-3B2 "Adv*"
        # encoding lies (μ/Greek silently destroyed at extraction). Runs off
        # the PDF itself, so it is unaffected by which extractor path ran
        # above; best-effort and never raises.
        from precis.ingest.glyph_health import analyze_pdf

        try:
            full_text = "\n\n".join(
                str(b.get("text", "")) for b in merged if b.get("text")
            )
            glyph_health.update(analyze_pdf(pdf_path, full_text))
        except Exception as exc:  # analysis must never break an ingest
            log.warning("glyph_health analysis failed on %s: %s", pdf_path.name, exc)
    # Best-effort cleanup after every ingest. The long-running watcher
    # accumulates tensor refs across consecutive PDFs (Surya layout
    # buffers, transformers cache) and eventually OOMs. Subprocess
    # isolation (Fix B) is the structural fix; this is a
    # cheap probe layered on top. ~10 ms/PDF.
    _release_marker_caches()
    return merged


def _patch_text_config_ambiguity() -> None:
    """Monkey-patch transformers 4.48+ get_text_config() ambiguity.

    In transformers >= 4.48, PretrainedConfig.get_text_config() raises
    ValueError when a model config has both 'text_encoder' and 'decoder'
    sub-configs (as surya's models do). Fix: catch the ValueError and
    return text_encoder (or decoder as fallback).
    """
    try:
        from transformers import PretrainedConfig

        _orig = PretrainedConfig.get_text_config

        def _patched(self, **kwargs):
            try:
                return _orig(self, **kwargs)
            except ValueError:
                if hasattr(self, "text_encoder") and self.text_encoder is not None:
                    return self.text_encoder
                if hasattr(self, "decoder") and self.decoder is not None:
                    return self.decoder
                raise

        if PretrainedConfig.get_text_config is not _patched:
            # Deliberate monkeypatch of a third-party class method.
            PretrainedConfig.get_text_config = _patched  # type: ignore[method-assign, assignment]
            log.debug("Patched PretrainedConfig.get_text_config (ambiguity fix)")
    except (ImportError, AttributeError):
        pass


def _patch_surya_config() -> None:
    """Monkey-patch surya SuryaOCRConfig to fix encoder KeyError.

    Bug: __init__ calls super().__init__(**kwargs) which empties kwargs,
    then tries kwargs.pop("encoder"). Fix: pop before super().__init__.
    """
    try:
        from surya.recognition.model.config import SuryaOCRConfig
        from transformers import PretrainedConfig

        _orig = SuryaOCRConfig.__init__

        def _patched_init(self, **kwargs):
            encoder_config = kwargs.pop("encoder", None)
            decoder_config = kwargs.pop("decoder", None)
            PretrainedConfig.__init__(self, **kwargs)
            self.encoder = encoder_config
            self.decoder = decoder_config
            self.is_encoder_decoder = True
            if isinstance(decoder_config, dict):
                self.decoder_start_token_id = decoder_config.get("bos_token_id")
                self.pad_token_id = decoder_config.get("pad_token_id")
                self.eos_token_id = decoder_config.get("eos_token_id")
            elif decoder_config is not None:
                self.decoder_start_token_id = getattr(
                    decoder_config, "bos_token_id", None
                )
                self.pad_token_id = getattr(decoder_config, "pad_token_id", None)
                self.eos_token_id = getattr(decoder_config, "eos_token_id", None)

        # Only patch if the bug exists (no default for encoder kwarg)
        import inspect

        sig = inspect.signature(_orig)
        if "encoder" not in sig.parameters:
            SuryaOCRConfig.__init__ = _patched_init
            log.debug("Patched SuryaOCRConfig.__init__ (encoder KeyError fix)")
    except ImportError:
        pass


def ocr_context(title: str, abstract: str) -> str | None:
    """Document-context clause for the surya OCR prompt override.

    ``None`` when neither field carries text (the prompt then stays
    stock). The abstract is truncated — it rides along on every OCR
    request as fixed prompt context, not per figure.
    """
    parts = [p for p in (title.strip(), abstract.strip()[:600]) if p]
    return " ".join(parts) or None


def _figure_ocr_prompt(base_prompt: str, context: str) -> str:
    """``base_prompt`` plus a domain-context clause and a hedging directive
    for generated figure descriptions (gr514187).

    surya's VLM writes a free-text ``<img alt>`` description for every
    figure region it OCRs; with no domain signal it happily names a
    Pt(111) fcc/hcp site diagram "a polymer chain" (the F/H site labels
    read as atoms). Telling the model what document it is reading — and
    to hedge when a label is ambiguous — steers it toward faithful
    description without a new model or backend.
    """
    return (
        f"{base_prompt}\n"
        f"Document context: {context} When the page contains a figure or "
        "diagram, describe it faithfully in the <img> alt attribute; when a "
        "label or symbol is ambiguous (e.g. single letters that may be site "
        "labels rather than element names), use hedged wording such as "
        "'labeled' or 'appears to be' instead of inventing chemical "
        "identities."
    )


def _apply_surya_ocr_context(context: str | None) -> dict[str, str]:
    """Point surya's two HTML-OCR prompts at context-extended versions.

    Returns the previous mapping entries for restore. ``None`` context or
    a missing surya leaves the stock prompts untouched. Layout/table_rec
    prompts are JSON-schema contracts — never extended.

    The patch/restore mutates a *process-global* mapping, so it assumes
    one document per process at a time. That holds today: the live path
    spawns a child per PDF via :func:`_marker_extract_subprocess`
    (``marker_timeout_s`` set); an in-process caller running two
    ``extract_blocks_marker`` calls concurrently with the timeout unset
    would race (gr514343).
    """
    saved: dict[str, str] = {}
    if not context:
        return saved
    try:
        from surya.inference import prompts as surya_prompts
    except ImportError:
        return saved
    mapping = getattr(surya_prompts, "PROMPT_MAPPING", None)
    if not isinstance(mapping, dict):
        return saved
    for key in ("block", "high_accuracy_bbox"):
        base = mapping.get(key)
        if isinstance(base, str):
            saved[key] = base
            mapping[key] = _figure_ocr_prompt(base, context)
    return saved


def _restore_surya_prompts(saved: dict[str, str]) -> None:
    """Undo :func:`_apply_surya_ocr_context` — never leaks one document's
    context into the next ingest's prompt."""
    if not saved:
        return
    try:
        from surya.inference import prompts as surya_prompts

        surya_prompts.PROMPT_MAPPING.update(saved)
    except Exception:  # pragma: no cover — restore is best-effort
        log.debug("surya prompt restore failed", exc_info=True)


#: Ref kinds whose PDFs may legitimately carry chemical-reaction regions.
#: Surya's layout model labels any equation-ish block ``Chemical-Block``,
#: and the block OCR then renders it with its chem-reaction table
#: template — a fabricated ``Chemical Reaction Data (Rev. X)`` caption
#: over a ``Reactant Identifier | Reaction Equation (RE)`` header — which
#: hallucinated a BQ25504 resistor equation into a reaction table on a
#: datasheet (gr520327). Outside these kinds the label is retargeted to
#: ``Equation`` for the convert, so the region is OCR'd as math — and
#: ``EquationProcessor.fix_latex``'s ``<math>``-only filter can never
#: emit the fabricated table anyway.
_CHEM_CAPABLE_KINDS = frozenset({"paper"})


def _chem_block_retarget(kind: str) -> str | None:
    """The marker ``BlockTypes`` member surya ``ChemicalBlock`` boxes are
    retyped as for this document kind — ``"Equation"`` off the
    chem-capable kinds (gr520327); ``None`` keeps vendor behavior."""
    return None if kind in _CHEM_CAPABLE_KINDS else "Equation"


def _apply_chem_label_gate(kind: str) -> dict[str, Any]:
    """Retype surya ``ChemicalBlock`` layout boxes for non-chem kinds
    (gr520327).

    Same process-global patch/restore shape as
    :func:`_apply_surya_ocr_context`: mutates marker's
    ``SURYA_LABEL_TO_BLOCK_TYPE`` (read at box-map time by both the
    layout and OCR builders) and returns the saved entries for
    :func:`_restore_chem_label_gate`. ``{}`` for a chem-capable kind, a
    missing marker import, or an unknown retarget — the mapping stays
    stock.
    """
    saved: dict[str, Any] = {}
    target = _chem_block_retarget(kind)
    if target is None:
        return saved
    try:
        from marker.schema import BlockTypes
        from marker.schema import labels as marker_labels
    except ImportError:
        return saved
    mapping = getattr(marker_labels, "SURYA_LABEL_TO_BLOCK_TYPE", None)
    new_type = BlockTypes.__members__.get(target)
    if (
        not isinstance(mapping, dict)
        or "ChemicalBlock" not in mapping
        or new_type is None
    ):
        return saved
    saved["ChemicalBlock"] = mapping["ChemicalBlock"]
    mapping["ChemicalBlock"] = new_type
    return saved


def _restore_chem_label_gate(saved: dict[str, Any]) -> None:
    """Undo :func:`_apply_chem_label_gate` — never leaks one document's
    label remap into the next ingest."""
    if not saved:
        return
    try:
        from marker.schema import labels as marker_labels

        marker_labels.SURYA_LABEL_TO_BLOCK_TYPE.update(saved)
    except Exception:  # pragma: no cover — restore is best-effort
        log.debug("chem-label gate restore failed", exc_info=True)


def _marker_extract(
    pdf_path: Path,
    paper_id: str,
    *,
    ocr_context: str | None = None,
    kind: str = "paper",
) -> list[dict[str, Any]]:
    """Run Marker and parse its MarkdownOutput into block schema."""
    import warnings

    warnings.filterwarnings("ignore", message=".*torch_dtype.*is deprecated")

    _patch_text_config_ambiguity()
    _patch_surya_config()
    from marker.converters.pdf import PdfConverter
    from marker.models import create_model_dict

    converter = PdfConverter(
        artifact_dict=create_model_dict(),
        config={"paginate_output": True, "page_separator": _MARKER_PAGE_SEPARATOR},
    )
    _saved_prompts: dict[str, str] = {}
    _saved_labels: dict[str, Any] = {}
    try:
        _saved_prompts = _apply_surya_ocr_context(ocr_context)
        _saved_labels = _apply_chem_label_gate(kind)
        rendered = converter(str(pdf_path))
    finally:
        _restore_surya_prompts(_saved_prompts)
        _restore_chem_label_gate(_saved_labels)

    # Marker's per-PDF output sometimes contains mojibake even after
    # marker's own internal ``ftfy`` passes (e.g. on PDFs whose
    # cmap claims one encoding while the embedded ToUnicode map
    # disagrees). Run our chemistry-safe cleanup over the entire
    # markdown blob *before* chunking so every downstream block,
    # caption, and section_path inherits the repaired text.
    # Previously this path skipped the cleanup that the fitz-fallback
    # path performed on every page; the asymmetry meant Marker-extracted
    # papers showed up in search with garbled δ-bonds while fitz-extracted
    # ones were clean. (See test_clean_text_chemistry_corpus.)
    return _parse_marker_markdown(
        _clean_text(rendered.markdown),
        rendered.images or {},
        rendered.metadata or {},
        paper_id,
        same_page_captions=kind == "pres",
    )


def _parse_marker_markdown(
    markdown: str,
    images: dict[str, Any],
    metadata: dict[str, Any],
    paper_id: str,
    *,
    same_page_captions: bool = False,
) -> list[dict[str, Any]]:
    """Build ingest blocks from rendered Marker markdown and crops."""
    blocks: list[dict[str, Any]] = []
    current_section: list[str] = []
    block_counts: dict[int, int] = {}

    for page_num, chunk in _marker_page_chunks(markdown, metadata):
        chunk = chunk.strip()
        if not chunk:
            continue

        block_type, text = _classify_chunk(chunk)

        # Collapse Marker's inert page-anchor citation links
        # (``[11](#page-5-0)`` → ``[11]``) in every block's body text — the
        # heading-only ``_MD_LINK_RE`` scrub below never reached prose, so the
        # raw markdown leaked into stored chunk text and corrupted the web
        # reader / claim-page render (mentions.strip_page_anchor_links; scoped
        # to the ``#page-N-M`` href so real external links survive). No-op on
        # any block without the artifact; runs before the split/section paths
        # so every downstream chunk inherits the repair.
        text = strip_page_anchor_links(text)

        if block_type == "section_header":
            # Strip markdown links from heading text
            text = _MD_LINK_RE.sub(r"\1", text).strip()
            current_section = [text]
            # Still emit the heading as a block
        elif block_type == "skip":
            continue
        elif block_type == "table":
            text = _repair_repeated_table_numbers(text)
        elif block_type in ("text", "list", "figure"):
            cleaned = _strip_ocr_loops(text)
            if text and not cleaned and block_type != "figure":
                continue
            text = cleaned

        # Type-aware chunking. After this branch, every entry in
        # ``sub_texts`` is structurally appropriate (paragraphs split
        # on prose boundaries, tables split on row groups with header
        # context preserved). The unconditional ``enforce_hard_max``
        # below then guarantees no chunk exceeds the embedder ceiling
        # regardless of type.
        if block_type in ("text", "list") and len(text) > DEFAULT_CHUNK_SIZE:
            sub_texts = split_text(text)
        elif block_type == "table" and len(text) > DEFAULT_TABLE_CHUNK_SIZE:
            sub_texts = split_table(text)
        else:
            sub_texts = [text]

        # Final safety net: force-split anything still oversized,
        # regardless of block type. Catches code dumps, equations,
        # and corrupted Marker-OCR'd "tables" that arrive as a single
        # newline-free string and so escape ``split_table``.
        sub_texts = enforce_hard_max(sub_texts)

        for sub_text in sub_texts:
            if page_num not in block_counts:
                block_counts[page_num] = 0
            idx = block_counts[page_num]
            block_counts[page_num] = idx + 1

            block: dict[str, Any] = {
                "node_id": make_node_id(paper_id, page_num, idx),
                "page": page_num,
                "type": block_type,
                "text": sub_text,
                "section_path": list(current_section),
                "bbox": None,
                "embeddings": {},
                "summaries": {},
            }

            # Attach images referenced in this chunk (first sub-block only)
            if sub_text is sub_texts[0]:
                img_refs = _IMAGE_RE.findall(chunk)
                for _alt, ref in img_refs:
                    img_key = _find_image_key(ref, images)
                    if img_key:
                        b64, mime = _encode_pil_image(images[img_key])
                        block["image_base64"] = b64
                        block["image_mime"] = mime
                        block["type"] = "figure"
                        break

            blocks.append(block)

    # Continuation-page tables can come back with a scrambled repeated
    # header over canonical-order data — reconcile before chunking.
    blocks = _reconcile_continuation_table_headers(blocks)

    # Match figure captions
    blocks = _match_captions(blocks, same_page=same_page_captions)

    # Mark frontmatter junk
    blocks = _mark_junk(blocks)

    return blocks


def _marker_page_chunks(
    markdown: str, metadata: dict[str, Any]
) -> list[tuple[int, str]]:
    """Split Marker markdown at physical page markers, then at block breaks."""
    pages = _MARKER_PAGE_RE.split(markdown)
    if len(pages) > 1:
        return [
            (int(page_id), block)
            for page_id, text in zip(pages[1::2], pages[2::2], strict=True)
            for block in re.split(r"\n{2,}", text)
        ]
    chunks = re.split(r"\n{2,}", markdown)
    total_pages = len(metadata.get("page_stats") or []) or 1
    return list(
        zip(
            _assign_pages(chunks, total_pages, metadata.get("table_of_contents", [])),
            chunks,
            strict=True,
        )
    )


def _classify_chunk(chunk: str) -> tuple[str, str]:
    """Classify a markdown chunk and return (block_type, cleaned_text)."""
    first_line = chunk.split("\n")[0].strip()

    # Heading
    m = _HEADING_RE.match(first_line)
    if m:
        return "section_header", m.group(2).strip()

    # Image-only block
    image_m = _IMAGE_RE.match(first_line)
    if image_m and len(chunk.split("\n")) <= 2:
        alt = image_m.group(1)
        return "figure", alt or ""

    # Table
    lines = chunk.strip().split("\n")
    if len(lines) >= 2 and all(_TABLE_RE.match(l.strip()) for l in lines):
        return "table", chunk

    # Display equation ($$...$$)
    stripped = chunk.strip()
    if _DISPLAY_EQ_RE.match(stripped):
        content = stripped.strip("$").strip()
        # Skip short formula fragments (e.g. "$$R^{3}$$")
        if len(content) < 40:
            return "skip", ""
        return "equation", content

    # Skip tiny inline-math-only fragments (e.g. "$R^{3}$")
    if _INLINE_MATH_ONLY_RE.match(stripped) and len(stripped) < 80:
        return "skip", ""

    # List block (all lines start with - or *)
    if all(_LIST_RE.match(l.strip()) for l in lines if l.strip()):
        return "list", chunk

    # Default text
    return "text", chunk


def _assign_pages(chunks: list[str], total_pages: int, toc: list[dict]) -> list[int]:
    """Assign each chunk to a page number.

    Uses TOC entries with page_ids as anchors. Between anchors,
    chunks are assigned to the most recent page.
    """
    if total_pages <= 1:
        return [0] * len(chunks)

    # Build anchor map: chunk_index → page_id from TOC title matches
    anchors: dict[int, int] = {}
    for entry in toc:
        title = (entry.get("title") or "").replace("\n", " ").strip()
        page_id = entry.get("page_id", 0)
        if not title:
            continue
        # Find chunk containing this title
        for i, chunk in enumerate(chunks):
            if title[:40] in chunk.replace("\n", " "):
                anchors[i] = page_id
                break

    # Assign pages: propagate from anchors
    assignments = [0] * len(chunks)
    current_page = 0
    for i in range(len(chunks)):
        if i in anchors:
            current_page = anchors[i]
        assignments[i] = min(current_page, total_pages - 1)

    return assignments


def _find_image_key(ref: str, images: dict) -> str | None:
    """Find matching image key from a markdown image reference."""
    # Direct match
    if ref in images:
        return ref
    # Try matching by filename portion
    ref_name = ref.rsplit("/", 1)[-1]
    for key in images:
        if ref_name in key or key in ref_name:
            return key
    return None


def _encode_pil_image(img: Any) -> tuple[str, str]:
    """Encode a PIL Image to base64 PNG."""
    buf = io.BytesIO()
    fmt = "PNG"
    mime = "image/png"
    # Use JPEG for larger images
    if hasattr(img, "size"):
        w, h = img.size
        if w * h > 500_000:
            fmt = "JPEG"
            mime = "image/jpeg"
            if img.mode == "RGBA":
                img = img.convert("RGB")
    img.save(buf, format=fmt)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return b64, mime


_TABLE_CELL_BREAK_RE = re.compile(r"((?<!\\)(?:\\\\)*\|)")
_TABLE_NUMBER_RE = re.compile(r"[+−-]?[0-9]+(?:\.[0-9]+)?(?:[ \t]*%)?")


def _repair_repeated_table_numbers(text: str) -> str:
    """Repair exact doubled numeric cells before table splitting.

    A syntactically valid integer is ambiguous. Infer a doubled count only
    under a Count header in a row with at least two malformed numeric repeats
    and no ordinary numeric cells. Keep single-digit pairs such as 22 even
    with that corroboration.
    """
    rows = text.split("\n")
    count_columns = (
        {
            index
            for index, cell in enumerate(_TABLE_CELL_BREAK_RE.split(rows[0]))
            if index % 2 == 0 and cell.strip().casefold() == "count"
        }
        if len(rows) > 1 and _is_table_separator(rows[1])
        else set()
    )
    lines = []
    for line in rows:
        parts = _TABLE_CELL_BREAK_RE.split(line)
        malformed: dict[int, str] = {}
        counts: dict[int, str] = {}
        has_single_number = False
        for index in range(2, len(parts), 2):
            value = parts[index].strip()
            half = value[: len(value) // 2]
            is_number = _TABLE_NUMBER_RE.fullmatch(value) is not None
            if value == half + half and _TABLE_NUMBER_RE.fullmatch(half):
                if not is_number:
                    malformed[index] = half
                    continue
                if index in count_columns and len(half) > 1:
                    counts[index] = half
                    continue
            if is_number:
                has_single_number = True

        if len(malformed) >= 2 and not has_single_number:
            malformed.update(counts)
        for index, half in malformed.items():
            cell = parts[index]
            parts[index] = cell.replace(cell.strip(), half, 1)
        lines.append("".join(parts))
    return "\n".join(lines)


def _table_cells(line: str) -> list[str]:
    """Cell texts of a markdown table row."""
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_table_separator(line: str) -> bool:
    """Markdown separator row: every cell is dashes (optional colons)."""
    cells = _table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def _reconcile_continuation_table_headers(
    blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rewrite a continuation table's header when it is the previous
    table's header multiset in a scrambled order (gr514187).

    Multi-page tables come back as separate markdown blocks; the
    continuation page's repeated header row can be emitted with its
    cells permuted while the data rows keep the canonical column order
    (the SI Table 1 continuation showed ``Maps Number | Coverage |
    FCC sites | E_F`` over ``Coverage | E_F | FCC | Maps`` data).
    Same cell multiset, different order → the previous table's header
    (and separator line) wins; anything else is a genuinely different
    table and is left alone. Only ADJACENT table blocks reconcile — a
    prose break ends the run.
    """
    prev_header: str | None = None
    prev_sep: str | None = None
    prev_cells: list[str] | None = None
    for block in blocks:
        if block.get("type") != "table":
            prev_header = prev_sep = prev_cells = None
            continue
        lines = (block.get("text") or "").split("\n")
        if not lines or not lines[0].lstrip().startswith("|"):
            prev_header = prev_sep = prev_cells = None
            continue
        cells = _table_cells(lines[0])
        sep = lines[1] if len(lines) > 1 else ""
        if (
            prev_cells is not None
            and len(cells) >= 2
            and len(cells) == len(prev_cells)
            and cells != prev_cells
            and sorted(cells) == sorted(prev_cells)
        ):
            lines[0] = prev_header or lines[0]
            if len(lines) > 1 and _is_table_separator(sep):
                lines[1] = prev_sep or sep
            block["text"] = "\n".join(lines)
        else:
            prev_header = lines[0]
            prev_sep = sep
            prev_cells = cells
    return blocks


def _figure_text_remainder(text: str) -> str:
    """The readable residue of a figure block's own text.

    Image references collapse to their alt text — surya writes a VLM
    panel description there, exactly the in-figure text a bare
    ``![](…)`` placeholder never carries (gr632958). Page-anchor
    ``<span>`` markers survive: downstream readers map a chunk to its
    true PDF page through them.
    """
    text = _IMAGE_RE.sub(lambda m: m.group(1).strip(), text)
    return "\n\n".join(
        part.strip() for part in re.split(r"\n{2,}", text) if part.strip()
    )


def _match_captions(
    blocks: list[dict[str, Any]], *, same_page: bool = False
) -> list[dict[str, Any]]:
    """Match figure blocks with captions from adjacent text blocks.

    An unclaimed caption in the PRECEDING text block wins over one in
    the next — journals that set legends above the panel emit
    caption-then-image runs [caption, figure, caption, figure], where
    the trailing caption belongs to the FOLLOWING figure; taking it
    would orphan the caption already adjacent and leave that figure
    bare (td635042). When nothing precedes, the NEXT block is tried —
    the usual legend-below-panel order. A matched caption is consumed
    — it never lands as a standalone paragraph — and folded into the
    figure chunk's text, with whatever readable text the figure block
    already carried (a surya alt description, a page anchor) kept
    beneath it so panel content isn't thrown away (gr632958). Only
    ``text`` blocks bind — a figure can never absorb a heading, a
    table, or another figure's already-bound caption.
    """
    result: list[dict[str, Any]] = []
    skip_next = False

    def _caption_of(block: dict[str, Any] | None, page: int | None) -> str | None:
        if not block or block.get("type") != "text":
            return None
        if same_page and block.get("page") != page:
            return None
        text = str(block.get("text") or "").strip()
        # Marker leads many blocks with ``<span id="page-N-M">`` anchors;
        # they precede the legend itself, so probe past them while the
        # stored caption keeps them (true-page signal downstream).
        probe = _LEADING_PAGE_SPAN_RE.sub("", text)
        if _FIGURE_CAPTION_RE.match(probe) or _FIGURE_BOLD_CAPTION_RE.match(probe):
            return text
        return None

    for i, block in enumerate(blocks):
        if skip_next:
            skip_next = False
            continue

        if block.get("type") == "figure":
            page = block.get("page")
            caption = _caption_of(result[-1] if result else None, page)
            if caption is not None:
                result.pop()
            else:
                caption = _caption_of(
                    blocks[i + 1] if i + 1 < len(blocks) else None, page
                )
                if caption is not None:
                    skip_next = True
            if caption:
                existing = _figure_text_remainder(str(block.get("text") or ""))
                block["text"] = f"{caption}\n\n{existing}".strip()

        result.append(block)

    return result


def _mark_junk(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Demote frontmatter boilerplate blocks to type 'junk'.

    A junk heading and all blocks that follow it (inheriting its
    section_path) are marked as junk.  Once a real section_header
    appears, junk mode ends and subsequent blocks are normal.
    """
    in_junk = False
    junk_section: list[str] | None = None

    for block in blocks:
        btype = block.get("type", "")
        text = block.get("text", "")

        if btype == "section_header":
            if _JUNK_HEADING_RE.match(text):
                in_junk = True
                junk_section = block.get("section_path")
                block["type"] = "junk"
            else:
                in_junk = False
                junk_section = None
        elif in_junk:
            # Followers of a junk heading inherit the junk section_path
            if block.get("section_path") == junk_section:
                block["type"] = "junk"

    return blocks


# Target combined length for the merge pass — set to ``DEFAULT_CHUNK_SIZE``
# so a merged chunk never re-triggers ``split_text``. The splitter and
# the merger meet at the same waterline: anything over this size gets
# split, anything under has the chance to absorb a neighbour, the steady
# state is "as close to ``DEFAULT_CHUNK_SIZE`` as the source allows".
_MERGE_TARGET_CHARS = DEFAULT_CHUNK_SIZE


def _merge_small_blocks(
    blocks: list[dict[str, Any]],
    *,
    paper_id: str,
    preserve_headings: bool = False,
) -> list[dict[str, Any]]:
    """Reduce tiny-block noise that degrades embedding quality.

    bge-m3 (and dense retrievers generally) embeds very short text
    near the centroid of the embedding space — exactly where short
    generic queries also land. Standalone ``section_header`` blocks
    ("Methods", "Discussion") and one-sentence ``text`` fragments
    therefore produce mid-score false positives across most queries
    rather than being harmless dead weight. Two passes here address
    the worst offenders:

    1. **Headers absorb forward.** Walk in order; accumulate
       consecutive ``section_header`` blocks; when the next non-header
       non-junk block appears, prepend the headers' text into its body
       (blank-line separated) and inherit the body block's type. The
       heading now embeds with semantic context instead of as a bare
       label; the resulting chunk's ``section_path`` stays the body
       block's value (which already names the heading).
    2. **Adjacent same-type small blocks merge.** Consecutive
       ``text``+``text`` or ``list``+``list`` blocks under identical
       ``section_path`` and ``page`` merge while combined length stays
       at or under :data:`_MERGE_TARGET_CHARS`. Tables, figures, and
       equations remain standalone — they either have useful
       standalone addressability or are content-rich enough that a
       short variant is still a meaningful retrieval anchor.

    Pass-through guarantees:

    - Junk blocks never merge with anything (would pollute kept
      content with frontmatter noise).
    - Pending headers immediately preceding a junk block flush as
      standalone — we don't fold meaningful headings into garbage.
    - After both passes, per-page block indices are renumbered and
      ``node_id`` is recomputed so the output list is self-consistent
      for downstream chunk INSERT. This is a one-time breaking change
      for ``node_id`` stability across the merge introduction; all
      papers need re-ingestion after this ships. Indices remain stable
      thereafter (the merge is deterministic on identical input).
    """
    if not blocks:
        return blocks

    # Pass 1: section_header absorption. Slide OCR assembles whole pages
    # downstream and redacts equations, so its headings must stay separate.
    pass1: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for block in blocks:
        btype = block.get("type", "")
        if btype == "section_header" and not preserve_headings:
            pending.append(block)
            continue
        if btype == "junk" or not pending:
            # Flush any pending headers as standalone — folding into
            # junk content would propagate frontmatter pollution into
            # the heading's semantic representation.
            pass1.extend(pending)
            pending = []
            pass1.append(block)
            continue
        header_text = "\n\n".join(h.get("text", "") for h in pending)
        merged = dict(block)
        merged["text"] = f"{header_text}\n\n{block.get('text', '')}".strip()
        pending = []
        pass1.append(merged)
    # Trailing headers with no following body — rare in practice (a
    # final heading just before EOF) but keep them standalone rather
    # than dropping content silently.
    pass1.extend(pending)

    # Pass 2: adjacent same-type small block merge.
    mergeable_types = {"text", "list"}
    pass2: list[dict[str, Any]] = []
    for block in pass1:
        if not pass2:
            pass2.append(block)
            continue
        prev = pass2[-1]
        btype = block.get("type", "")
        combined_len = (
            len(prev.get("text", ""))
            + len(block.get("text", ""))
            + 2  # blank-line separator added on merge
        )
        if (
            btype in mergeable_types
            and prev.get("type") == btype
            and block.get("section_path") == prev.get("section_path")
            and block.get("page") == prev.get("page")
            and combined_len <= _MERGE_TARGET_CHARS
        ):
            prev["text"] = f"{prev.get('text', '')}\n\n{block.get('text', '')}"
        else:
            pass2.append(block)

    # Renumber per-page block indices and rewrite ``node_id`` so the
    # (page, idx, node_id) triple stays self-consistent. When no
    # merges actually fired this is a no-op — the counter walks the
    # same sequence the original emitter walked.
    per_page_idx: dict[int, int] = {}
    for block in pass2:
        page = block.get("page", 0) or 0
        idx = per_page_idx.get(page, 0)
        per_page_idx[page] = idx + 1
        block["node_id"] = make_node_id(paper_id, page, idx)

    return pass2


_HEADING_PATTERN = re.compile(r"^(\d+[\.\s]\s*\S|[A-Z][A-Z\s]{2,}$)", re.MULTILINE)


def _fitz_page_texts(
    pdf: Path | bytes, *, preserve_blocks: bool = False
) -> tuple[list[tuple[int, str]], int, str | None]:
    """The fitz front half: open, per-page clean text, running-line strip.

    ``pdf`` is a file path or raw bytes — the ``web`` kind's PDF branch
    (gr510701) hands in response bytes, the ingest fallback a path.
    Returns ``(page_texts, total_pages, doc_title)``; ``doc_title`` is the
    PDF metadata title or ``None``. No OCR — an image-only page yields
    no entry.

    Plain callers get the cleaned text from ``get_text()``. Paper fallback
    requests blank lines between PDF blocks so it can filter OCR loops
    before chunking merges healthy and corrupt blocks.
    """
    import fitz

    if isinstance(pdf, bytes):
        doc = fitz.open(stream=pdf, filetype="pdf")
    else:
        doc = fitz.open(str(pdf))
    total_pages = doc.page_count
    doc_title = ((doc.metadata or {}).get("title") or "").strip() or None

    # Collect raw page texts. Block tuples are (x0, y0, x1, y1, text,
    # block_no, block_type); type 0 is text, 1 an image placeholder.
    page_texts: list[tuple[int, str]] = []
    for page_num in range(total_pages):
        page = doc[page_num]
        if preserve_blocks:
            blocks = [_clean_text(b[4]) for b in page.get_text("blocks") if b[6] == 0]
            text = "\n\n".join(b for b in blocks if b)
        else:
            text = _clean_text(page.get_text())
        if text:
            page_texts.append((page_num, text))
    doc.close()

    # Strip repeating headers/footers, then printed margin line numbers
    # (gr524015) — per page, only when the page's own pattern holds.
    page_texts = _strip_running_lines(page_texts, total_pages)
    page_texts = [
        (page_num, strip_margin_line_numbers(text)) for page_num, text in page_texts
    ]
    return page_texts, total_pages, doc_title


def extract_pdf_text(pdf: Path | bytes) -> tuple[str, str | None]:
    """Plain-text extraction via the fitz path — no Marker, no chunking.

    Shared door for callers that want a PDF's text, not paper blocks
    (gr510701: the ``web`` kind's ``application/pdf`` branch). Returns
    ``(text, title)`` — ``title`` from the PDF's own metadata, ``None``
    when absent. ``text`` is "" for an image-only (scanned) PDF.
    """
    page_texts, _pages, doc_title = _fitz_page_texts(pdf)
    return "\n\n".join(text for _n, text in page_texts), doc_title


def _fitz_fallback(pdf_path: Path, paper_id: str) -> list[dict[str, Any]]:
    """Fallback: extract and chunk text via fitz + recursive splitter.

    1. Extract per-block page text via ``page.get_text("blocks")`` —
       real text-block boundaries, joined with blank lines
       (:func:`_fitz_page_texts`)
    2. Strip repeating headers/footers and printed margin line numbers
    3. Strip OCR loops per block — a condemned stutter block never takes
       healthy neighbours down with it — then re-run the exact-copy
       passes on the rejoined page
    4. Chunk each page's text with ``precis.ingest.text_chunker``
    5. Classify chunks (heading detection)
    """
    page_texts, total_pages, _doc_title = _fitz_page_texts(
        pdf_path, preserve_blocks=True
    )

    # Chunk each page and build blocks
    blocks: list[dict[str, Any]] = []
    current_section: list[str] = []

    for page_num, text in page_texts:
        # Strip OCR loops per text block, BEFORE split_text can merge a
        # degenerate block with valid neighbours into one chunk —
        # condemning that merged chunk would drop the valid text too
        # (gr772145 review). The exact-copy passes then run once more on
        # the rejoined page so a verbatim run spanning block breaks (a
        # duplicated content stream) still collapses; those passes only
        # ever remove the matched run, never the neighbours.
        kept: list[str] = []
        for block_text in text.split("\n\n"):
            stripped = _strip_ocr_loops(block_text)
            if stripped:
                kept.append(stripped)
        text = _strip_exact_loops("\n\n".join(kept), strip_truncated_tail=False).strip()
        if not text:
            continue
        # split_text honors chunk_size by default but keeps single
        # un-splittable words whole; enforce_hard_max catches that
        # edge case (e.g., a no-space OCR run).
        chunks = enforce_hard_max(split_text(text))
        for idx, chunk in enumerate(chunks):
            block_type = "text"
            if _is_likely_heading(chunk):
                block_type = "section_header"
                current_section = [chunk]

            blocks.append(
                {
                    "node_id": make_node_id(paper_id, page_num, idx),
                    "page": page_num,
                    "type": block_type,
                    "text": chunk,
                    "section_path": list(current_section),
                    "bbox": None,
                    "embeddings": {},
                    "summaries": {},
                }
            )

    log.info(
        "fitz fallback: %d pages → %d chunks",
        total_pages,
        len(blocks),
    )
    return blocks


def _strip_running_lines(
    page_texts: list[tuple[int, str]], total_pages: int
) -> list[tuple[int, str]]:
    """Remove lines that repeat verbatim on ≥40% of pages (headers/footers).

    Works on the first and last 3 non-blank lines of each page. Blank
    lines — the separators :func:`_fitz_page_texts` inserts between text
    blocks — must not consume candidate slots: a three-block header's
    third line would fall outside the window and survive (gr772145
    review).
    """
    if total_pages < 3:
        return page_texts

    threshold = total_pages * 0.4
    line_pages: dict[str, set[int]] = {}

    for page_num, text in page_texts:
        lines = [ln for ln in text.split("\n") if ln.strip()]
        candidates = lines[:3] + lines[-3:]
        for line in candidates:
            line = line.strip()
            if 3 < len(line) <= 120:
                line_pages.setdefault(line, set()).add(page_num)

    repeating = {ln for ln, pages in line_pages.items() if len(pages) >= threshold}
    if not repeating:
        return page_texts

    log.debug("Stripping %d repeating header/footer lines", len(repeating))
    result: list[tuple[int, str]] = []
    for page_num, text in page_texts:
        lines = [ln for ln in text.split("\n") if ln.strip() not in repeating]
        cleaned = "\n".join(lines).strip()
        if cleaned:
            result.append((page_num, cleaned))
    return result


# Printed margin line numbers (gr524015): preprint/redline PDFs carry a
# per-line integer in the margin. Extraction lands it as a bare-integer
# line or as an integer token at a line's edge separated from the text
# by whitespace — glued forms ("text12", "12text") are deliberately not
# candidates; the ruling strips only the clear, whitespace-separated
# pattern. Applied only when building chunk text: the raw PDF/extraction
# stays the stored source of truth so quotes and anchors still resolve.
_BARE_MARGIN_NUM_RE = re.compile(r"\d+")
_LEAD_MARGIN_NUM_RE = re.compile(r"^(\d+)\s")
_TRAIL_MARGIN_NUM_RE = re.compile(r"\s(\d+)$")
_LEAD_MARGIN_NUM_CUT_RE = re.compile(r"^(\s*)\d+\s+")
_TRAIL_MARGIN_NUM_CUT_RE = re.compile(r"\s+\d+\s*$")

#: Numbered lines needed before a page counts as margin-numbered — keeps
#: short numbered lists, tables and references out.
_MARGIN_NUM_MIN_LINES = 8
#: Share of consecutive token diffs that must be +1 (every-line
#: numbering) or +5 (every-5th numbering) — "mostly increasing"
#: tolerates the odd OCR gap or missed line.
_MARGIN_NUM_STEP_SHARE = 0.6
#: The numbered lines must span this share of the page's non-empty
#: lines — margin numbering runs edge to edge; a contiguous numbered
#: run inside a longer page is a list or table column, not a margin.
_MARGIN_NUM_SPAN_SHARE = 0.5


def _edge_margin_tokens(line: str) -> tuple[int | None, int | None]:
    """``line``'s ``(leading, trailing)`` edge-integer tokens.

    A bare-integer line counts on both edges — wrapped extraction often
    lands the margin number on its own line beside its text line, with
    the side it came from unknown.
    """
    s = line.strip()
    if not s:
        return (None, None)
    if _BARE_MARGIN_NUM_RE.fullmatch(s):
        return (int(s), int(s))
    lead = int(m.group(1)) if (m := _LEAD_MARGIN_NUM_RE.match(s)) else None
    trail = int(m.group(1)) if (m := _TRAIL_MARGIN_NUM_RE.search(s)) else None
    return (lead, trail)


def _margin_run(lines: list[str]) -> tuple[bool, set[int]] | None:
    """The margin-number run of ``lines`` as ``(is_leading, member line
    indices)``, else ``None``.

    Each side is scored on its own: at least ``_MARGIN_NUM_MIN_LINES``
    lines carry a token there, the token values are mostly increasing
    by 1 or by 5, and the numbered lines span most of the page rather
    than one contiguous run — the span and the page length both count
    non-blank lines, so the blank separators between text blocks cannot
    widen the span. When both sides qualify the busier side wins; when
    neither does the page is not margin-numbered — tables, equations,
    numbered lists, references. A member's token sits within +1 or +5
    of a neighbour in its side's sequence, so a stray edge number off
    the run keeps its line.
    """
    non_empty = sum(1 for ln in lines if ln.strip())
    best: tuple[int, bool, set[int]] | None = None
    for leading in (True, False):
        edge = 0 if leading else 1
        marked = [
            (i, v)
            for i, ln in enumerate(lines)
            if (v := _edge_margin_tokens(ln)[edge]) is not None
        ]
        if len(marked) < _MARGIN_NUM_MIN_LINES:
            continue
        diffs = [b - a for a, b in itertools.pairwise(v for _, v in marked)]
        if sum(1 for d in diffs if d in (1, 5)) / len(diffs) < _MARGIN_NUM_STEP_SHARE:
            continue
        # Count only non-blank lines, like ``non_empty``: the blank
        # separators between text blocks would otherwise inflate the
        # numerator and pass a short numbered list as an edge-to-edge
        # margin run (gr772145 review).
        span = sum(1 for ln in lines[marked[0][0] : marked[-1][0] + 1] if ln.strip())
        if span / max(non_empty, 1) < _MARGIN_NUM_SPAN_SHARE:
            continue
        members = {
            i
            for j, (i, v) in enumerate(marked)
            if (j and v - marked[j - 1][1] in (1, 5))
            or (j + 1 < len(marked) and marked[j + 1][1] - v in (1, 5))
        }
        if best is None or len(marked) > best[0]:
            best = (len(marked), leading, members)
    if best is None:
        return None
    return (best[1], best[2])


def _strip_margin_token(line: str, leading: bool) -> str | None:
    """``line`` minus its margin-number token on the run's side;
    ``None`` when the line was nothing but the token (dropped rather
    than left as a blank line)."""
    if _BARE_MARGIN_NUM_RE.fullmatch(line.strip()):
        return None
    if leading:
        return _LEAD_MARGIN_NUM_CUT_RE.sub(r"\1", line, count=1)
    return _TRAIL_MARGIN_NUM_CUT_RE.sub("", line)


def strip_margin_line_numbers(text: str) -> str:
    """Drop printed margin line numbers from one page's text.

    Strips only tokens that belong to the detected margin run — an
    integer within +1 or +5 of its sequence neighbour on the page's
    numbered side (:func:`_margin_run`), which is chosen once per page.
    A line's other numbers survive, so continuation quantities
    ("n = 12", "Fig. 3") keep their digits. Pure: the caller keeps the
    raw; a page without the pattern is returned unchanged. A re-ingest
    of an old paper can break finding quotes that included a margin
    number.
    """
    lines = text.split("\n")
    run = _margin_run(lines)
    if run is None:
        return text
    leading, members = run
    out: list[str] = []
    for i, ln in enumerate(lines):
        if i in members:
            if kept := _strip_margin_token(ln, leading):
                out.append(kept)
        else:
            out.append(ln)
    return "\n".join(out)


def _strip_margin_line_numbers_blocks(
    blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Margin-number strip for the block-based (Marker) path.

    Detects per page — blocks carry their assigned ``page`` — then
    strips each qualifying page's block lines. Pages are estimates
    (:func:`_assign_pages`), which is fine: they are only a grouping
    key for the pattern check. Idempotent, so already-stripped fitz
    blocks pass through untouched.
    """
    by_page: dict[Any, list[dict[str, Any]]] = {}
    for block in blocks:
        by_page.setdefault(block.get("page") or 0, []).append(block)
    for page_blocks in by_page.values():
        page_lines = [
            ln for b in page_blocks for ln in str(b.get("text") or "").split("\n")
        ]
        run = _margin_run(page_lines)
        if run is None:
            continue
        leading, members = run
        idx = 0
        for b in page_blocks:
            text = b.get("text") or ""
            kept: list[str] = []
            for ln in text.split("\n"):
                if idx in members:
                    if stripped := _strip_margin_token(ln, leading):
                        kept.append(stripped)
                else:
                    kept.append(ln)
                idx += 1
            b["text"] = "\n".join(kept)
    return blocks


def _is_likely_heading(text: str) -> bool:
    """Heuristic: short single-line text that looks like a section heading."""
    if "\n" in text or len(text) > 120 or len(text) < 3:
        return False
    # ALL CAPS (but not just an abbreviation)
    if text == text.upper() and len(text) > 5 and not text.endswith("."):
        return True
    # Numbered heading: "1. Introduction", "2 Methods", "3.1 Results"
    if re.match(r"^\d+[\.\d]*[\.\s]\s*[A-Z]", text) and not text.endswith("."):
        return True
    return False
