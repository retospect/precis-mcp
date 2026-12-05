"""Chemical name / CAS / abbreviation → canonical SMILES + InChIKey.

The pure resolver behind ``get(kind='chem', id=...)``. Network access is
injected as a :data:`Fetch` callable so tests replay recorded responses;
:func:`http_fetch` is the production fetcher (SSRF-pinned ``safe_get``).

Molecular formulas use a bounded PubChem fastformula CID search. Multiple
CIDs are ambiguous regardless of how many return structural properties.
For names and registry IDs the resolver uses these tiers:

1. **abbreviation table** — curated lab shorthand (DCM, THF, Boc2O, …).
   Known-ambiguous shorthand (TEA, DCE, DMA, DMP) carries every reading
   and refuses.
2. **OPSIN** (EBI web service) — systematic IUPAC names. A parse is
   deterministic, so an OPSIN hit is never ambiguous. Skipped for CAS
   numbers. Runs remote because the image has no JVM.
   ``resolve(opsin_enabled=False)`` skips this leg outright (an OPSIN
   TLS stall costs its connect timeout on every lookup otherwise).
3. **PubChem PUG REST** — trivial names, trade names, CAS numbers.
   PubChem silently picks one record for an underspecified name
   ("dichloroethane" → the 1,1-isomer), so a PubChem hit is
   cross-checked against tier 4.
4. **NCI/CADD CIR** — fallback when PubChem misses, corroboration when
   it hits. Connectivity disagreement (InChIKey first block) between
   PubChem and CIR is refused as ambiguous with both readings listed.
   ``resolve(cir_enabled=False)`` skips this leg outright (PubChem-only
   mode for a CIR outage); answers it could not corroborate are marked
   "uncorroborated", not refused.

A tier that faults (transport error, 5xx) is recorded and skipped. When
nothing answered and something faulted, :func:`resolve` returns status
``fault`` so the caller does not cache a miss caused by an outage.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from ase.data import atomic_numbers

from precis.vendor._http import Policy

#: ``fetch(url) -> (http_status, body_text)``. Raises on transport failure.
Fetch = Callable[[str], tuple[int, str]]

OPSIN_URL = "https://www.ebi.ac.uk/opsin/ws/{name}.json"
PUBCHEM_CIDS_URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{name}/cids/JSON"
)
PUBCHEM_FORMULA_URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/fastformula/{formula}"
    "/cids/JSON?MaxRecords=5"
)
PUBCHEM_KEY_URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/inchikey/{key}/cids/JSON"
)
PUBCHEM_SYNONYMS_URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{cid}/synonyms/JSON"
)
PUBCHEM_PROPS_URL = (
    "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{cids}"
    "/property/SMILES,InChIKey,Title/JSON"
)
PUBCHEM_COMPOUND_URL = "https://pubchem.ncbi.nlm.nih.gov/compound/{cid}"
CIR_URL = "https://cactus.nci.nih.gov/chemical/structure/{name}/{rep}"

#: StructureReading cap when PubChem answers several CIDs for one name.
MAX_CANDIDATES = 5


def _warm_rdkit() -> None:
    """Import ``rdkit.Chem`` off the request path (gr491590).

    The lazy import inside :func:`_rdkit_canonical` costs ~10 s cold and
    first runs inside the post-PubChem candidate pass — the ~9.9 s of
    dead time the dichloroethane refusal showed with no HTTP traffic.
    Started at module import (server boot) so the cost overlaps startup
    instead of a lookup; the in-function imports then join sys.modules.
    """
    try:
        from rdkit import Chem, rdBase  # noqa: F401
    except ImportError:
        return


threading.Thread(target=_warm_rdkit, daemon=True, name="chem-rdkit-warm").start()

_FORMULA_TERM = re.compile(r"([A-Z][a-z]?)([1-9][0-9]*)?")
_CAS_RE = re.compile(r"^(\d{2,7})-(\d{2})-(\d)$")

# name, SMILES. One entry = unambiguous; several = refuse and list them.
_ABBREVIATIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "DCM": (("dichloromethane", "ClCCl"),),
    "THF": (("tetrahydrofuran", "C1CCOC1"),),
    "DMF": (("N,N-dimethylformamide", "CN(C)C=O"),),
    "DMSO": (("dimethyl sulfoxide", "CS(C)=O"),),
    "DMAc": (("N,N-dimethylacetamide", "CC(=O)N(C)C"),),
    "MeCN": (("acetonitrile", "CC#N"),),
    "ACN": (("acetonitrile", "CC#N"),),
    "MeOH": (("methanol", "CO"),),
    "EtOH": (("ethanol", "CCO"),),
    "IPA": (("propan-2-ol", "CC(C)O"),),
    "iPrOH": (("propan-2-ol", "CC(C)O"),),
    "EtOAc": (("ethyl acetate", "CCOC(C)=O"),),
    "Et2O": (("diethyl ether", "CCOCC"),),
    "MTBE": (("methyl tert-butyl ether", "COC(C)(C)C"),),
    "TBME": (("methyl tert-butyl ether", "COC(C)(C)C"),),
    "DME": (("1,2-dimethoxyethane", "COCCOC"),),
    "NMP": (("N-methyl-2-pyrrolidone", "CN1CCCC1=O"),),
    "HMPA": (("hexamethylphosphoramide", "CN(C)P(=O)(N(C)C)N(C)C"),),
    "AcOH": (("acetic acid", "CC(=O)O"),),
    "TFA": (("trifluoroacetic acid", "OC(=O)C(F)(F)F"),),
    "TsOH": (("p-toluenesulfonic acid", "Cc1ccc(cc1)S(=O)(=O)O"),),
    "PTSA": (("p-toluenesulfonic acid", "Cc1ccc(cc1)S(=O)(=O)O"),),
    "Et3N": (("triethylamine", "CCN(CC)CC"),),
    "DIPEA": (("N,N-diisopropylethylamine", "CCN(C(C)C)C(C)C"),),
    "DIEA": (("N,N-diisopropylethylamine", "CCN(C(C)C)C(C)C"),),
    "NMM": (("N-methylmorpholine", "CN1CCOCC1"),),
    "DMAP": (("4-(dimethylamino)pyridine", "CN(C)c1ccncc1"),),
    "DBU": (("1,8-diazabicyclo[5.4.0]undec-7-ene", "C1CCC2=NCCCN2CC1"),),
    "Boc2O": (("di-tert-butyl dicarbonate", "CC(C)(C)OC(=O)OC(=O)OC(C)(C)C"),),
    "DCC": (("N,N'-dicyclohexylcarbodiimide", "C(=NC1CCCCC1)=NC1CCCCC1"),),
    "EDC": (("1-ethyl-3-(3-dimethylaminopropyl)carbodiimide", "CCN=C=NCCCN(C)C"),),
    "NBS": (("N-bromosuccinimide", "BrN1C(=O)CCC1=O"),),
    "NCS": (("N-chlorosuccinimide", "ClN1C(=O)CCC1=O"),),
    "mCPBA": (("3-chloroperoxybenzoic acid", "OOC(=O)c1cccc(Cl)c1"),),
    "LDA": (("lithium diisopropylamide", "[Li+].CC(C)[N-]C(C)C"),),
    "TBAF": (("tetrabutylammonium fluoride", "CCCC[N+](CCCC)(CCCC)CCCC.[F-]"),),
    "DEAD": (("diethyl azodicarboxylate", "CCOC(=O)/N=N/C(=O)OCC"),),
    "DIAD": (("diisopropyl azodicarboxylate", "CC(C)OC(=O)/N=N/C(=O)OC(C)C"),),
    "PPh3": (("triphenylphosphine", "c1ccc(cc1)P(c1ccccc1)c1ccccc1"),),
    "TEMPO": (("TEMPO", "CC1(C)CCCC(C)(C)N1[O]"),),
    "TEA": (
        ("triethylamine", "CCN(CC)CC"),
        ("triethanolamine", "OCCN(CCO)CCO"),
    ),
    "DCE": (
        ("1,2-dichloroethane", "ClCCCl"),
        ("1,1-dichloroethene", "C=C(Cl)Cl"),
    ),
    "DMA": (
        ("N,N-dimethylacetamide", "CC(=O)N(C)C"),
        ("dimethylamine", "CNC"),
    ),
    "DMP": (
        ("Dess-Martin periodinane", "CC(=O)OI1(OC(C)=O)(OC(C)=O)OC(=O)c2ccccc21"),
        ("2,2-dimethoxypropane", "COC(C)(C)OC"),
    ),
}

_ABBREV_FOLDED: dict[str, str] = {k.casefold(): k for k in _ABBREVIATIONS}


@dataclass(frozen=True, slots=True)
class StructureReading:
    """One structure reading of the query, with where it came from."""

    smiles: str
    inchikey: str
    name: str
    source: str
    source_ref: str = ""
    """Provider-side id / URL (PubChem CID page, OPSIN request URL, …)."""
    source_smiles: str = ""
    """The SMILES as the source returned it, before rdkit canonicalisation."""


@dataclass(slots=True)
class Resolution:
    """Outcome of :func:`resolve`. ``status`` is one of ``resolved``,
    ``ambiguous``, ``not_found`` or ``fault``."""

    query: str
    query_type: str
    status: str
    candidates: list[StructureReading] = field(default_factory=list)
    tiers: list[tuple[str, str]] = field(default_factory=list)
    """``(tier, outcome)`` in the order tried — hit / miss / fault: … / skipped."""
    notes: list[str] = field(default_factory=list)
    canonicaliser: str = ""
    synonyms: list[str] = field(default_factory=list)

    @property
    def answer(self) -> StructureReading | None:
        return self.candidates[0] if self.status == "resolved" else None

    @property
    def partial(self) -> bool:
        """An ambiguous answer whose isomer list is incomplete (an OPSIN
        fault, the probe cap, or OPSIN off/silent): never cached, so a
        later lookup can return the full list (gr493217)."""
        return self.status == "ambiguous" and any(
            m.endswith("INCOMPLETE") or "stopped after" in m or "not enumerated" in m
            for m in self.notes
        )

    def to_meta(self) -> dict[str, Any]:
        ans = self.answer
        return {
            "query": self.query,
            "query_type": self.query_type,
            "status": self.status,
            "smiles": ans.smiles if ans else None,
            "inchikey": ans.inchikey if ans else None,
            "source": ans.source if ans else None,
            "synonyms": self.synonyms,
            "candidates": [
                {
                    "name": c.name,
                    "smiles": c.smiles,
                    "inchikey": c.inchikey,
                    "source": c.source,
                    "source_ref": c.source_ref,
                }
                for c in self.candidates
            ],
            "tiers": [list(t) for t in self.tiers],
            "notes": list(self.notes),
            "canonicaliser": self.canonicaliser,
        }


# ── query classification ─────────────────────────────────────────────────


def normalise_query(raw: str) -> str:
    """Collapse whitespace; case is kept (``CO`` and ``Co`` differ)."""
    return " ".join((raw or "").split())


def cas_checksum_ok(cas: str) -> bool:
    """CAS check digit: weighted sum of the other digits, mod 10."""
    m = _CAS_RE.match(cas)
    if m is None:
        return False
    digits = (m.group(1) + m.group(2))[::-1]
    total = sum((i + 1) * int(d) for i, d in enumerate(digits))
    return total % 10 == int(m.group(3))


def is_cas(query: str) -> bool:
    return _CAS_RE.match(query) is not None


def classify_query(query: str) -> str:
    if is_cas(query):
        return "cas"
    if lookup_abbreviation(query) is not None:
        return "abbreviation"
    terms = _FORMULA_TERM.findall(query)
    if (
        terms
        and "".join(symbol + count for symbol, count in terms) == query
        and (len(terms) > 1 or terms[0][1])
        and all(atomic_numbers.get(symbol, 0) > 0 for symbol, _ in terms)
    ):
        return "formula"
    return "name"


def lookup_abbreviation(query: str) -> tuple[tuple[str, str], ...] | None:
    if query in _ABBREVIATIONS:
        return _ABBREVIATIONS[query]
    key = _ABBREV_FOLDED.get(query.casefold())
    return _ABBREVIATIONS[key] if key is not None else None


def abbreviation_table() -> dict[str, tuple[tuple[str, str], ...]]:
    """Read-only copy of the curated table (for tests and the skill)."""
    return dict(_ABBREVIATIONS)


# ── canonicalisation ─────────────────────────────────────────────────────


def _rdkit_canonical(smiles: str) -> tuple[str, str] | None:
    """``(canonical_smiles, inchikey)`` via rdkit, or None if rdkit is
    absent or cannot parse ``smiles``."""
    try:
        from rdkit import Chem, rdBase
    except ImportError:
        return None
    rdBase.DisableLog("rdApp.*")
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    key = Chem.MolToInchiKey(mol) or ""
    return Chem.MolToSmiles(mol), key


def rdkit_version() -> str:
    try:
        from rdkit import rdBase
    except ImportError:
        return ""
    return f"rdkit {rdBase.rdkitVersion}"


def _candidate(
    *,
    smiles: str,
    inchikey: str,
    name: str,
    source: str,
    source_ref: str = "",
    notes: list[str],
) -> StructureReading:
    """Canonicalise a source answer. rdkit's InChIKey wins; a
    disagreement with the source's own key is noted, not hidden."""
    canon = _rdkit_canonical(smiles)
    if canon is None:
        return StructureReading(smiles, inchikey, name, source, source_ref, smiles)
    can_smiles, can_key = canon
    if inchikey and can_key and inchikey != can_key:
        notes.append(
            f"{source} InChIKey {inchikey} differs from rdkit's {can_key} "
            "for the same SMILES; rdkit's is reported"
        )
    return StructureReading(
        can_smiles, can_key or inchikey, name, source, source_ref, smiles
    )


