"""Precis wrapper plugins by public package name."""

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
from .pcb import Pcb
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
from .se import Se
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
    "pcb": Pcb,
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
    "se": Se,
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
