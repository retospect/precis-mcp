"""Static plugins served by Précis, using their installed entry point names.

Keep these as import targets so handle lookup and skill discovery can use
the same selection without importing the host or the calculator.
"""

from typing import Final

# These packages have no Précis handler.
DIRECT: Final = {
    "calc": "precis_static.calc:Calc",
    "time": "precis_static.time:Time",
}

# Précis wrappers inherit these plugins alongside their own actions.
INHERITED: Final = {
    "chem": "precis_static.chem:Chem",
    "random": "precis_static.random:Random",
}

STATIC_BASES: Final = {
    name: target.replace(":", ".") for name, target in INHERITED.items()
}
STATIC_GUIDE_PLUGINS: Final = DIRECT | INHERITED
