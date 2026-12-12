"""Lane adapters: one module per coding program the factory drives (gr8888411).

A coding program (claude, codex, devin, kimi, agy) is described to the
factory by exactly one module of this package, named for the adapter
(``claude_p.py``, ``codex_exec.py``, ...). The module has two halves. Its
top is ``SPEC = LaneAdapterSpec(...)`` of plain values (strings, booleans,
tuples), which :mod:`precis.lane_adapters.registry` reads from the source
text without importing the module, so ``plans/`` can read a spec without
paying for (or depending on) the worker side. Below the spec sit the
functions the worker calls at launch, poll or probe (``argv``, ``result``,
``failure``, ``login_present``, ``health`` and the optional ones listed in
:data:`precis.lane_adapters.declare.FUNCTIONS`); only ``workers/`` imports
them. At module level a vendor module imports the standard library and
:mod:`precis.lane_adapters.declare` only; anything heavier is imported
inside a function.

Non-adapter modules of the package: :mod:`~precis.lane_adapters.declare`
(the declaration types, standard library only),
:mod:`~precis.lane_adapters.registry` (the scan, ``broken()``, the
entry-point group ``precis.lane_adapters``) and
:mod:`~precis.lane_adapters.testing` (the shared kit every adapter passes,
with the fake program in ``_fake_agent.py``). A module whose name starts
with ``_`` is not scanned.

This package sits below ``workers/`` and ``plans/`` (an import-linter
contract holds it there): the factory reads adapters, never the reverse.

Step 1 of the design (registry, declaration, kit, fake agent) ships no
vendor module and no caller; the four existing adapters still live in
``workers/job_types/_slice_adapters.py`` until their own lanes move them.
"""