def _skeleton(inchikey: str) -> str:
    return inchikey.split("-", 1)[0]


# ── tiers ────────────────────────────────────────────────────────────────


class _Fault(Exception):
    """A tier failed to answer (transport error or unexpected status)."""


def _call(fetch: Fetch, url: str) -> tuple[int, str]:
    try:
        status, body = fetch(url)
    except Exception as exc:
        raise _Fault(f"{type(exc).__name__}: {exc}") from exc
    if status >= 500 or status in (429, 403):
        raise _Fault(f"HTTP {status}")
    return status, body


def _q(name: str) -> str:
    return quote(name, safe="")


def _tier_opsin(query: str, fetch: Fetch, notes: list[str]) -> StructureReading | None:
    url = OPSIN_URL.format(name=_q(query))
    status, body = _call(fetch, url)
    if status in (400, 404):
        return None
    if status != 200:
        raise _Fault(f"HTTP {status}")
    data = json.loads(body)
    if data.get("status") != "SUCCESS" or not data.get("smiles"):
        return None
    return _candidate(
        smiles=str(data["smiles"]),
        inchikey=str(data.get("stdinchikey") or ""),
        name=query,
        source="OPSIN",
        source_ref=url,
        notes=notes,
    )


def _pubchem_props(cids: list[int], fetch: Fetch) -> list[dict[str, Any]]:
    url = PUBCHEM_PROPS_URL.format(cids=",".join(str(c) for c in cids))
    status, body = _call(fetch, url)
    if status != 200:
        raise _Fault(f"PubChem properties HTTP {status}")
    try:
        rows = json.loads(body)["PropertyTable"]["Properties"]
        if not isinstance(rows, list):
            raise ValueError("invalid property list")
        return [r for r in rows if isinstance(r, dict)]
    except (KeyError, TypeError, ValueError) as exc:
        raise _Fault("invalid PubChem property response") from exc


