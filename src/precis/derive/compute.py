"""Storage-free artifact adapters over the existing computations."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from precis.derive.policy import DerivePolicy
from precis.embedder import Embedder
from precis.utils.numerics import extract_numerics_wide


@dataclass(frozen=True)
class Source:
    """The exact wording and content revision captured before computation."""

    title: str
    text: str
    type: str
    hash: bytes


@dataclass(frozen=True)
class Context:
    """Only document inputs used by keyword extraction and the summary prompt."""

    doc_card: str = ""
    abbrevs: dict[str, str] = field(default_factory=dict)
    section_path: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    numerics: list[str] = field(default_factory=list)
    cited_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class KeywordResult:
    """Complete keyword storage group, including quantity spellings."""

    terms: list[str]
    numbers: list[Decimal]


class ModelClient(Protocol):
    """The completion seam shared by the router and deterministic test clients."""

    def complete(self, messages: list[dict[str, str]]) -> Any: ...


def vector(source: Source, policy: DerivePolicy, embed: Embedder) -> list[float] | None:
    """Embed precisely the same body input as a Content write."""
    if not policy.eligible("vector", source.text):
        return None
    text = "\n\n".join(value for value in (source.title, source.text) if value)
    vectors = embed.embed([text])
    if len(vectors) != 1:
        raise ValueError("Return one vector per text from embed")
    return vectors[0]


_NUMBER = re.compile(r"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$")


def keyword(
    source: Source,
    body_vector: list[float],
    policy: DerivePolicy,
    embed: Embedder,
    *,
    context: Context = Context(),
) -> KeywordResult | None:
    """Retain RAKE/cosine ranking and the copy's exact numeric projection."""
    from precis.derive.keywords import extract_chunk_keywords

    if not policy.eligible("keyword", source.text):
        return None
    rich = extract_chunk_keywords(
        chunk_text=source.text,
        chunk_embedding=body_vector,
        abbrevs=context.abbrevs,
        embedder=embed,
    )
    numerics = extract_numerics_wide(source.text)
    terms = {(item.get("short") or item["long"]).strip().lower() for item in rich}
    terms.discard("")
    terms.update(numerics)
    return KeywordResult(
        terms=sorted(terms),
        numbers=[Decimal(n) for n in numerics if _NUMBER.fullmatch(n)],
    )


def summary(
    source: Source, context: Context, policy: DerivePolicy, model: ModelClient
) -> str | None:
    """Generate llm-v1 with the existing numeric bypass and contract repairs."""
    from precis.derive.summary_generate import _gen
    from precis.derive.summary_prompt import (
        NUMERIC_DUMP_TAG,
        GistRejectedError,
        _Claimed,
        _contract_gate,
        _is_numeric_dump,
        build_messages,
    )
    from precis.utils.llm.router import run_scope

    if not policy.eligible("summary", source.text):
        return None
    if _is_numeric_dump(source.text):
        return NUMERIC_DUMP_TAG
    claim = _Claimed(
        chunk_id=0,
        ref_id=0,
        ord=0,
        chunk_kind=source.type,
        text=source.text,
        section_path=context.section_path,
        keywords=context.keywords,
        numerics=context.numerics,
        ref_kind=source.type,
        title=source.title,
        cited_ids=context.cited_ids,
    )
    messages = build_messages(
        claim, doc_card=context.doc_card, summary_noun=policy.summary_noun
    )
    with run_scope():
        result = _gen(model, messages, claim=claim, gate=_contract_gate(claim))
    if result.summary is None:
        raise GistRejectedError(result.reason or "Summary generation interrupted")
    return result.summary
