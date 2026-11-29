"""The shared diagram-editing core.

A *diagram* is a model-owned source document (SVG for ``figure``, mermaid for
``mermaid``) edited *with* a human through a draw-with-me turn loop, with its
elements bindable to the corpus chunks they depict. The loop — the three-doc
model (source / shared vocabulary / private notes), the JSON reply contract,
the bounded auto-heal, the element→chunk binding reconcile, and the
prepared-context assembly — is identical across languages; only the *source
language* differs (compile / sanitize / lint / extract-elements / render).

That language surface is the :class:`~precis.diagram.lang.DiagramLang` port.
``figure`` is the SVG instance (``precis.figure.svg.SVG_LANG``); ``mermaid``
is the second (``precis.mermaid.mermaid.MERMAID_LANG``). ``precis.figure.turn``
/ ``precis.figure.context`` are thin shims that bind ``SVG_LANG`` to the
generic core here, so the figure handler / web route / tests are untouched by
the factoring.

Element→chunk bindings: a ``depicts`` link at chunk level (element id in
``links.meta.elements``) ties a node's stable id to its chunk; the prepared
context carries node, topology and linked chunk body, and a ``[binding]`` lint
catches drift (agent-facing contract: skill ``precis-mermaid-help``).

The shared turn resolves a diagram's draft anchor through a reverse
``has-figure`` or ``has-mermaid`` link. Reattaching Mermaid moves its draft
anchor atomically so subsequent turns use the new draft. Conflicting legacy
anchors require reattachment before the drawer can infer a draft. The prompt
includes the draft outline and expands up to five paragraphs ranked against
the instruction's entities.
Literal matching keeps the context available when embeddings are missing.

Autonomous tick: the ``diagram_propose`` job_type (``precis.workers.job_types.diagram_propose``) runs **one** turn from an
instruction + seed handles, mutating the diagram in place and reconciling
bindings. Each seed contributes one figure SVG, one CAD cross-section SVG,
or up to 300 words from a cited chunk. The turn record keeps the seed handles
and material supplied to the drawer. CAD sections probe body heights when
the assembly midpoint falls in a gap. The tick is owned by the diagram itself (compute lane;
figure/mermaid set ``KindSpec.can_own_jobs``).
"""