def _pubchem_cids(url: str, fetch: Fetch) -> list[int]:
    status, body = _call(fetch, url)
    if status in (400, 404):
        return []
    if status != 200:
        raise _Fault(f"HTTP {status}")
    try:
        cids = json.loads(body)["IdentifierList"]["CID"]
        if not isinstance(cids, list) or any(type(c) is not int or c < 1 for c in cids):
            raise ValueError("invalid CID list")
        return list(dict.fromkeys(cids))
    except (KeyError, TypeError, ValueError) as exc:
        raise _Fault("invalid PubChem identifier response") from exc


def _tier_pubchem(query: str, fetch: Fetch, notes: list[str]) -> list[StructureReading]:
    cids = _pubchem_cids(PUBCHEM_CIDS_URL.format(name=_q(query)), fetch)
    return _pubchem_readings(query, cids, fetch, notes)


def _pubchem_readings(
    query: str, cids: list[int], fetch: Fetch, notes: list[str]
) -> list[StructureReading]:
    if not cids:
        return []
    out: list[StructureReading] = []
    for row in _pubchem_props(cids[:MAX_CANDIDATES], fetch):
        smiles = row.get("SMILES") or row.get("IsomericSMILES") or ""
        if not smiles:
            continue
        cid = row.get("CID")
        out.append(
            _candidate(
                smiles=str(smiles),
                inchikey=str(row.get("InChIKey") or ""),
                name=str(row.get("Title") or query),
                source=f"PubChem CID {cid}",
                source_ref=PUBCHEM_COMPOUND_URL.format(cid=cid),
                notes=notes,
            )
        )
    if len(cids) > MAX_CANDIDATES:
        notes.append(
            f"PubChem returned {len(cids)} records; first {MAX_CANDIDATES} shown"
        )
    return out


