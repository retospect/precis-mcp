"""Seed corpus for the mcpd call-form proof and fresh-assistant trial.

The numeric handles are deterministic when :func:`seed` is the first writer
to an empty test database: the ``store`` fixture truncates with
``RESTART IDENTITY`` before each test. Paper cite keys are stable regardless.
"""

from __future__ import annotations

from dataclasses import dataclass

from precis.store import ChunkInsert, Store
from precis.store.types import TODO_BODY_KIND, Tag
from precis.utils.handle_registry import format_handle


@dataclass(frozen=True)
class _PaperSpec:
    slug: str
    title: str
    abstract: str
    authors: tuple[str, ...]
    year: int


@dataclass(frozen=True)
class _TextSpec:
    key: str
    title: str
    body: str


@dataclass(frozen=True)
class _TodoSpec(_TextSpec):
    prio: int
    status: str


_PAPERS: tuple[_PaperSpec, ...] = (
    _PaperSpec(
        "seed-calibration-review-2023",
        "Calibration practices for operando spectroscopy of electrocatalysts",
        "This review compares calibration standards, reference spectra, and "
        "uncertainty budgets for operando spectroscopy measurements of "
        "electrocatalysts.",
        ("Marta I. Reyes", "Jonas P. Keller"),
        2023,
    ),
    _PaperSpec(
        "seed-calibration-transfer-2024",
        "Transferable calibration curves for benchtop infrared spectrometers",
        "A transfer study shows when calibration curves measured on one "
        "benchtop infrared spectrometer remain valid on a second instrument.",
        ("Priya N. Shah", "Owen T. Becker", "Lena M. Hart"),
        2024,
    ),
    _PaperSpec(
        "seed-photocatalyst-2022",
        "Charge separation in carbon nitride photocatalysts for water splitting",
        "Transient absorption measurements connect carbon nitride defect "
        "structure with charge-carrier lifetimes during photocatalytic water "
        "splitting.",
        ("Ana L. Duarte", "Felix R. Meyer"),
        2022,
    ),
    _PaperSpec(
        "seed-solid-battery-2024",
        "Interphase growth in sulfide solid-state batteries under stack pressure",
        "Operando imaging and impedance measurements separate interphase "
        "growth from contact loss in sulfide solid-state battery cells.",
        ("Nora K. Ishida", "Pavel V. Sokolov"),
        2024,
    ),
    _PaperSpec(
        "seed-co2-reduction-2021",
        "Copper grain boundaries and carbon monoxide coverage in CO2 reduction",
        "Electrochemical carbon dioxide reduction over copper is correlated "
        "with grain-boundary density and adsorbed carbon monoxide coverage.",
        ("Rui Y. Chen", "Dana E. Wright"),
        2021,
    ),
    _PaperSpec(
        "seed-mof-water-2020",
        "Water harvesting capacity of zirconium metal-organic frameworks",
        "Zirconium metal-organic frameworks are screened for water uptake, "
        "cycling stability, and regeneration energy under arid conditions.",
        ("Sofia H. Andersson", "Iman K. Qureshi"),
        2020,
    ),
    _PaperSpec(
        "seed-perovskite-aging-2023",
        "Light-induced ion migration in aged perovskite solar cells",
        "Aged perovskite solar cells exhibit reversible efficiency losses "
        "linked to light-induced ion migration at grain boundaries.",
        ("Clara J. Fontaine", "Yusuf A. Karim"),
        2023,
    ),
    _PaperSpec(
        "seed-electrolyte-2022",
        "Fluorinated electrolytes for high-voltage lithium-ion cathodes",
        "Fluorinated solvent mixtures widen the oxidative stability window "
        "of electrolytes paired with high-voltage lithium-ion cathodes.",
        ("Hannah G. Park", "Tomas R. Silva"),
        2022,
    ),
    _PaperSpec(
        "seed-thermal-transport-2021",
        "Thermal transport across metal-organic framework grain boundaries",
        "Molecular dynamics calculations quantify thermal boundary resistance "
        "at metal-organic framework grain boundaries.",
        ("Elena V. Petrova", "Marcus J. Lin"),
        2021,
    ),
    _PaperSpec(
        "seed-corrosion-2024",
        "Chloride pit initiation at stainless-steel inclusions",
        "High-resolution electrochemical mapping identifies inclusion "
        "chemistry associated with chloride pit initiation in stainless steel.",
        ("Beatriz C. Molina", "Karl A. Jensen"),
        2024,
    ),
    _PaperSpec(
        "seed-mlp-catalysis-2024",
        "Machine-learned potentials for oxygen reduction at alloy surfaces",
        "Active-learning potentials reproduce oxygen-reduction adsorption "
        "energies across platinum alloy surface terminations.",
        ("Ingrid S. Haugen", "Vikram D. Rao"),
        2024,
    ),
    _PaperSpec(
        "seed-flow-reactor-2023",
        "Residence-time control in photochemical flow reactors",
        "A model predictive controller keeps residence-time distributions "
        "narrow in photochemical flow reactors with changing lamp output.",
        ("Greta M. Weiss", "Samuel T. Okafor"),
        2023,
    ),
)

