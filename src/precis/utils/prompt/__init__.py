"""Assemble the prompts used to derive summaries and keywords."""

from __future__ import annotations

from precis.utils.prompt.adapters import ClaudeAgentAdapter, LiteLLMAdapter
from precis.utils.prompt.assembler import assemble
from precis.utils.prompt.capture import persist_assembled_context
from precis.utils.prompt.model import (
    AssemblyContext,
    Block,
    Layer,
    Module,
    Profile,
)

__all__ = [
    "AssemblyContext",
    "Block",
    "ClaudeAgentAdapter",
    "Layer",
    "LiteLLMAdapter",
    "Module",
    "Profile",
    "assemble",
    "persist_assembled_context",
]