def enrich_synonyms(res: Resolution, fetch: Fetch) -> None:
    """Attach PubChem synonyms only to an already resolved structure."""
    answer = res.answer
    if answer is None:
        return
    try:
        if answer.source.startswith("PubChem CID "):
            cid = int(answer.source.removeprefix("PubChem CID "))
        elif answer.inchikey:
            cids = _pubchem_cids(PUBCHEM_KEY_URL.format(key=_q(answer.inchikey)), fetch)
            if len(cids) != 1:
                return
            cid = cids[0]
        else:
            return
        status, body = _call(fetch, PUBCHEM_SYNONYMS_URL.format(cid=cid))
        if status != 200:
            return
        for row in json.loads(body)["InformationList"]["Information"]:
            if row.get("CID") == cid:
                res.synonyms = [
                    name for name in row.get("Synonym", []) if isinstance(name, str)
                ][:256]
                return
    except (_Fault, AttributeError, KeyError, TypeError, ValueError):
        # Failure to enrich must not discard the structural answer.
        return


def _tier_cir(query: str, fetch: Fetch, notes: list[str]) -> list[StructureReading]:
    url = CIR_URL.format(name=_q(query), rep="smiles")
    status, body = _call(fetch, url)
    if status in (400, 404):
        return []
    if status != 200:
        raise _Fault(f"HTTP {status}")
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    out: list[StructureReading] = []
    for smiles in lines[:MAX_CANDIDATES]:
        inchikey = ""
        if _rdkit_canonical(smiles) is None:
            kstatus, kbody = _call(
                fetch, CIR_URL.format(name=_q(smiles), rep="stdinchikey")
            )
            if kstatus == 200:
                inchikey = kbody.strip().removeprefix("InChIKey=")
        out.append(
            _candidate(
                smiles=smiles,
                inchikey=inchikey,
                name=query,
                source="NCI/CADD CIR",
                source_ref=url,
                notes=notes,
            )
        )
    return out


