"""Vendor parts catalog and datasheets: the supply side of ``part``,
``datasheet`` and ``component``.

These modules used to sit in ``precis.pcb`` and moved here when the pcb
kind left for the ``precis-pcb`` package (docs: the split of pcb and se out
of precis-mcp). They are the parts the core kinds need without any board
geometry:

- :mod:`precis.vendor.catalog` — jlcparts / API rows to ``parts`` columns,
  plus :func:`~precis.vendor.catalog.lcsc_id`, the C-number canonicaliser.
- :mod:`precis.vendor.jlc_api`, :mod:`precis.vendor.jlc_library` — the JLCPCB
  Open API client and the library-website lookups.
- :mod:`precis.vendor._http` — the shared backoff policy for vendor calls.
- :mod:`precis.vendor.passive` — passive value/rating parsing out of a part
  description.
- :mod:`precis.vendor.datasheets`, :mod:`precis.vendor.datasheet_facts` —
  datasheet pull state and the typed pin/electrical facts read from them.

The two vocabularies below are shared with ``precis-pcb`` (which re-exports
them from its own package root): the datasheet facts validate pin electrical
types against :data:`PIN_ETYPES`, and part search ranks capacitor dielectrics
with :data:`CAP_DIELECTRIC_RANK`.
"""

from __future__ import annotations

#: The closed §1i electrical-role vocabulary a pin may declare:
#: ``power_in``/``power_out`` (supply pins), ``input``/``output``, ``bidi``,
#: ``passive`` (two-pin passives), ``open_drain``/``tristate``
#: (drive-shareable), ``analog_in``/``analog_out``, ``nc``. Validated by the
#: datasheet facts here and by a board's pin declarations in ``precis-pcb``.
PIN_ETYPES: tuple[str, ...] = (
    "power_in",
    "power_out",
    "input",
    "output",
    "bidi",
    "passive",
    "open_drain",
    "tristate",
    "analog_in",
    "analog_out",
    "nc",
)

#: Ceramic-capacitor dielectric classes, ranked by capacitance stability —
#: lower number is better. ``np0`` is the IEC spelling of the same C0G
#: material and shares its rank.
CAP_DIELECTRIC_RANK: dict[str, int] = {
    "c0g": 0,
    "np0": 0,
    "x8r": 1,
    "x8l": 1,
    "x7r": 1,
    "x7s": 2,
    "x6s": 2,
    "x5r": 2,
    "x5s": 2,
    "y5v": 3,
    "z5u": 3,
}
