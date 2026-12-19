"""Precis wrapper plugins by public package name.

:data:`KINDS` is the built-in table. A kind that ships in a plugin package
(``pcb`` in ``precis-pcb``, ``se`` in ``precis-se``) lists its call-form
wrapper class in the ``precis.mcpd_kinds`` entry-point group, name to class::

    [project.entry-points."precis.mcpd_kinds"]
    pcb = "precis_pcb.mcpd:Pcb"

and :func:`all_kinds` merges both for the host. A built-in entry always wins
a clash, so a plugin cannot replace a core kind's wrapper; a plugin that
fails to load is logged and skipped.

Content wrappers live beside legacy wrappers as ``<kind>_core``. Selection
happens at host construction through core_kind_for, the runtime's predicate;
KINDS stays the legacy inventory for its existing parity and plugin checks.
"""

from .agentlog import Agentlog
from .alert import Alert
from .alias import Alias
from .anki import Anki
from .cad import Cad
from .cfp import Cfp
from .checklist import Checklist
from .chem import Chem
from .citation import Citation
from .component import Component
from .concept import Concept
from .conv import Conv
from .datasheet import Datasheet
from .draft import Draft
from .edgar import Edgar
from .email import Email
from .estimate import Estimate
from .figure import Figure
from .finding import FindingKind
from .fleet import Fleet
from .folder import Folder
from .gripe import Gripe
from .gtd import Gtd
from .handle import Handle
from .job import Job
from .learning import Learning
from .llm import Llm
from .machine import Machine
from .make import Make
from .markdown import Markdown
from .material import Material
from .math import Math
from .md import Md
from .measure import Measure
from .memory import Memory
from .mermaid import Mermaid
from .message import Message
from .news import News
from .oracle import Oracle
from .orcid import Orcid
from .paper import Paper
from .part import Part
from .patent import Patent
from .pathway import Pathway
from .perplexity_reasoning import PerplexityReasoning
from .perplexity_research import PerplexityResearch
from .plaintext import Plaintext
from .plan import Plan
from .pres import Pres
from .profile import Profile
from .protein import Protein
from .provenance import Provenance
from .python import Python
from .quest import Quest
from .random import Random
from .route import Route
from .rxn import Rxn
from .schema import Schema
from .semanticscholar import Semanticscholar
from .skill import Skill
from .structure import Structure
from .tag import Tag
from .taxon import Taxon
from .tex import Tex
from .todo import Todo
from .web import Web
from .websearch import Websearch
from .wikipedia import Wikipedia
from .youtube import Youtube

KINDS = {
    "agentlog": Agentlog,
    "alert": Alert,
    "alias": Alias,
    "anki": Anki,
    "cad": Cad,
    "cfp": Cfp,
    "checklist": Checklist,
    "chem": Chem,
    "citation": Citation,
    "component": Component,
    "concept": Concept,
    "conv": Conv,
    "datasheet": Datasheet,
    "draft": Draft,
    "edgar": Edgar,
    "email": Email,
    "estimate": Estimate,
    "figure": Figure,
    "finding": FindingKind,
    "fleet": Fleet,
    "folder": Folder,
    "gripe": Gripe,
    "gtd": Gtd,
    "handle": Handle,
    "job": Job,
    "learning": Learning,
    "llm": Llm,
    "machine": Machine,
    "make": Make,
    "markdown": Markdown,
    "material": Material,
    "math": Math,
    "md": Md,
    "measure": Measure,
    "memory": Memory,
    "mermaid": Mermaid,
    "message": Message,
    "news": News,
    "oracle": Oracle,
    "orcid": Orcid,
    "paper": Paper,
    "part": Part,
    "patent": Patent,
    "pathway": Pathway,
    "perplexity-reasoning": PerplexityReasoning,
    "perplexity-research": PerplexityResearch,
    "plaintext": Plaintext,
    "plan": Plan,
    "pres": Pres,
    "profile": Profile,
    "protein": Protein,
    "provenance": Provenance,
    "python": Python,
    "quest": Quest,
    "random": Random,
    "route": Route,
    "rxn": Rxn,
    "schema": Schema,
    "semanticscholar": Semanticscholar,
    "skill": Skill,
    "structure": Structure,
    "tag": Tag,
    "taxon": Taxon,
    "tex": Tex,
    "todo": Todo,
    "web": Web,
    "websearch": Websearch,
    "wikipedia": Wikipedia,
    "youtube": Youtube,
}


#: The entry-point group of plugin wrapper classes.
MCPD_KINDS_GROUP = "precis.mcpd_kinds"


_EP_ERRORS = (OSError, ValueError, TypeError)
_PLUGIN_LOAD_ERRORS = (
    ImportError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
)


def plugin_kinds() -> dict[str, type]:
    """``{kind: wrapper class}`` from the ``precis.mcpd_kinds`` entry points,
    by entry-point name. A failure to load one is logged and that kind is
    skipped; nothing here raises."""
    import logging
    from importlib.metadata import entry_points

    log = logging.getLogger(__name__)
    out: dict[str, type] = {}
    try:
        eps = sorted(entry_points(group=MCPD_KINDS_GROUP), key=lambda e: e.name)
    except _EP_ERRORS as exc:  # defensive — importlib surface is stable
        log.warning("%s discovery failed: %s", MCPD_KINDS_GROUP, exc)
        return out
    for ep in eps:
        try:
            cls = ep.load()
        except _PLUGIN_LOAD_ERRORS as exc:
            log.warning(
                "%s plugin %r failed to load (%s): %s",
                MCPD_KINDS_GROUP,
                ep.name,
                type(exc).__name__,
                exc,
            )
            continue
        if isinstance(cls, type):
            out[ep.name] = cls
        else:
            log.warning(
                "%s plugin %r is not a class; skipped", MCPD_KINDS_GROUP, ep.name
            )
    return out


def all_kinds() -> dict[str, type]:
    """Select each built-in's storage surface, then merge native and plugin wrappers."""
    from importlib import import_module

    from precis.config import load_config
    from precis.content import core_kind_for
    from precis.kind_gate import parse_disabled
    from precis.load.plugin import Load

    off = parse_disabled(load_config().kinds_disabled)
    native = {k: v for k, v in (("load", Load),) if k not in off}
    selected = {**plugin_kinds(), **KINDS, **native}
    for kind in selected:
        if core_kind_for(kind) is not None:
            module = import_module(f"precis.mcpd.kinds.{kind.replace('-', '_')}_core")
            selected[kind] = module.WRAPPER
    return selected
