# PubChem Annotations for ADMET, SBDD, and Cheminformatics

This guide explains how to curate hash-pinned PubChem compound descriptors and multi-source annotations for ADMET, structure-based drug design (SBDD), cheminformatics, and toxicology datasets.

## What `pubchem.compounds` Includes

Every `pubchem.compounds` table records 24 deterministic compound descriptors that are identical whether fetched from the PUG-REST CSV API or from PubChem 2D `CURRENT-Full/SDF` bulk dumps ([ADR 0035](../adr/0035-pubchem-fetch-paths.md), [ADR 0102](../adr/0102-pubchem-descriptors-pointers-and-prefetch.md)).

- **Identity and structure:** `cid`, `molecular_formula`, `iupac_name`, `smiles`, `connectivity_smiles`, `inchi`, and `inchikey`.
- **Mass and charge:** verbatim `molecular_weight`, `exact_mass`, `monoisotopic_mass`, and formal `charge`.
- **Physicochemical and drug-likeness descriptors:** `xlogp` (XLogP3), `tpsa`, `complexity`, `h_bond_donor_count`, `h_bond_acceptor_count`, `rotatable_bond_count`, and `heavy_atom_count`.
- **Stereochemistry, mixtures, and fingerprints:** `isotope_atom_count`, `defined_atom_stereo_count`, `undefined_atom_stereo_count`, `defined_bond_stereo_count`, `undefined_bond_stereo_count`, `covalent_unit_count`, and `fingerprint_2d` (the 881-bit CACTVS substructure fingerprint).

Every compound row carries its PUG-REST `CreationDate` in `_public_on` (`_public_precision = "day"` when dated), which enables half-open temporal splits with `provsnap derive --transform date_window`.

## Curated Heading Coverage for ADMET, SBDD, and Toxicology

PubChem lists 552 `Compound` annotation headings across more than 130 depositors.
When a recipe requests a plain heading such as `Solubility`, provsnap automatically reads its `Solubility (Complete)` HSDB variant as well so long records are never silently truncated ([ADR 0035](../adr/0035-pubchem-fetch-paths.md)).
During planning, provsnap caches prefetched heading pages and reuses them during fetch so each page is requested once ([ADR 0102](../adr/0102-pubchem-descriptors-pointers-and-prefetch.md)).

The deterministic derivation `provsnap.pubchem_parse_annotations` (version 2, [ADR 0103](../adr/0103-pubchem-json-unpacking-annotation-parsers.md)) unpacks canonical PUG-View `Value` JSON (`StringWithMarkup`, `Number` with `Unit`, `Boolean`, `DateISO8601`, and `ExternalTableName` with `ExternalTableNumRows`) while discarding `Markup` offsets, applies `source_dsn`-aware rules, and covers four major research domains:

| Domain | Supported Headings | Primary Output Columns |
| --- | --- | --- |
| **Physicochemical and Cheminformatics** | `Solubility`, `LogP`, `LogS`, `Hydrophobicity`, `Dissociation Constants`, `Melting Point`, `Boiling Point`, `Density`, `Vapor Pressure`, `Flash Point`, `Refractive Index`, `Autoignition Temperature`, `Decomposition`, `Vapor Density`, `Henry's Law Constant`, `Surface Tension`, `Viscosity`, `Optical Rotation`, `pH`, `Ionization Potential`, `Ionization Efficiency`, `Heat of Combustion`, `Heat of Vaporization`, `Acid Value`, `Relative Evaporation Rate`, `Lower Explosive Limit (LEL)`, `Upper Explosive Limit (UEL)`, `Collision Cross Section`, `Kovats Retention Index`, `Odor Threshold` | `parsed_value`, `parsed_value_high`, `parsed_unit`, `parsed_relation`, `temperature_c`, `parsed_text` (for adducts or polarity) |
| **ADMET and Environmental Fate** | `Caco2 Permeability`, `Protein Binding`, `Biological Half-Life`, `Absorption, Distribution and Excretion`, `Environmental Bioconcentration`, `Soil Adsorption/Mobility`, `Volatilization from Water/Soil`, `Route of Administration` | `parsed_value`, `parsed_value_high`, `parsed_unit`, `endpoint`, `parsed_text` |
| **Toxicology and Safety** | `Toxicity`, `Toxicity Summary`, `Acute Effects`, `Non-Human Toxicity Values`, `Human Toxicity Values`, `Ecotoxicity Values`, `Toxicity Data`, `Threshold Limit Values (TLV)`, `Permissible Exposure Limit (PEL)`, `Recommended Exposure Limit (REL)`, `Immediately Dangerous to Life or Health (IDLH)`, `Occupational Exposure Limits (OEL)`, `EPA Provisional Peer-Reviewed Toxicity Values`, `EPA Human Health Benchmarks for Pharmaceuticals`, `RAIS Toxicity Values`, `Carcinogen Classification`, `Evidence for Carcinogenicity`, `NFPA Hazard Classification`, `Black Box Warning`, `Endocrine Disruptors`, `Drug Induced Liver Injury`, `Reactive Group`, `Reactivity Alerts` | `parsed_value`, `parsed_value_high`, `parsed_unit`, `endpoint`, `parsed_text` |
| **SBDD, Clinical, and Identifiers** | `Max Phase`, `ATC Code`, `DrugBank ID`, `PharmGKB ID`, `DrugCentral`, `PDBe Structure Code`, `PDBe Ligand Code`, `Drug Classes`, `Cellular Locations`, plus any heading carrying `ExternalTableName` pointers | `parsed_value`, `parsed_text`, `endpoint`, `parser_rule` |