def _dedupe(cands: list[StructureReading]) -> list[StructureReading]:
    seen: set[str] = set()
    out: list[StructureReading] = []
    for c in cands:
        key = c.inchikey or c.smiles
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


# ── entry point ──────────────────────────────────────────────────────────


def resolve(
    raw_query: str,
    fetch: Fetch,
    cir_fetch: Fetch | None = None,
    *,
    cir_enabled: bool = True,
    opsin_enabled: bool = True,
    opsin_fetch: Fetch | None = None,
) -> Resolution:
    """Resolve ``raw_query`` through the tiers. Never raises on upstream
    trouble: faults land in ``tiers``, and ``status='fault'`` only when
    PubChem itself failed to answer. ``cir_fetch`` lets the caller give
    the corroborating CIR leg a shorter timeout; ``cir_enabled=False``
    skips the CIR leg outright (PubChem-only mode for a CIR outage).
    ``opsin_enabled=False`` skips the OPSIN leg the same way, and
    ``opsin_fetch`` gives the OPSIN leg its own shorter timeout."""
    query = normalise_query(raw_query)
    qtype = classify_query(query)
    res = Resolution(query=query, query_type=qtype, status="not_found")
    res.canonicaliser = rdkit_version() or "none (rdkit absent; source SMILES kept)"
    notes = res.notes

    if qtype == "cas" and not cas_checksum_ok(query):
        res.status = "not_found"
        res.tiers.append(("cas-checksum", "fail"))
        notes.append(f"{query!r} fails the CAS check digit; not looked up")
        return res

    abbrev = lookup_abbreviation(query) if qtype == "abbreviation" else None
    if abbrev is not None:
        cands = [
            _candidate(
                smiles=smi,
                inchikey="",
                name=name,
                source="precis abbreviation table",
                notes=notes,
            )
            for name, smi in abbrev
        ]
        res.tiers.append(("abbreviations", "hit"))
        res.candidates = cands
        res.status = "resolved" if len(cands) == 1 else "ambiguous"
        return res

    faulted = False

    def run(tier: str, fn: Callable[[], Any]) -> Any:
        nonlocal faulted
        try:
            got = fn()
        except _Fault as exc:
            faulted = True
            res.tiers.append((tier, f"fault: {exc}"))
            return None
        res.tiers.append((tier, "hit" if got else "miss"))
        return got

    if qtype == "formula":
        url = PUBCHEM_FORMULA_URL.format(formula=_q(query))
        cids = run("PubChem formula", lambda: _pubchem_cids(url, fetch)) or []
        if cids:
            readings = (
                run(
                    "PubChem properties",
                    lambda: _pubchem_readings(query, cids, fetch, notes),
                )
                or []
            )
            res.candidates = readings
            if len(cids) > 1:
                res.status = "ambiguous"
                notes.append("The formula identifies multiple PubChem records.")
                if len(readings) < min(len(cids), MAX_CANDIDATES):
                    notes.append("PubChem properties are INCOMPLETE")
                if len(cids) >= MAX_CANDIDATES:
                    notes.append(f"Formula candidates capped at {MAX_CANDIDATES}.")
            elif len(readings) == 1 and readings[0].source == f"PubChem CID {cids[0]}":
                res.status = "resolved"
            else:
                res.status = "fault"
        elif faulted:
            res.status = "fault"
        return res

    if qtype != "name":
        res.tiers.append(("OPSIN", "skipped (CAS number)"))
    elif not opsin_enabled:
        res.tiers.append(("OPSIN", "skipped (disabled)"))
    else:
        opsin = run("OPSIN", lambda: _tier_opsin(query, opsin_fetch or fetch, notes))
        if opsin is not None:
            res.candidates = [opsin]
            res.status = "resolved"
            return res
    opsin_state = res.tiers[-1][1]

    pubchem = _dedupe(run("PubChem", lambda: _tier_pubchem(query, fetch, notes)) or [])
    pubchem_faulted = res.tiers[-1][1].startswith("fault")
    if cir_enabled:
        cir = _dedupe(
            run("CIR", lambda: _tier_cir(query, cir_fetch or fetch, notes)) or []
        )
        cir_answered = not res.tiers[-1][1].startswith("fault")
    else:
        cir = []
        cir_answered = False
        res.tiers.append(("CIR", "skipped (disabled)"))

    if pubchem:
        if len(pubchem) > 1:
            res.candidates, res.status = pubchem, "ambiguous"
            return res
        best = pubchem[0]
        conflicts = [
            c for c in cir if _skeleton(c.inchikey) != _skeleton(best.inchikey)
        ]
        if conflicts:
            res.candidates = _dedupe([best, *conflicts])
            res.status = "ambiguous"
            notes.append("PubChem and CIR read this name as different structures")
            return res
        if qtype == "name" and underspecified_locants(query, best.name):
            variants: list[StructureReading] = []
            probes = answered = 0
            if opsin_state == "miss":
                variants, probes, answered = _locant_isomers(
                    best, opsin_fetch or fetch, notes
                )
                res.tiers.append(
                    (
                        "OPSIN-locants",
                        f"{len(variants)} readings ({answered} of {probes} probes"
                        " answered)"
                        if answered < probes
                        else f"{len(variants)} readings ({probes} probes)",
                    )
                )
            elif not opsin_enabled:
                notes.append("locant isomers not enumerated: OPSIN is disabled")
            else:
                notes.append("locant isomers not enumerated: OPSIN did not answer")
            res.candidates = _dedupe([best, *variants])
            res.status = "ambiguous"
            notes.append(
                f"the name does not fix substituent positions; PubChem picked "
                f"{best.name}. Ask for the isomer you mean by its full name "
                "or CAS number"
            )
            return res
        stereo = [c for c in cir if c.inchikey != best.inchikey]
        if stereo:
            notes.append(
                "CIR agrees on connectivity but differs in stereo/charge layer "
                f"({stereo[0].inchikey}); PubChem's reading is reported"
            )
        elif cir:
            notes.append("CIR agrees")
        elif cir_answered:
            notes.append("not corroborated: CIR gave no answer")
        else:
            notes.append("uncorroborated: CIR unavailable")
        res.candidates, res.status = [best], "resolved"
        return res

    if cir:
        res.candidates = cir
        res.status = "resolved" if len(cir) == 1 else "ambiguous"
        return res

    # PubChem is the authoritative tier: a PubChem miss is a real "not
    # found" even when the corroborating CIR leg is unreachable or off.
    if pubchem_faulted:
        res.status = "fault"
    else:
        res.status = "not_found"
        if not cir_enabled and not opsin_enabled:
            notes.append("PubChem found nothing; OPSIN and CIR are disabled")
        elif not cir_enabled:
            notes.append("OPSIN and PubChem found nothing; CIR is disabled")
        elif not opsin_enabled:
            notes.append("PubChem found nothing; OPSIN is disabled")
        elif faulted:
            notes.append("CIR was unreachable; OPSIN and PubChem found nothing")
    return res


