"""Why a ``run_slice`` session ended unclean, decided once (gr8888086).

The poll used to derive "the session declared a denied write" in one
place, "the lane could not write ``.git``" in a second, and hand the
outcome record only the diff-based deny check — so the retry, the deny cap
and the stored outcome could each tell a different story about the same
run. :func:`classify` reads the session's final text, the push record and
the node class once; the failure text, the attempt-free retry, the
``deny_blocked`` cap stamp and the ``meta.outcome`` record all read the
:class:`TerminalCause` it returns.

A deny classification needs a declared WRITE TARGET among the brief's deny
paths, read from structure, not prose:

* the source: only the session's own final message (the adapter's parse
  says whether its text is authored,
  :class:`._slice_adapters.SessionMessage`), never vendor error text,
  whatever the exit code;
* the grammar the deny section teaches: a first line ``blocked: <paths>``
  or ``blocked: <paths> — <why>``. The declaration is the text before the
  why (a dash, ellipsis, colon or semicolon) and counts only when it is a
  bare path list. Nothing in the why is read;
* the legacy gr813009 prose, in a sentence that connects a required
  change to a write restriction: only a path list the restriction
  directly qualifies (``AGENTS.md, which this lane may not write``,
  ``may not write AGENTS.md``, ``a lane that may edit src/foo.py``).

The classifier refuses to guess beyond that: a write verb's object
elsewhere in the text, a negated edit ("I did not edit AGENTS.md"), a
path named as a command ("`scripts/test` would not run"), and a
``blocked:`` line whose declaration carries any word that is not a path
declare nothing. A missed declaration costs a rung of the ladder; a false
one asks a human and hides the Git-writable retry."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Literal

#: The cause kinds. ``deny``: the session declared it needs a write its
#: lane may not make — the same on every lane, so the tick asks at once.
#: ``git_failed``: an empty push after a reported fetch or rebase failure —
#: a counted attempt. ``git_readonly``: an empty push after a refused
#: commit on a lane that cannot write ``.git`` — attempt-free, the retry
#: needs a Git-writable lane.
CauseKind = Literal["deny", "git_failed", "git_readonly"]

#: ``meta.attempt_free`` value of a ``git_readonly`` cause.
GIT_READONLY = "git-readonly"

_DENY_BLOCK_MARKER = re.compile(r"blocked\s*:\s*", re.IGNORECASE)

#: Legacy handoffs must connect a required change to a write restriction.
_REQUIRED_DENIED_WRITE = re.compile(
    r"\b(?:corrections?|changes?|edits?|fix(?:es)?|work)\b"
    r"\s+(?:it\s+)?(?:needs?|requires?|must)\b"
    r".*?\bmay\s+not\s+(?:write|edit|touch|create|delete|modify)\b"
    r"|\bneeds?\s+(?:a|another)\s+lane\s+that\s+may\s+(?:edit|write|touch)\b",
    re.IGNORECASE,
)

#: A token that could name a repo path: a backticked span first (the deny
#: list's own spelling), then a bare path token — one carrying a ``/``, a
#: bare dotted name (``AGENTS.md``) or a dotfile. Glob metachars are kept:
#: a session quoting the glob itself (``.claude/**``) still hits (mirrors
#: ``plans.route._PATH_TOKEN``).
_DECLARED_TOKEN = re.compile(
    r"`([^`\n]+)`"
    r"|([A-Za-z0-9_.$~*+-]*(?:/[A-Za-z0-9_.$~*+-]+)+"
    r"|[A-Za-z0-9_-]+\.[A-Za-z]{1,5}"
    r"|\.[A-Za-z0-9][A-Za-z0-9_.-]*)"
)

#: What may sit between the paths of a path list.
_LIST_SEP = re.compile(r"\s*(?:,|&|\band\b|\bor\b)\s*|\s+", re.IGNORECASE)

#: Where a ``blocked:`` line's declaration ends and its why begins: the
#: taught dash, a hyphen pair, an ellipsis, a colon or a semicolon.
_WHY_SEP = re.compile(r"\s+(?:—|–|--|-)\s+|\s*(?:\.\.\.|…)\s*|[:;]\s")

#: A deny restriction directly qualifying the path list before it:
#: ``AGENTS.md, which this lane may not write``.
_RESTRICTION_AFTER = re.compile(
    r"\s*,?\s*(?:which|that)\s+(?:[\w-]+\s+){0,3}?(?:may|can|must)\s*(?:not|n't)"
    r"\s+(?:write|edit|touch|create|delete|modify|change)\b",
    re.IGNORECASE,
)

#: A write grant or restriction whose object is the path list right after
#: it, bare or after a dash or colon: ``may not write AGENTS.md``,
#: ``may not write — `.claude/**`, `AGENTS.md` ``, ``a lane that may
#: edit src/foo.py``.
_RESTRICTION_BEFORE = re.compile(
    r"(?:\b(?:may|can|must)\s*(?:not|n't)\s+|\blane\s+that\s+may\s+)"
    r"(?:write|edit|touch|create|delete|modify|change)"
    r"(?:\s+(?:to|the|files?|paths?))*\s*[—–:-]?\s*$",
    re.IGNORECASE,
)


def _token_text(m: re.Match[str]) -> str:
    # Keep a leading dot and any glob metachars (``.claude/**`` hits its
    # own glob); edge punctuation is wrap, not path.
    return (m.group(1) or m.group(2)).strip(" \t`'\"()[]{}<>").rstrip(".,;:/")


def _path_list(text: str, pos: int = 0) -> tuple[list[str], int]:
    """The path tokens ``text`` holds from ``pos`` on, up to the first
    word that is not one, and where the list ends."""
    out: list[str] = []
    end = pos
    while True:
        while (sep := _LIST_SEP.match(text, pos)) and sep.end() > pos:
            pos = sep.end()
        tok = _DECLARED_TOKEN.match(text, pos)
        if tok is None:
            return out, end
        out.append(_token_text(tok))
        pos = end = tok.end()


def _marker_targets(line: str) -> list[str]:
    """The write targets a ``blocked:`` line (marker stripped) declares:
    the declaration before its why, and only when it is a bare path list
    (``blocked: <paths> — <why>``, or ``blocked: <paths>``). Nothing in
    the why counts, and a declaration with any word that is not a path
    declares nothing."""
    declaration = _WHY_SEP.split(line, maxsplit=1)[0]
    found, end = _path_list(declaration)
    return [] if declaration[end:].strip(" \t.,;") else found


def _restricted_paths(sentence: str) -> list[str]:
    """The path lists a legacy sentence qualifies with the lane's write
    restriction, directly before (``X, which this lane may not write``)
    or directly after (``may not write X``, ``a lane that may edit X``)."""
    found: list[str] = []
    pos = 0
    for tok in _DECLARED_TOKEN.finditer(sentence):
        if tok.start() < pos:
            continue
        paths, pos = _path_list(sentence, tok.start())
        if _RESTRICTION_AFTER.match(sentence, pos) or _RESTRICTION_BEFORE.search(
            sentence, 0, tok.start()
        ):
            found += paths
    return found


def declared_write_targets(
    result: str | None, deny_paths: tuple[str, ...]
) -> list[str]:
    """The deny paths a session's final text declares it needs to write
    (gr813009, narrowed by gr8888086): sorted, at most 20."""
    first, _, _ = (result or "").lstrip().partition("\n")
    marker = _DENY_BLOCK_MARKER.match(first)
    if marker:
        tokens = _marker_targets(first[marker.end() :])
    else:
        tokens = [
            token
            for sentence in re.split(r"(?<=[.!?])\s+|\n", result or "")
            if _REQUIRED_DENIED_WRITE.search(sentence)
            for token in _restricted_paths(sentence)
        ]
    out = {
        token
        for token in tokens
        if token
        and not token.startswith("<")
        and any(
            fnmatch.fnmatchcase(token, glob) or fnmatch.fnmatchcase(token + "/", glob)
            for glob in deny_paths
        )
    }
    return sorted(out)[:20]


@dataclass(frozen=True)
class TerminalCause:
    """The one classified reason a session's end is a failure, or none
    (``kind is None``). ``paths`` are the declared deny write targets of a
    ``deny`` cause."""

    kind: CauseKind | None = None
    paths: tuple[str, ...] = ()

    @property
    def failure(self) -> str | None:
        """The failure text the summary and the job's failure reason use."""
        if self.kind == "deny":
            return "declared the work needs path(s) its lane may not write: " + (
                ", ".join(f"`{p}`" for p in self.paths)
            )
        if self.kind == "git_failed":
            return "reported a fetch or rebase failure with an empty push"
        if self.kind == "git_readonly":
            return "reported a blocked Git write with an empty push"
        return None

    @property
    def deny_cap(self) -> list[str]:
        """What the failed job stamps as ``meta.deny_blocked``: the tick
        asks at once instead of climbing the lane ladder."""
        return list(self.paths) if self.kind == "deny" else []

    @property
    def attempt_free(self) -> str | None:
        """``meta.attempt_free``: the lane, not the task, failed."""
        return GIT_READONLY if self.kind == "git_readonly" else None

    @property
    def git(self) -> bool:
        return self.kind in ("git_failed", "git_readonly")

    @property
    def outcome_denied(self) -> str | None:
        """The declared-deny text ``build_outcome(deny=...)`` records as
        ``outcome: deny`` with ``gate_pass`` false."""
        return self.failure if self.kind == "deny" else None