Raw `pubchem.annotations` rows remain immutable in the parent snapshot.
Every derived row in `derived.pubchem_parsed_annotations` links back to its parent `annotation_id`, records `item_count`, and tags the exact `parser_rule` (or `"unparsed"` when narrative prose holds no unambiguous measurement).

## Depositor Licensing and Filtering

PubChem aggregates records from government agencies, open repositories, academic consortia, and commercial publishers under different legal terms.
The shipped license registry (`src/provsnap/licenses/registry.toml`, version `2026-12-09`) maps 127 verified PubChem annotation depositors by their immutable `source_dsn`:

- **Commercial-friendly public domain and permissive depositors** include `Hazardous Substances Data Bank (HSDB)`, `FDA Orange Book`, `FDA Pharm Classes`, `Drugs@FDA`, `FDA Liver Toxicity Knowledge Base (LTKB)`, `LiverTox`, `EPA Toxicity Values Database (ToxValDB)`, `EPA Integrated Risk Information System (IRIS)`, `EPA Pesticide Ecotoxicity Database`, `NIOSH`, `OSHA`, `ATSDR`, `LactMed`, `NCI Cancer Drugs`, `NCI Investigational Drugs`, `NTP Technical Reports`, `USDA APHIS Chemical Effects Database`, `SangsterLogP` (`CC-BY-4.0`), `NORMAN Suspect List Exchange` (`CC-BY-4.0`), `ILO-WHO International Chemical Safety Cards (ICSCs)` (`CC-BY-4.0`), `ChEBI` (`CC-BY-4.0`), `LIPID MAPS` (`CC-BY-4.0`), `Open Targets` (`CC0-1.0`), `RCSB PDB` (`CC0-1.0`), and `Protein Data Bank in Europe (PDBe)` (`CC0-1.0`).
- **Share-alike depositors** include `ChEMBL` (`CC-BY-SA-3.0`), `DrugCentral` (`CC-BY-SA-4.0`), `ClinPGx` (`CC-BY-SA-4.0`), and `IUPHAR/BPS Guide to PHARMACOLOGY` (`CC-BY-SA-4.0`).
- **Noncommercial depositors** include `DrugBank` (`CC-BY-NC-4.0`), `Human Metabolome Database (HMDB)` (`CC-BY-NC-4.0`), `IUPAC Digitized pKa Dataset` (`CC-BY-NC-4.0`), `WHO ATC` (`CC-BY-NC-4.0`), `StatPearls` (`CC-BY-NC-ND-4.0`), `Joint FAO/WHO Expert Committee on Food Additives (JECFA)` (`CC-BY-NC-SA-3.0-IGO`), and `WHO Model Lists of Essential Medicines` (`CC-BY-NC-SA-3.0-IGO`).
- **Unlisted depositors** such as `NIST Mass Spectrometry Data Center`, `CAMEO Chemicals`, `Haz-Map`, `Toxin and Toxin Target Database (T3DB)`, `CCSbase`, and commercial literature publishers have mixed, custom, or proprietary terms and stay conservatively tagged as `LicenseRef-provsnap-unverified`.

You can filter by depositor or by license label directly inside a recipe, or lock everything first and split commercial and academic subsets later with `provsnap derive --transform license_filter`.

## Starter Recipe: Commercial-Clean ADMET and Physicochemical Properties

This recipe locks compounds alongside `LogP`, `Solubility`, `Dissociation Constants`, `Vapor Pressure`, and `Non-Human Toxicity Values` restricted to verified public-domain and `CC-BY-4.0` depositors.

```toml
name = "pubchem-admet-commercial"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["compounds", "annotations", "annotation_compound_links"]

[source.select.compounds]
ids = ["2244", "3672", "2519", "1983"]

[[source.select.compounds.headings]]
heading = "LogP"
sources = { include = ["Hazardous Substances Data Bank (HSDB)", "SangsterLogP"] }

[[source.select.compounds.headings]]
heading = "Solubility"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }

[[source.select.compounds.headings]]
heading = "Dissociation Constants"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }

[[source.select.compounds.headings]]
heading = "Vapor Pressure"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }

[[source.select.compounds.headings]]
heading = "Non-Human Toxicity Values"
sources = { include = ["Hazardous Substances Data Bank (HSDB)"] }
```

Lock the recipe, inspect licenses, parse measurements, and merge `(Complete)` HSDB records:

```bash
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock examples/pubchem-admet.toml --output admet.lock
provsnap licenses admet.lock
provsnap derive admet.lock --transform pubchem_parse_annotations --output admet-parsed.lock
provsnap derive admet.lock --transform pubchem_merge_compounds --output admet-merged.lock
```

