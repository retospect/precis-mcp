"""Result policy, independent of queue scheduling and storage declarations."""

from dataclasses import dataclass

from precis.utils.llm.router import Tier


@dataclass(frozen=True)
class DerivePolicy:
    """Generic prose limits; lengths are inclusive, None means unbounded."""

    vector: bool = True
    keyword: bool = True
    summary: bool = True
    vector_min: int = 0
    vector_max: int | None = None
    keyword_min: int = 150
    keyword_max: int | None = None
    summary_min: int = 200
    summary_max: int | None = 16000
    summary_noun: str = "document"
    model_tier: Tier = Tier.SMALL

    def eligible(self, artifact: str, text: str) -> bool:
        """Apply the artifact's enablement and inclusive text limits."""
        enabled = getattr(self, artifact)
        minimum = getattr(self, f"{artifact}_min")
        maximum = getattr(self, f"{artifact}_max")
        return bool(
            enabled
            and len(text) >= minimum
            and (maximum is None or len(text) <= maximum)
        )


GENERIC = DerivePolicy()
_NONE = DerivePolicy(vector=False, keyword=False, summary=False)
_VECTOR = DerivePolicy(keyword=False, summary=False)
TYPE_POLICIES = {
    "references": _NONE,
    "scan_geometry": _NONE,
    "paper_note": _NONE,
    "field": _NONE,
    "table": _VECTOR,
    "figure": _VECTOR,
    "equation": _VECTOR,
    "tag": _VECTOR,
    "card_*": _VECTOR,
}


def for_type(slug: str) -> DerivePolicy:
    """Prefer a registered handler's declaration, then the explicit skips."""
    from precis.content import registry

    if slug in registry.entries():
        return registry.handler_class(slug).derive_policy
    return TYPE_POLICIES.get(
        slug, TYPE_POLICIES["card_*"] if slug.startswith("card_") else GENERIC
    )