_LOCANT_RE = re.compile(r"\b\d+(?:,\d+)*-")


def underspecified_locants(query: str, title: str) -> bool:
    """True when ``title`` is ``query`` plus numeric locants only, e.g.
    "dichloroethane" → "1,1-Dichloroethane", "propanol" → "1-Propanol":
    the name left the substituent positions open and the registry picked
    one isomer. Stereo descriptors are not locants and do not count."""
    if not _LOCANT_RE.search(title):
        return False

    def flat(s: str) -> str:
        return re.sub(r"[\s\-]", "", s).casefold()

    return flat(_LOCANT_RE.sub("", title)) == flat(query) and flat(title) != flat(query)


#: Cap on OPSIN probes while enumerating the locant variants of an
#: underspecified name (gr491590): keeps the refusal cheap on a large
#: parent. The sweep works outward in max-locant order, so every isomer
#: a small parent admits is found before the cap binds.
_MAX_LOCANT_PROBES = 16


def _locant_isomers(
    pick: StructureReading, fetch: Fetch, notes: list[str]
) -> tuple[list[StructureReading], int, int]:
    """OPSIN-resolve every other locant variant of the refused name.

    ``pick``'s title carries the locant tuple the registry chose
    ("1,1-Dichloroethane" for "dichloroethane"); the remaining readings
    are the other locant multisets of the same arity the parent admits.
    OPSIN rejects a locant past the parent's positions (404/FAILURE —
    "Cannot find in scope fragment with atom with locant N"), so the
    sweep ends on the first all-miss ring; equivalent locant orders
    ("2,2-dichloroethane") parse to the same structure and dedupe away.
    Returns ``(readings, probes, answered)`` — ``readings`` excludes the
    pick's own structure. When OPSIN faults mid-sweep (timeout, 429, open
    breaker) the sweep stops, keeps what it found and says so in ``notes``
    ("k of n locant probes answered"): a partial list is never presented
    as complete.
    """
    blocks = _LOCANT_RE.findall(pick.name)
    if len(blocks) != 1:
        return [], 0, 0
    pick_locants = tuple(int(x) for x in blocks[0].rstrip("-").split(","))
    k = len(pick_locants)
    stem = _LOCANT_RE.sub("", pick.name, count=1)
    if not stem:
        return [], 0, 0
    seen = {pick.inchikey or pick.smiles}
    found: list[StructureReading] = []
    probes = answered = 0
    for maxloc in itertools.count(1):
        tried = ok = False
        for combo in itertools.combinations_with_replacement(range(1, maxloc + 1), k):
            if combo[-1] != maxloc or combo == pick_locants:
                continue
            if probes >= _MAX_LOCANT_PROBES:
                notes.append(
                    f"locant enumeration stopped after {probes} OPSIN probes; "
                    "a bigger parent's isomers may be missing"
                )
                return found, probes, answered
            probes += 1
            tried = True
            variant = "-".join((",".join(str(i) for i in combo), stem))
            try:
                got = _tier_opsin(variant, fetch, notes)
            except _Fault as exc:
                notes.append(
                    f"{answered} of {probes} locant probes answered; OPSIN "
                    f"failed on probe {probes} ({exc}) and the sweep stopped. "
                    "The isomer list is INCOMPLETE"
                )
                return found, probes, answered
            answered += 1
            if got is None:
                continue
            ok = True
            if (got.inchikey or got.smiles) not in seen:
                seen.add(got.inchikey or got.smiles)
                found.append(got)
        if tried and not ok:
            return found, probes, answered
    return found, probes, answered