## Starter Recipe: SBDD Clinical Phase, Identifiers, and Safety

Combine clinical stage, ATC classification, black-box warnings, liver injury, and carcinogenicity annotations for a target compound panel:

```toml
name = "pubchem-sbdd-tox-panel"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["compounds", "annotations", "annotation_compound_links"]

[source.select.compounds]
ids = ["2244", "5291", "176870", "123631"]

[[source.select.compounds.headings]]
heading = "Max Phase"
sources = { include = ["ChEMBL"] }

[[source.select.compounds.headings]]
heading = "Black Box Warning"
sources = { include = ["ChEMBL"] }

[[source.select.compounds.headings]]
heading = "DrugCentral"
sources = { include = ["DrugCentral"] }

[[source.select.compounds.headings]]
heading = "ATC Code"
sources = { include = ["NORMAN Suspect List Exchange"] }

[[source.select.compounds.headings]]
heading = "Drug Induced Liver Injury"
sources = { include = ["FDA Liver Toxicity Knowledge Base (LTKB)"] }
```

## Binding Affinity Through Version-Pinned BioAssays

In PubChem, quantitative protein-ligand binding affinities (`Ki`, `Kd`, `IC50`, `EC50`, and `AC50`) live in PubChem BioAssay rather than inline PUG-View annotations (where `Drug Targets` and `Chemical-Target Interactions` are pointer tables).
Use `[source.select.assays]` to pin exact `(version, revision)` BioAssay tables from depositors such as `BindingDB` (`CC-BY-3.0`), `ChEMBL` (`CC-BY-SA-3.0`), `IUPHAR/BPS Guide to PHARMACOLOGY` (`CC-BY-SA-4.0`), `NCGC`, and `DTP/NCI` alongside `pubchem.compounds` and `PDBe Structure Code` annotations ([ADR 0057](../adr/0057-pubchem-bioactivities.md)).

```toml
name = "pubchem-binding-affinity"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = [
  "compounds",
  "annotations",
  "annotation_compound_links",
  "bioactivities",
  "bioactivity_compound_links",
  "bioactivity_target_links",
]

[source.select.compounds]
ids = ["2244", "5291", "176870", "123631"]

[[source.select.compounds.headings]]
heading = "PDBe Structure Code"
sources = { include = ["Protein Data Bank in Europe (PDBe)"] }

[source.select.assays]
ids = ["1798641", "1170824", "2013816", "705592"]
sources = { include = ["BindingDB", "ChEMBL"] }
```

Each pinned assay emits `exact`-tier `pubchem.bioactivities` rows (with verbatim `result_values` JSON for `Ki`, `Kd`, or `IC50` columns), `pubchem.bioactivity_compound_links`, and `pubchem.bioactivity_target_links` (carrying UniProt target accessions).
When combining PubChem BioAssays with a direct `chembl` SQLite query in the same study, run `provsnap derive affinity.lock --transform chembl_pubchem_dedup --output affinity-dedup.lock` to flag ChEMBL-deposited rows explicitly before merging.

## External Table Pointers

Some PubChem annotations (such as `EPA Ecotoxicity`, `IUPAC Digitized pKa Dataset` under `Dissociation Constants`, and `EPA Toxicity Values Database (ToxValDB)` under `Occupational Exposure Limits (OEL)`) store a pointer object (`{"ExternalTableName": "...", "ExternalTableNumRows": N}`) instead of inline text.
`PubchemAdapter` marks every such annotation with `is_pointer = true` and preserves its `external_table_name` and verbatim `value_text`.
Because PubChem's undocumented `sdqagent.cgi` endpoint returned HTTP 404 across all 22 collections we probed on 2026-12-09 ([ADR 0102](../adr/0102-pubchem-descriptors-pointers-and-prefetch.md)), provsnap never calls undocumented SDQ endpoints.
Instead, `provsnap.pubchem_parse_annotations` extracts the normalized external collection name into `parsed_text` (with `parser_rule = "pointer.external_table"`, `endpoint = "external_table"`, and `parsed_value` set to `ExternalTableNumRows` when present), letting you cross-link directly to official adapters such as `rcsb` and `chembl`.

## Request Ceilings and Politeness

By default, `PubchemAdapter` enforces a ceiling of 500 API requests to `https://pubchem.ncbi.nlm.nih.gov` and limits traffic to 4 requests per second with automatic `X-Throttling-Control` backoff ([ADR 0060](../adr/0060-pubchem-rate-and-throttling-status.md)).
For large whole-heading harvests that span hundreds of pages, raise the per-run ceiling explicitly and run during off-peak hours (evenings and weekends US Eastern time):

```bash
provsnap lock large-admet.toml \
  --max-requests https://pubchem.ncbi.nlm.nih.gov=2000 \
  --output large-admet.lock
```

Once a snapshot is locked, run all parsing, license filtering, merging, and temporal splitting locally through `provsnap derive` without making another network request to PubChem.
