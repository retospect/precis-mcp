---
id: precis-chem-help
family: tools
title: precis — chemical identifier to SMILES
summary: Resolve a chemical name, formula, CAS number or lab abbreviation to canonical SMILES + InChIKey, with the source named and ambiguity refused
answers:
  - how do I turn a chemical name into a SMILES string?
  - how do I look up a CAS number?
  - can I look up a molecular formula?
  - what does DCM / TEA / Boc2O mean as a structure?
  - why did my chemical name come back ambiguous?
applies-to: chem/get, chem/tag, chem/link
tags: [external-sources]
kinds: [chem, rxn, route]
status: active
---

# precis-chem-help — chemical identifier to SMILES

`get {"path": "chem/get", "id": "<name | formula | CAS | abbreviation>"}` returns canonical
SMILES and the InChIKey for one compound. Use it before you write a
SMILES by hand into `create {"path": "rxn/put", "rxn_smiles": "<rxn_smiles>"}` or
`create {"path": "route/put", "target": "<target>"}`: a SMILES written from memory is the
most common silent error in a chemistry record.

```
get {"path": "chem/get", "id": "aspirin"}
get {"path": "chem/get", "id": "50-78-2"}            # CAS number, check digit verified
get {"path": "chem/get", "id": "2-acetyloxybenzoic acid"}
get {"path": "chem/get", "id": "DCM"}                # lab shorthand
get {"path": "chem/get", "id": "C4H10"}              # formula, refused if multiple CIDs match
```

A resolved answer looks like this:

```
aspirin (name) → resolved
smiles:   CC(=O)Oc1ccccc1C(=O)O
inchikey: BSYNRYMUTXBXSQ-UHFFFAOYSA-N
name:     Aspirin
source:   PubChem CID 2244 — https://pubchem.ncbi.nlm.nih.gov/compound/2244
tried:    OPSIN: miss · PubChem: hit · CIR: hit
note: CIR agrees
```

Copy the `smiles:` line as it is. Cite the `source:` line when the
structure matters to a claim.

## Where the answer comes from

The resolver tries these sources in order and stops at the first answer:

1. **Abbreviation table.** About 45 common solvents and reagents (DCM,
   THF, DMF, Et3N, DIPEA, Boc2O, mCPBA, …). It needs no network.
   Matching ignores case.
2. **OPSIN.** It parses systematic IUPAC names. A successful parse has
   only one meaning, so it is never ambiguous. CAS numbers skip it.
   It can be switched off with the `chem.opsin_enabled` setting when
   the service stalls; like `chem.cir_enabled`, the lookup then skips
   the leg instead of waiting out its connect timeout.
3. **PubChem.** It covers trivial names, trade names and CAS numbers.
4. **NCI/CADD CIR.** It is used when PubChem has no record. When PubChem
   does answer, CIR checks that answer. It can be switched off with the
   `chem.cir_enabled` setting when the service is down; the lookup then
   skips the leg instead of waiting out its connect timeout.

When rdkit is installed, the SMILES is canonicalised with rdkit and the
InChIKey is computed from it. The `canonical:` line names the rdkit
version. If the source's own InChIKey disagrees, a `note:` line says so.

After CAS and curated shorthand checks, an exact molecular formula with
element symbols in standard case is classified as `formula`. Formula
queries go directly to PubChem fastformula for matching compound IDs
(CIDs), followed by a PubChem properties lookup for the structures.

## Ambiguity is refused

The resolver gives no SMILES when an identifier has more than one reading.
Instead it lists the readings with their sources:

- shorthand with several meanings: `TEA` (triethylamine or
  triethanolamine), `DCE`, `DMA`, `DMP`;
- PubChem returning several records for one name;
- PubChem fastformula returning multiple CIDs for one formula, even when
  structural properties are available for only one candidate;
- PubChem and CIR reading the same name as different structures. For
  example, PubChem maps the bare name "dichloroethane" to the
  1,1-isomer, while "1,2-dichloroethane" is the common solvent.

- a name that leaves substituent positions open, where PubChem's pick
  only adds numeric locants: "dichloroethane" gives 1,1-dichloroethane,
  and "propanol" gives 1-propanol. The refusal lists every positional
  isomer the name admits — the resolver probes OPSIN on each
  locant-explicit variant ("1,2-dichloroethane", …) so "dichloroethane"
  shows both the 1,1- and the 1,2- structure. When OPSIN is off or
  unreachable only PubChem's pick is listed, with a note. If one is
  what you mean, ask again with its full name.

To resolve it, ask again with the full name or the CAS number of the
reading you mean. Stereo is not checked this way, so "glucose" passes as
PubChem's D-glucose. Check the `name:` line.

## Caching and faults

Answers are cached for 30 days. This includes refusals and "not found".
To look again, pass `mode='refresh'`. If PubChem itself faulted (a
timeout or a 5xx error) and no other source answered, the call raises an
error and nothing is cached, so a retry runs the lookup again. CIR only
cross-checks: when it is unreachable or switched off
(`chem.cir_enabled`), the answer stands and carries
`note: uncorroborated: CIR unavailable` — check the `name:` line before
relying on it. `not corroborated: CIR gave no answer` means CIR was up
but had no record. `chem.opsin_enabled` switches the OPSIN leg off the
same way: systematic names then resolve from PubChem/CIR alone, and the
`tiers` line says `OPSIN: skipped (disabled)`. A CAS number with a
bad check digit is refused before any lookup.

The structured answer is stored in the cache meta as `smiles`,
`inchikey`, `status`, `candidates` and `tiers`. Resolved lookups can also
cache PubChem CID `synonyms` for narration. Synonym enrichment is
best-effort, so a structure can still resolve when synonyms are unavailable.
Bare `get {"path": "chem/get"}` lists recent lookups.

## Limits

- One compound per call. Mixtures and reaction SMILES are not parsed.
- To tell whether two SMILES are one molecule, or get a formula or mass of a SMILES
  you already hold, see [[compare-molecules]].
- Salts and hydrates come back as PubChem stores them (a
  dot-separated SMILES).
- OPSIN runs on EBI's public web service, because the image has no Java
  runtime.