def http_fetch(timeout_s: float = 20.0, attempts: int = 3) -> Fetch:
    """Production fetcher for PubChem: SSRF-pinned ``safe_get`` per call,
    through the politeness core under service ``pubchem`` (limiter token per
    attempt, jittered backoff on 429/5xx and transport errors, Retry-After,
    breaker). The query is agent-supplied and rides the URL path; the hosts
    are fixed. This is an interactive path: ``attempts`` is the total tries
    (1 disables retry), sleeps are capped at 8 s and a limiter wait at 5 s.
    A connect-phase stall is offered to ``stall_capture`` as before."""
    from dataclasses import replace

    from precis.utils.http import (
        _is_handshake_failure,
        http_client,
        policy_for,
        polite_user_agent,
        with_backoff,
    )
    from precis.utils.safe_fetch import safe_get
    from precis.utils.stall_capture import maybe_capture

    policy = replace(
        policy_for("pubchem"), attempts=attempts, cap=8.0, limiter_wait_s=5.0
    )
    host = "pubchem.ncbi.nlm.nih.gov"

    def fetch(url: str) -> tuple[int, str]:
        def send() -> Any:
            try:
                return safe_get(client, url)
            except Exception as exc:
                if _is_handshake_failure(exc):
                    maybe_capture(exc, host)
                raise

        with http_client(timeout=timeout_s, user_agent=polite_user_agent()) as client:
            resp = with_backoff(send, service="pubchem", policy=policy)
        return resp.status_code, resp.text

    return fetch


