"""Python addresses, normalized content references and call-local rendering roots."""

from __future__ import annotations

import hashlib
import re
import textwrap
from contextvars import ContextVar
from dataclasses import dataclass

from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
from precis.python_index.types import ModuleIndex, RepoIndex, Symbol


@dataclass(frozen=True, slots=True)
class _ParsedId:
    """Components of an address string accepted by `get`.

    Exactly one of `file`, `qualname` is non-None (or both are None for
    a bare alias). `start_line` / `end_line` hold the optional Track A
    line range; `block_selector` holds the Track B selector text (e.g.
    a method or `Class.method` on a file id, or a `~<param>` name on a
    `::` qualname id). At most one of (line range, block
    selector) is set.
    """

    alias: str
    file: str | None = None
    qualname: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    block_selector: str | None = None
    content_hash: str | None = None


_LINE_RANGE_RE = re.compile(r"^L(\d+)(?:-L?(\d+))?$")


def _parse_id(raw: str) -> _ParsedId:
    """Parse an address string. Raises BadInput on syntactic problems."""
    if not raw:
        raise BadInput("empty id", next='get {"path": "python/get"}')

    content_hash = None
    base_hash, at, digest = raw.rpartition("@")
    if at and re.fullmatch(r"[0-9a-fA-F]{8}", digest):
        raw, content_hash = base_hash, digest.lower()

    # Split off the trailing `~SELECTOR` if present. We keep splitting
    # before `::` and `/` because those separators only matter on the
    # alias-side base.
    base, sep, raw_selector = raw.partition("~")
    selector: str | None = raw_selector if sep else None

    # Symbol address: `<alias>::<qualname>`. A `~<name>` selector names
    # a param of that symbol (the params view's drill-down — gr520905).
    if "::" in base:
        alias, qn = base.split("::", 1)
        if not alias or not qn:
            raise BadInput(
                f"malformed id {raw!r}: expected '<alias>::<qualname>'",
                next='get {"path": "python/get", "id": "myrepo::pkg.mod.Symbol"}',
            )
        return _ParsedId(
            alias=alias, qualname=qn, block_selector=selector, content_hash=content_hash
        )

    # File or alias address.
    if "/" in base:
        alias, file = base.split("/", 1)
        if not alias:
            raise BadInput(
                f"malformed id {raw!r}: missing alias before '/'",
                next='get {"path": "python/get"} to list known aliases',
            )
        # `<alias>/` (trailing slash, no file) — treat as alias.
        if not file:
            return _ParsedId(alias=alias)
    else:
        alias, file = base, None

    # The first .py segment ends the file path. Remaining segments are
    # local symbol components; extensionless scripts retain ~ selectors.
    if file:
        segments = file.split("/")
        boundary = next(
            (i for i, part in enumerate(segments) if part.endswith(".py")), None
        )
        if boundary is not None and boundary + 1 < len(segments):
            local = segments[boundary + 1 :]
            if not all(local):
                raise BadInput(
                    "empty Python symbol segment", next="use repo/file.py/Class/method"
                )
            file = "/".join(segments[: boundary + 1])
            if selector is not None:
                # Canonical symbol + ~param is resolved after index lookup.
                local[-1] += "~" + selector
            selector = ".".join(local)

    parsed_start: int | None = None
    parsed_end: int | None = None
    block_sel: str | None = None
    if selector is not None:
        m = _LINE_RANGE_RE.match(selector)
        if m:
            parsed_start = int(m.group(1))
            parsed_end = int(m.group(2)) if m.group(2) else parsed_start
            if parsed_end < parsed_start:
                raise BadInput(
                    f"line range {selector!r} has end < start",
                    next=f"{render_verb('get', 'python', id=f'{alias}/{file}~L{parsed_end}-L{parsed_start}')}",
                )
        else:
            # Track B local symbol selector — interpreted by the handler
            # against the file's symbol table.
            block_sel = selector

    return _ParsedId(
        alias=alias,
        file=file,
        start_line=parsed_start,
        end_line=parsed_end,
        block_selector=block_sel,
        content_hash=content_hash,
    )