_MEMORIES: tuple[_TextSpec, ...] = (
    _TextSpec(
        "spectrometer-fact",
        "Spectroscopy bench operating note",
        "The spectroscopy bench uses a two-point calibration before every "
        "measurement run.",
    ),
    _TextSpec(
        "literature-synthesis",
        "Literature synthesis on instrument drift",
        "The clearest calibration comparisons separate source drift, detector "
        "drift, and sample-position error before fitting a correction.",
    ),
    _TextSpec(
        "reactor-observation",
        "Flow reactor observation",
        "The flow reactor temperature drifted upward after the pump tubing "
        "was replaced with the older silicone stock.",
    ),
    _TextSpec(
        "meeting-note",
        "Bench upgrade meeting note",
        "The bench upgrade group agreed to compare infrared spectra on both "
        "spectrometers before retiring the older instrument.",
    ),
    _TextSpec(
        "mistaken-note",
        "Mistaken note: wrong batch temperature",
        "This note incorrectly recorded the batch temperature as 80 C; it "
        "was written for the wrong experiment and can be deleted.",
    ),
    _TextSpec(
        "paper-reading-note",
        "Reading note on solid-state battery interphases",
        "The solid-state battery paper separates interphase growth from "
        "pressure-dependent contact loss using impedance and imaging.",
    ),
)

_TODOS: tuple[_TodoSpec, ...] = (
    _TodoSpec(
        "compare-calibration",
        "Prepare the spectrometer comparison summary",
        "Compare spectra from both benchtop spectrometers and summarize the "
        "differences for the bench upgrade group.",
        2,
        "open",
    ),
    _TodoSpec(
        "order-tubing",
        "Order replacement tubing for the flow reactor",
        "Order the correct fluoropolymer tubing and dispose of the misordered "
        "silicone stock.",
        3,
        "open",
    ),
    _TodoSpec(
        "link-spectroscopy-note",
        "Link the spectroscopy note to the calibration review",
        "Connect the bench operating note to the literature synthesis so the "
        "next operator can trace the practice.",
        4,
        "open",
    ),
    _TodoSpec(
        "archive-inventory",
        "Archive the completed bench inventory",
        "The spring bench inventory was checked, photographed, and archived.",
        5,
        "done",
    ),
)

_GRIPES: tuple[_TextSpec, ...] = (
    _TextSpec(
        "search-preview",
        "Paper search omitted the abstract preview",
        "Command: search papers by calibration. Expected the abstract preview "
        "for each hit; actual output showed only titles.",
    ),
    _TextSpec(
        "todo-render",
        "Todo tree truncated long bench-upgrade titles",
        "Command: read the bench-upgrade todo tree. Expected full titles; "
        "actual output cut them before the instrument names.",
    ),
    _TextSpec(
        "ingest-author-order",
        "Paper ingest reversed a two-author byline",
        "Command: inspect a manually ingested paper. Expected author order "
        "to follow the abstract; actual output reversed the two names.",
    ),
)

_TOPIC_CALIBRATION = "topic:calibration"
_TOPIC_SPECTROSCOPY = "topic:spectroscopy"
_PROJECT_BENCH = "project:bench-upgrade"


