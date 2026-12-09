"""Concept declarations on the shared Content doors.

A concept is a node of the knowledge graph: its name is the title and its
definition is the text. Mastery and review state are not written here.
"""

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class ConceptHandler(ContentHandler):
    """A named idea with a definition, tags and typed links to other concepts."""

    type = "concept"
    code = "cn"
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Concept",
        description=(
            "A node of the knowledge graph: the title is the concept's name and "
            "the text its definition, with tags and typed links "
            "(has-prerequisite, analogy-of, contrasts-with) to other concepts."
        ),
        supports_get=True,
        supports_put=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