def classify(
    result: str | None,
    *,
    deny_paths: tuple[str, ...],
    is_error: bool,
    authored: bool,
    vanished: bool,
    human_only: bool,
    exempt: bool,
    empty_push: bool,
    git_blocked: bool,
    commit_blocked: bool,
    git_retry_ok: bool,
    withheld: tuple[str, ...] = (),
) -> TerminalCause:
    """The terminal cause of one finished session.

    * ``deny`` — the session's own final message (``authored``) declares
      a write target among ``deny_paths`` (:func:`declared_write_targets`),
      whatever the exit code or the process-error bit (Kimi marks its
      assistant message an error on any non-zero exit). Not for vendor
      error text, a vanished tree, a human-only diff hit (its own stamp)
      or an ``exempt`` node: a verdict, a generator, a reviewer or a
      document node may name the paths the builder will need. A declared
      deny wins over a Git failure on the same report: no rung changes
      it.
    * ``git_readonly`` — ``empty_push``, a refused commit
      (``commit_blocked``), no process error and ``git_retry_ok``: the
      caller's conditions for a Git-writable retry (a non-pushing adapter,
      a code node, no other fault). It wins over a fetch failure in the
      same report: the read-only ``.git`` explains both.
    * ``git_failed`` — ``empty_push`` and a reported fetch or rebase
      failure (``git_blocked``).

    ``withheld`` drops a declared path carrying a credential name that
    could not be redacted."""
    if authored and not (vanished or human_only or exempt):
        paths = tuple(
            p
            for p in declared_write_targets(result, deny_paths)
            if not any(name in p for name in withheld)
        )
        if paths:
            return TerminalCause("deny", paths)
    if empty_push and commit_blocked and git_retry_ok and not is_error:
        return TerminalCause("git_readonly")
    if empty_push and git_blocked:
        return TerminalCause("git_failed")
    return TerminalCause()
