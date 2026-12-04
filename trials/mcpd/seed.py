"""Seed the trial's template database (``precis_trial_seed``).

Run under an arm's own environment, once, on a freshly migrated database:

    uv run --project <worktree> python trials/mcpd/seed.py <dsn> [seed.json]

Writes what the scenarios and their judges need to know (the handles the
seed created) to ``seed.json`` beside this file. The seed is made through
the Store (papers) and the verbs of the arm it runs under (memories, todos,
tags, one link), in the old call form, which both arms still carry.

12 papers (distinct titles and abstracts; exactly two mention the keyword
"calibration", in no other form), 6 memories (one states the fact the recall
scenario asks for; one is the memory "made by mistake"), 4 todos (3 open, 1
done), 3 tags in use, 1 link. The word "helium" is in a paper, a memory and
a todo (the cross-kind search scenario). Nothing depends on semantic ranking.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

PAPERS = [
    # slug, title, year, abstract
    (
        "hoegh2021coral",
        "Thermal stress thresholds for coral reef bleaching in the Red Sea",
        2021,
        "We follow forty reef sites through two marine heatwaves and report the"
        " sea-surface temperature at which symbiont loss begins. Bleaching onset"
        " is sharply species dependent, and shaded colonies survive weeks longer.",
    ),
    (
        "tanaka2020photometric",
        "Photometric calibration of wide-field survey cameras",
        2020,
        "Survey cameras drift between nights. We describe a calibration pipeline"
        " that ties every exposure to a network of standard stars and removes"
        " flat-field residuals to below one percent.",
    ),
    (
        "okafor2019soil",
        "Soil microbial networks under long-term nitrogen addition",
        2019,
        "A twenty-year fertilisation experiment shows that fungal hubs collapse"
        " first while bacterial co-occurrence stays stable, shifting carbon"
        " turnover in the topsoil.",
    ),
    (
        "lindqvist2022detector",
        "Energy-scale calibration for a kilometre-cube neutrino telescope",
        2022,
        "Reconstructing the energy of a muon track needs a calibration of every"
        " optical module. We use in-situ light sources and cosmic-ray muons to fix"
        " the scale to within five percent.",
    ),
    (
        "martin2018graphene",
        "Grain boundary conductance in chemically grown graphene films",
        2018,
        "Four-point transport on isolated boundaries shows that misorientation"
        " angle, not grain size, sets the sheet resistance of polycrystalline"
        " graphene.",
    ),
    (
        "verma2023sleep",
        "Sleep spindle density predicts overnight memory consolidation",
        2023,
        "In a cohort of seventy adults, spindle density during slow-wave sleep"
        " correlated with next-morning recall of word pairs, independent of total"
        " sleep time.",
    ),
    (
        "bauer2020helium",
        "Superfluid helium film flow in nanoporous glass",
        2020,
        "We measure the onset of film flow of liquid helium through porous glass"
        " and find a crossover in the critical velocity as the pore diameter falls"
        " below ten nanometres.",
    ),
    (
        "rossi2017transformer",
        "Attention heads as sparse feature detectors in language models",
        2017,
        "Most heads of a trained transformer can be pruned with small loss. The"
        " surviving heads attend to a few syntactic relations, which we map with"
        " a probing set.",
    ),
    (
        "ibrahim2021urban",
        "Street-tree canopy and afternoon heat in dense cities",
        2021,
        "Using thermal imagery of nine cities we estimate that a ten percent rise"
        " in canopy cover lowers afternoon surface temperature by about one"
        " degree.",
    ),
    (
        "kowalski2019crispr",
        "Off-target editing by high-fidelity Cas9 variants in primary T cells",
        2019,
        "Deep sequencing of edited primary T cells shows that engineered Cas9"
        " variants cut off-target sites ten to fifty times less often, at some"
        " cost to on-target yield.",
    ),
    (
        "nguyen2022battery",
        "Silicon anode swelling and electrolyte additives in pouch cells",
        2022,
        "Pouch cells with a fluorinated carbonate additive keep eighty percent"
        " capacity after six hundred cycles, and cross-sections show a thinner"
        " interphase layer.",
    ),
    (
        "ahmed2016tectonic",
        "Slow slip and tremor along the northern Hikurangi margin",
        2016,
        "Continuous GNSS and seismic records show repeating slow-slip events every"
        " two years, accompanied by tremor bursts that migrate along strike.",
    ),
]

#: (key, text, tags). Memory text is the whole note.
MEMORIES = [
    (
        "recall",
        "Cryostat compressor service interval: every 4000 hours of run time."
        " The service contract is with Kryotech; call them two weeks before the"
        " counter reaches 3800.",
        ["cryo"],
    ),
    (
        "helium",
        "Helium recovery line pressure is checked on Mondays; the gauge reads"
        " about 1.2 bar when the recovery compressor is healthy.",
        ["cryo"],
    ),
    (
        "freezer",
        "The minus-eighty freezer in room B12 alarms when the door is open for"
        " more than three minutes. Keep the spare key in the grey box.",
        ["lab"],
    ),
    (
        "budget",
        "Consumables budget for the second half-year was raised to 18000 francs,"
        " approved at the group meeting.",
        ["budget"],
    ),
    (
        "tagme",
        "The group seminar slot moved to Thursday at 14:00 in the small lecture room.",
        [],
    ),
    (
        "mistake",
        "Test note, ignore: this memory was made by mistake while trying out the"
        " keyboard shortcuts.",
        [],
    ),
]

#: (key, title, text, tags)
TODOS = [
    (
        "t_open1",
        "Order replacement thermocouples for the dilution fridge",
        "Type K, two spares, check the lead time with the supplier.",
        [],
    ),
    (
        "t_open2",
        "Book the confocal microscope training session for new students",
        "Four students, aim for the second week of the month.",
        [],
    ),
    (
        "t_open3",
        "Refill the helium dewar log and send the monthly numbers",
        "Numbers go to the facility manager by the fifth.",
        [],
    ),
    (
        "t_done",
        "Renew the fume hood inspection certificate",
        "Inspection took place in autumn.",
        ["STATUS:done"],
    ),
]


def main() -> None:
    dsn = sys.argv[1]
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "seed.json"
    os.environ["PRECIS_DATABASE_URL"] = dsn

    from precis.store import ChunkInsert, Store
    from precis.tools import TOOL_REGISTRY
    from precis.utils import handle_registry

    store = Store.connect(dsn)
    seeded: dict[str, object] = {"papers": [], "memories": {}, "todos": {}}

    for slug, title, year, abstract in PAPERS:
        ref = store.insert_ref(
            kind="paper",
            slug=slug,
            title=title,
            provider="manual",
            authors=[{"name": "Seed, A."}],
            year=year,
            meta={
                "authors": [{"name": "Seed, A."}],
                "year": year,
                "journal": "Journal of Seeded Results",
                "abstract": abstract,
            },
        )
        store.chunks.insert_chunks(
            ref.id, [ChunkInsert(ord=0, text=f"{title}. {abstract}")]
        )
        seeded["papers"].append(  # type: ignore[attr-defined]
            {
                "slug": slug,
                "title": title,
                "abstract": abstract,
                "handle": handle_registry.try_format("paper", ref.id),
                "ref_id": ref.id,
            }
        )
    store.close()

    put = TOOL_REGISTRY["put"]["func"]
    link = TOOL_REGISTRY["link"]["func"]

    def created(text: object) -> str:
        first = str(text).lstrip().split("\n", 1)[0]
        assert first.startswith("created "), first
        word = first.split()[2]
        if word.startswith("id="):
            kind = first.split()[1]
            return str(handle_registry.try_format(kind, int(word[3:].rstrip(".,)"))))
        return word.rstrip(".,")

    for key, text, tags in MEMORIES:
        kwargs: dict[str, object] = {"kind": "memory", "text": text}
        if tags:
            kwargs["tags"] = tags
        seeded["memories"][key] = created(put(**kwargs))  # type: ignore[index]

    for key, title, text, tags in TODOS:
        kwargs = {"kind": "todo", "title": title, "text": text}
        if tags:
            kwargs["tags"] = tags
        seeded["todos"][key] = created(put(**kwargs))  # type: ignore[index]

    # one link: a memory to a paper (not the pairs the scenarios link)
    mem = seeded["memories"]["helium"]  # type: ignore[index]
    pap = seeded["papers"][6]["handle"]  # type: ignore[index]
    answer = str(link(kind="memory", id=mem, target=pap, rel="related-to"))
    assert not answer.startswith("[error"), answer
    seeded["link"] = {"from": mem, "to": pap}

    out.write_text(json.dumps(seeded, indent=1, ensure_ascii=False) + "\n", "utf-8")
    print(f"seed written to {out}")


if __name__ == "__main__":
    main()