def seed(store: Store) -> dict[str, dict[str, str]]:
    """Insert the small mcpd example corpus through the Store API.

    The returned mapping is ``kind plural -> semantic key -> universal
    handle``. On the empty per-test database the exact handles are stable:
    papers ``pa1`` through ``pa12``, memories ``me13`` through ``me18``,
    todos ``td19`` through ``td22``, and gripes ``gr23`` through ``gr25``.
    """
    handles: dict[str, dict[str, str]] = {
        "papers": {},
        "memories": {},
        "todos": {},
        "gripes": {},
    }

    paper_ids: dict[str, int] = {}
    for spec in _PAPERS:
        ref = store.insert_ref(
            kind="paper",
            slug=spec.slug,
            title=spec.title,
            authors=[{"name": name} for name in spec.authors],
            year=spec.year,
            provider="manual",
            meta={"seed": "mcpd"},
        )
        paper_ids[spec.slug] = ref.id
        handles["papers"][spec.slug] = format_handle("paper", ref.id)
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=-1,
                    text=spec.abstract,
                    meta={"chunk_kind": "card_abstract"},
                ),
                ChunkInsert(
                    ord=0,
                    text=(
                        f"Introduction. {spec.title} motivates the measurements "
                        "and analysis reported in this seeded abstract-only corpus."
                    ),
                    meta={"chunk_kind": "paragraph"},
                ),
            ],
        )

    memory_ids: dict[str, int] = {}
    for memory in _MEMORIES:
        ref = store.insert_ref(
            kind="memory", slug=None, title=memory.title, meta={"seed": "mcpd"}
        )
        memory_ids[memory.key] = ref.id
        handles["memories"][memory.key] = format_handle("memory", ref.id)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=memory.body, meta={"chunk_kind": "memory_body"})],
        )

    todo_ids: dict[str, int] = {}
    for todo in _TODOS:
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=todo.title,
            meta={"seed": "mcpd"},
            prio=todo.prio,
        )
        todo_ids[todo.key] = ref.id
        handles["todos"][todo.key] = format_handle("todo", ref.id)
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=todo.body, meta={"chunk_kind": TODO_BODY_KIND})],
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", todo.status),
            set_by="agent",
            replace_prefix=True,
        )

    gripe_ids: dict[str, int] = {}
    for index, gripe in enumerate(_GRIPES):
        with store.pool.connection() as conn:
            ref = store.insert_ref(
                kind="gripe",
                slug=None,
                title=gripe.title,
                meta={"seed": "mcpd"},
                conn=conn,
            )
            store.chunks.insert_chunks(
                ref.id,
                [
                    ChunkInsert(
                        ord=0,
                        text=gripe.body,
                        meta={"chunk_kind": "gripe_body"},
                    )
                ],
                conn=conn,
            )
            status = "done" if index == 2 else "open"
            store.add_tag(
                ref.id,
                Tag.closed("STATUS", status),
                set_by="agent",
                replace_prefix=True,
                conn=conn,
            )
        gripe_ids[gripe.key] = ref.id
        handles["gripes"][gripe.key] = format_handle("gripe", ref.id)

    for slug in ("seed-calibration-review-2023", "seed-calibration-transfer-2024"):
        store.add_tag(paper_ids[slug], Tag.open(_TOPIC_CALIBRATION), set_by="agent")
    store.add_tag(
        paper_ids["seed-calibration-review-2023"],
        Tag.open(_TOPIC_SPECTROSCOPY),
        set_by="agent",
    )
    store.add_tag(
        memory_ids["spectrometer-fact"], Tag.open(_TOPIC_CALIBRATION), set_by="agent"
    )
    store.add_tag(
        memory_ids["spectrometer-fact"], Tag.open(_TOPIC_SPECTROSCOPY), set_by="agent"
    )
    store.add_tag(memory_ids["meeting-note"], Tag.open(_PROJECT_BENCH), set_by="agent")
    store.add_tag(
        todo_ids["compare-calibration"], Tag.open(_TOPIC_CALIBRATION), set_by="agent"
    )
    store.add_tag(
        todo_ids["compare-calibration"], Tag.open(_PROJECT_BENCH), set_by="agent"
    )
    store.add_tag(
        todo_ids["archive-inventory"], Tag.open(_PROJECT_BENCH), set_by="agent"
    )
    store.add_tag(gripe_ids["todo-render"], Tag.open(_PROJECT_BENCH), set_by="agent")

    store.add_link(
        src_ref_id=memory_ids["literature-synthesis"],
        dst_ref_id=paper_ids["seed-calibration-review-2023"],
        relation="cites",
        set_by="agent",
    )
    return handles