def format_id(parsed: _ParsedId) -> str:
    """Format canonical file/symbol components, preserving legacy selectors."""
    base = parsed.alias
    if parsed.qualname is not None:
        base = qualname_id(parsed.alias, parsed.qualname)
    elif parsed.file is not None:
        base += "/" + parsed.file
        if parsed.block_selector is not None:
            base += (
                "/" + parsed.block_selector.replace(".", "/")
                if parsed.file.endswith(".py")
                else "~" + parsed.block_selector
            )
    if parsed.start_line is not None:
        base += f"~L{parsed.start_line}-L{parsed.end_line}"
    if parsed.qualname is not None and parsed.block_selector is not None:
        base += "~" + parsed.block_selector
    if parsed.content_hash is not None:
        base += "@" + parsed.content_hash
    return base


indexed_repos: ContextVar[dict[str, RepoIndex] | None] = ContextVar(
    "python_address_roots", default=None
)
resolution_notes: ContextVar[list[str] | None] = ContextVar(
    "python_reference_notes", default=None
)


def symbol_id(alias: str, sym: Symbol, mod: ModuleIndex | str) -> str:
    """One formatter for repo/file.py/local/symbol addresses."""
    module = mod.qualname if isinstance(mod, ModuleIndex) else mod
    local = sym.qualname.removeprefix(module + ".") if sym.kind != "module" else ""
    return format_id(_ParsedId(alias, file=sym.file, block_selector=local or None))


def qualname_id(alias: str, qualname: str, idx: RepoIndex | None = None) -> str:
    """Resolve a presentation qualname without I/O or warming a root."""
    indexes = indexed_repos.get() or {}
    idx = idx or indexes.get(alias)
    if idx is not None and (sym := idx.symbol(qualname)) is not None:
        mod = idx.file(sym.file)
        assert mod is not None
        return symbol_id(alias, sym, mod)
    if idx is not None:
        parts = qualname.split(".")
        for boundary in range(len(parts) - 1, 0, -1):
            if (mod := idx.module(".".join(parts[:boundary]))) is not None:
                return format_id(
                    _ParsedId(
                        alias, file=mod.file, block_selector=".".join(parts[boundary:])
                    )
                )
    for other_alias, other in indexes.items():
        if (sym := other.symbol(qualname)) is not None:
            mod = other.file(sym.file)
            assert mod is not None
            return symbol_id(other_alias, sym, mod)
    return f"{alias}::{qualname}"


def normalized_source(sym: Symbol, mod: ModuleIndex) -> str:
    lines = (mod.source or "").splitlines()
    source = textwrap.dedent("\n".join(lines[sym.start_line - 1 : sym.end_line]))
    return "\n".join(line.rstrip() for line in source.splitlines()).rstrip()


def symbol_hash(sym: Symbol, mod: ModuleIndex) -> str:
    return hashlib.sha256(normalized_source(sym, mod).encode("utf-8")).hexdigest()[:8]


def symbol_snippet(sym: Symbol, mod: ModuleIndex) -> str:
    return next(
        (
            line.strip()[:80]
            for line in normalized_source(sym, mod).splitlines()
            if re.match(r"\s*(?:async\s+def|def|class)\s", line)
        ),
        "",
    )


def snippet_key(snippet: str) -> str:
    """Signature fallback ignores only the declared name to survive renames."""
    return re.sub(r"^((?:async\s+)?def|class)\s+\w+", r"\1 <name>", snippet.strip())


def reference(alias: str, sym: Symbol, mod: ModuleIndex) -> str:
    return f"{symbol_id(alias, sym, mod)}@{symbol_hash(sym, mod)} · {symbol_snippet(sym, mod)}"


def reference_for(
    alias: str, qualname: str, idx: RepoIndex | None = None
) -> str | None:
    idx = idx or (indexed_repos.get() or {}).get(alias)
    if idx is None or (sym := idx.symbol(qualname)) is None:
        return None
    mod = idx.file(sym.file)
    assert mod is not None
    return reference(alias, sym, mod)