#: Identifies us to EBI/NCI (public repo URL; no personal contact literal).
POLITE_USER_AGENT = "precis-mcp/1.0 (+https://github.com/retospect/precis-mcp)"

#: EBI publishes no numeric limit for the OPSIN web service; its page asks
#: bulk users to run OPSIN locally, and the EMBL-EBI terms of use block
#: anyone whose load "prevents, or is likely to prevent" service to others
#: (https://www.ebi.ac.uk/opsin/, https://www.ebi.ac.uk/about/terms-of-use).
#: So: serial (<= 1 in flight), >= 1 s apart plus jitter, short timeouts,
#: three attempts with full-jitter backoff honouring Retry-After, and a
#: breaker that parks the leg for two minutes after three failures.
OPSIN_POLICY = Policy(
    attempts=3,
    base=0.5,
    cap=4.0,
    breaker_threshold=5,
    breaker_cooldown=120.0,
    min_interval=1.0,
    spacing_jitter=0.25,
    label="OPSIN",
)
#: CIR only corroborates and has been unreachable (TLS stalls): one
#: attempt, and two failures park it so a dead CIR stops costing every get.
CIR_POLICY = Policy(
    attempts=1,
    breaker_threshold=2,
    breaker_cooldown=120.0,
    label="CIR",
)
#: OPSIN parses are deterministic: a hit holds for a week, a miss a day.
_OPSIN_HIT_TTL_S = 7 * 86400.0
_OPSIN_MISS_TTL_S = 86400.0

_ANSWER_CACHE: dict[str, tuple[float, int, str]] = {}
_ANSWER_LOCK = threading.Lock()
#: One request in flight per service: with_backoff's spacing is an unlocked
#: read-then-sleep, so concurrent callers would otherwise all fire at once.
_SERVICE_LOCKS: dict[str, threading.Lock] = {}


def clear_answer_cache() -> None:
    """Drop cached OPSIN answers (tests, operator)."""
    with _ANSWER_LOCK:
        _ANSWER_CACHE.clear()


def polite_fetch(
    service: str,
    policy: Policy,
    *,
    timeout_s: float = 6.0,
    connect_s: float = 3.0,
    cache: bool = False,
    clock: Callable[[], float] = time.time,
) -> Fetch:
    """A ``Fetch`` that goes through ``pcb._http.with_backoff`` (spacing,
    jittered backoff, ``Retry-After``, breaker) under the ``service`` key,
    with a short timeout and an identifying User-Agent. ``cache=True``
    keeps 200/400/404 answers in-process (negatives included). Retry
    exhaustion or an open breaker raises, which ``_call`` reports as a
    fault. The shared ``opsin`` rate-limit row is honoured when present
    (fail-open without it)."""
    import httpx

    from precis.utils import rate_limit
    from precis.utils.http import http_client
    from precis.utils.safe_fetch import safe_get
    from precis.vendor._http import with_backoff

    def fetch(url: str) -> tuple[int, str]:
        if cache:
            with _ANSWER_LOCK:
                hit = _ANSWER_CACHE.get(url)
            if hit is not None and hit[0] > clock():
                return hit[1], hit[2]

        def send() -> httpx.Response:
            rate_limit.acquire(service.lower(), max_wait_s=5.0)
            timeout = httpx.Timeout(timeout_s, connect=connect_s)
            with http_client(timeout=timeout, user_agent=POLITE_USER_AGENT) as client:
                return safe_get(client, url)

        with _SERVICE_LOCKS.setdefault(service, threading.Lock()):
            resp = with_backoff(send, service=service, policy=policy)
        if cache and resp.status_code in (200, 400, 404):
            ttl = _OPSIN_HIT_TTL_S if resp.status_code == 200 else _OPSIN_MISS_TTL_S
            with _ANSWER_LOCK:
                _ANSWER_CACHE[url] = (clock() + ttl, resp.status_code, resp.text)
        return resp.status_code, resp.text

    return fetch


__all__ = [
    "CIR_POLICY",
    "OPSIN_POLICY",
    "Fetch",
    "Resolution",
    "StructureReading",
    "abbreviation_table",
    "cas_checksum_ok",
    "classify_query",
    "clear_answer_cache",
    "http_fetch",
    "normalise_query",
    "polite_fetch",
    "resolve",
]
