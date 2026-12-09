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

You do not need to list depositor names such as HSDB manually.
Pass `labels = [...]` on any heading to include every depositor in `registry.toml` carrying those licenses automatically, or omit filters altogether and split commercial and academic subsets later with `provsnap derive --transform license_filter`.

## Starter Recipe: Commercial-Clean ADMET and Physicochemical Properties

This recipe locks compounds alongside `LogP`, `Solubility`, `Dissociation Constants`, `Vapor Pressure`, and `Non-Human Toxicity Values` restricted by license `labels` to verified public-domain and `CC-BY-4.0` depositors (automatically capturing HSDB, FDA, EPA, `NIOSH`, SangsterLogP, and other permissive sources without naming each depositor).

```toml
name = "pubchem-admet-commercial"
version = "1"

[[source]]
id = "pubchem"

[source.select]
record_sets = ["compounds", "annotations", "annotation_compound_links"]

[source.select.compounds]
ids = ["2244", "3672", "2519", "1983"]
headings = [
  { heading = "LogP", labels = ["CC0-1.0", "LicenseRef-us-government-public-domain", "CC-BY-4.0"] },
  { heading = "Solubility", labels = ["CC0-1.0", "LicenseRef-us-government-public-domain", "CC-BY-4.0"] },
  { heading = "Dissociation Constants", labels = ["CC0-1.0", "LicenseRef-us-government-public-domain", "CC-BY-4.0"] },
  { heading = "Vapor Pressure", labels = ["CC0-1.0", "LicenseRef-us-government-public-domain", "CC-BY-4.0"] },
  { heading = "Non-Human Toxicity Values", labels = ["CC0-1.0", "LicenseRef-us-government-public-domain", "CC-BY-4.0"] },
]
```

Lock the recipe, inspect licenses, derive an analysis-ready compound-annotation Parquet table, and export it with Croissant 1.1 metadata:

```bash
export PROVSNAP_CONTACT="you@institution.edu"
provsnap lock examples/pubchem-admet.toml --output admet.lock
provsnap licenses admet.lock
provsnap derive admet.lock \
  --transform pubchem_compound_annotations \
  --output admet-analysis.lock
provsnap export admet-analysis.lock ./admet-parquet --format parquet --paper-kit
```

You can also derive the 1-to-1 parsed annotation table (`--transform pubchem_parse_annotations`) or the compound-level merged table (`--transform pubchem_merge_compounds`) directly from `admet.lock`.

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

## Binding Affinity, Experimental Metadata, and Analysis-Ready Parquet Tables

In PubChem, quantitative protein-ligand binding affinities (`Ki`, `Kd`, `IC50`, `EC50`, and `AC50`) live in PubChem BioAssay rather than inline PUG-View annotations (where `Drug Targets` and `Chemical-Target Interactions` are pointer tables).
Use `[source.select.assays]` to pin exact `(version, revision)` BioAssay tables from depositors such as `BindingDB` (`CC-BY-3.0`), `ChEMBL` (`CC-BY-SA-3.0`), `IUPHAR/BPS Guide to PHARMACOLOGY` (`CC-BY-SA-4.0`), `EPA ToxCast` (`30476`), `NCGC`, and `DTP/NCI` alongside `pubchem.compounds` and `PDBe Structure Code` annotations ([ADR 0057](../adr/0057-pubchem-bioactivities.md), [ADR 0104](../adr/0104-pubchem-bioassay-metadata-and-analysis-parquet.md)).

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

Each pinned assay emits `exact`-tier `pubchem.bioactivities` rows preserving `assay_name`, `assay_source_id`, `assay_method`, `assay_description`, `assay_protocol`, `assay_comment`, `depositor_smiles`, `activity_url`, verbatim `result_values` JSON, and full CSV `RESULT_*` column definitions (`result_metadata`).
Derive and export a single flat, analysis-ready Parquet table with `pubchem_bioaffinity_table`:

```bash
provsnap lock examples/pubchem-binding-affinity.toml --output affinity.lock
provsnap derive affinity.lock \
  --transform pubchem_bioaffinity_table \
  --output affinity-analysis.lock
provsnap export affinity-analysis.lock ./affinity-parquet \
  --format parquet \
  --paper-kit
```

### What the Analysis-Ready Parquet Tables Contain

| Exported Parquet Table | Derivation Transform | Key Column Groups |
| --- | --- | --- |
| `derived.pubchem_bioaffinity.parquet` | `pubchem_bioaffinity_table` | **Identity & provenance:** `record_origin` (`assay_csv` or `bulk_summary`), `bioactivity_id`, `aid`, `version`, `revision`, `result_tag`, `sid`, `cid`, `source_name`, `source_dsn`, `assay_source_id`, `pmid`, `pdb_id`, `activity_url`, `is_chembl_duplicate`. **Binding affinity:** `activity_outcome`, `activity_score`, `activity_type`, `activity_relation`, `activity_value`, `activity_unit`, `activity_value_um`, `p_activity` (`-log10(value_M)`), `data_validity_comment`, `comment`. **Target metadata:** `target_accession`, `target_name`, `target_gene_id`, `target_tax_id`, `target_chembl_id`, `target_type`, `target_confidence`, `target_count`, `target_resolution` (`row_override`, `assay_single_target`, `assay_multi_target`, `assay_no_target`, or `bulk_row`). **Experimental context:** `assay_name`, `assay_method`, `assay_description`, `assay_protocol`, `assay_comment`. **Ligand structure & descriptors:** `depositor_smiles`, `smiles`, `connectivity_smiles`, `inchikey`, `molecular_formula`, `molecular_weight`, `xlogp`, `tpsa`. |
| `derived.pubchem_compound_annotations.parquet` | `pubchem_compound_annotations` | **Compound & descriptors:** `cid`, `smiles`, `connectivity_smiles`, `inchikey`, `molecular_formula`, `molecular_weight`, `exact_mass`, `xlogp`, `tpsa`, `complexity`, `charge`, `h_bond_donor_count`, `h_bond_acceptor_count`, `rotatable_bond_count`, `heavy_atom_count`, `covalent_unit_count`. **Annotation provenance:** `annotation_id`, `anid`, `heading`, `base_heading`, `heading_type`, `is_complete_variant`, `has_complete_sibling`, `source_name`, `source_dsn`, `source_id`, `annotation_name`, `url`, `external_table_name`, `is_pointer`. **Parsed property:** `endpoint`, `parsed_value`, `parsed_value_high`, `parsed_unit`, `parsed_relation`, `temperature_c`, `parsed_text`, `item_count`, `parser_rule`, `value_text`. |

Every exported Parquet file keeps provsnap's row-level `_license`, `_license_rule`, and `_record_sha256` columns and ships beside `croissant.json`, `ATTRIBUTION.md`, and `snapshot.lock`.
You can query the exported Parquet tables directly in Python with PyArrow, Polars, or DuckDB:

```python
import pyarrow.compute as pc
import pyarrow.parquet as pq

# Filter to high-confidence quantitative Ki/Kd/IC50 measurements with p_activity >= 6 (<= 1 uM)
bio = pq.read_table("affinity-parquet/derived.pubchem_bioaffinity.parquet")
active_exact = bio.filter(
    pc.and_(
        pc.equal(bio["activity_relation"], "="),
        pc.greater_equal(bio["p_activity"], 6.0),
    )
)

# Deduplicate HSDB plain vs (Complete) records in one filter
ann = pq.read_table("admet-parquet/derived.pubchem_compound_annotations.parquet")
preferred = ann.filter(
    pc.invert(
        pc.and_(ann["has_complete_sibling"], pc.invert(ann["is_complete_variant"]))
    )
)
```

When combining PubChem BioAssays with a direct `chembl` SQLite snapshot in the same study, pass repeatable `--chembl-aid` flags to `pubchem_bioaffinity_table` or `chembl_pubchem_dedup` to mark overlapping AIDs explicitly via `is_chembl_duplicate`.

## Offline Bulk Discovery and Streaming FTP Parsers

Because `lock-v1` requires explicit AID lists in `[source.select.assays]`, large target-focused studies benefit from discovering AIDs offline against PubChem's bulk catalog (`Bioassay/Extras/bioassays.tsv.gz`) before locking exact assay versions.
`provsnap.sources.pubchem.bulk` provides bounded streaming parsers for official NCBI bulk FTP files ([ADR 0069](../adr/0069-m4-split-into-api-and-bulk-milestones.md), [ADR 0104](../adr/0104-pubchem-bioassay-metadata-and-analysis-parquet.md)):

- `parse_bioassays_tsv`: streams `Bioassay/Extras/bioassays.tsv.gz` with optional `wanted_aids`, `wanted_sources`, `wanted_uniprots`, `wanted_gene_ids`, and `wanted_tax_ids` filters for fast offline AID discovery.
- `parse_bioactivities_tsv`: streams `Bioassay/Extras/bioactivities.tsv.gz` (preserving `Activity Unit`, `PMID`, `SID Group`, `Protein Accession`, `Gene ID`, and `Target TaxID`).
- `parse_sdf_compounds` and `parse_cid_dates`: stream 2D `CURRENT-Full/SDF/*.sdf.gz` and `CID-Date.gz` with exact Merkle parity against PUG-REST CSV.
- `parse_cid_smiles`, `parse_cid_inchikey`, and `parse_cid_synonyms`: stream `CID-SMILES.gz`, `CID-InChI-Key.gz`, and `CID-Synonym-filtered.gz` filtered to `wanted_cids`.

```python
from pathlib import Path
from provsnap.sources.pubchem.bulk import parse_bioassays_tsv


def chunks(path: Path, size: int = 1024 * 1024):
    with path.open("rb") as handle:
        while data := handle.read(size):
            yield data


egfr_assays = parse_bioassays_tsv(
    chunks(Path("/path/to/bioassays.tsv.gz")),
    wanted_uniprots=frozenset({"P00533"}),
    wanted_sources=frozenset({"BindingDB", "ChEMBL"}),
)
aids = sorted({row.aid for row in egfr_assays})
```

## External Table Pointers

Some PubChem annotations (such as `EPA Ecotoxicity`, `IUPAC Digitized pKa Dataset` under `Dissociation Constants`, and `EPA Toxicity Values Database (ToxValDB)` under `Occupational Exposure Limits (OEL)`) store a pointer object (`{"ExternalTableName": "...", "ExternalTableNumRows": N}`) instead of inline text.
`PubchemAdapter` marks every such annotation with `is_pointer = true` and preserves its `external_table_name` and verbatim `value_text`.
Because PubChem's undocumented `sdqagent.cgi` endpoint returned HTTP 404 across all 22 collections we probed on 2026-12-09 ([ADR 0102](../adr/0102-pubchem-descriptors-pointers-and-prefetch.md)), provsnap never calls undocumented SDQ endpoints.
Instead, `provsnap.pubchem_parse_annotations` and `provsnap.pubchem_compound_annotations` extract the normalized external collection name into `parsed_text` (with `parser_rule = "pointer.external_table"`, `endpoint = "external_table"`, and `parsed_value` set to `ExternalTableNumRows` when present), letting you cross-link directly to official adapters such as `rcsb` and `chembl`.

## Request Ceilings, Politeness, and Current Limitations

By default, `PubchemAdapter` enforces a ceiling of 500 API requests to `https://pubchem.ncbi.nlm.nih.gov` and limits traffic to 4 requests per second with automatic `X-Throttling-Control` backoff ([ADR 0060](../adr/0060-pubchem-rate-and-throttling-status.md)).
For large whole-heading harvests that span hundreds of pages, raise the per-run ceiling explicitly and run during off-peak hours (evenings and weekends US Eastern time):

```bash
provsnap lock large-admet.toml \
  --max-requests https://pubchem.ncbi.nlm.nih.gov=2000 \
  --output large-admet.lock
```

Key scope boundaries and rough edges documented in full in [ADR 0104](../adr/0104-pubchem-bioassay-metadata-and-analysis-parquet.md):

- **Explicit AID lists and `Compound`-only headings:** `lock-v1` fixes seven raw `pubchem.*` record sets, restricts `heading_type` to `Compound`, and requires explicit AIDs in `[source.select.assays]` (use `parse_bioassays_tsv` for offline AID discovery).
- **No 3D conformers or retired SDQ tables:** 3D conformers are excluded from `pubchem.compounds` to keep API-versus-2D-SDF Merkle parity, and `ExternalTableName` pointers are never scraped through retired `sdqagent.cgi` endpoints.
- **Unparsed prose and depositor-native annotation units:** Narrative prose headings return `parser_rule = "unparsed"` rather than guessing measurements, and `derived.pubchem_compound_annotations` retains normalized depositor units (`mg/mL`, `g/L`, `mmHg`, `degC`).
- **Bulk file size and mutability:** `bioactivities.tsv.gz` is 2.9 GiB gzipped (303.8M rows, `tier = "dated"`); prefer version-pinned `pubchem.bioactivities` (`tier = "exact"`) for targeted studies and keep `MAX_BYTES >= 4 GiB` when locking bulk summaries.
- **Target identifier heterogeneity and unverified licenses:** BioAssays mix UniProt, RefSeq/GenBank, PDB chain, Gene ID, and TaxID identifiers (`derived.pubchem_bioaffinity` records `target_resolution` so multi-target assays never trigger Cartesian duplication), and `provsnap export` omits `LicenseRef-provsnap-unverified` rows by design (pass `--allow-noncommercial` for academic `CC-BY-NC` depositors).

Once a snapshot is locked, run all parsing, binding-affinity assembly, license filtering, merging, temporal splitting, and Parquet exports locally through `provsnap derive` and `provsnap export` without making another network request to PubChem.

## Probing and Auditing Transformations (`provsnap inspect`)

Before trusting a derived dataset in a benchmark or manuscript, you can audit every transformation offline with `provsnap inspect` ([ADR 0105](../adr/0105-snapshot-inspection-lineage-and-transformation-audit.md)).
`provsnap inspect` walks parent snapshots in the local store back to the raw PubChem HTTP retrievals, computes per-step row and column deltas, summarizes annotation parsing hit rates and binding-affinity target resolution, and displays side-by-side raw-versus-transformed records.

```bash
# Quick terminal flow diagram, parsing/affinity audit, and 5 traced records
provsnap inspect affinity-analysis.lock

# Inspect every row for one BioAssay with decoded raw HTTP payload previews
provsnap inspect affinity-analysis.lock \
  --aid 1798641 \
  --all \
  --raw-preview

# Audit unparsed rows under a specific annotation heading
provsnap inspect admet-analysis.lock \
  --heading Solubility \
  --rule unparsed \
  --sample 20

# Generate a standalone Markdown audit report with an embedded Mermaid diagram
provsnap inspect affinity-analysis.lock \
  --diagram mermaid \
  --report-md affinity-audit.md

# Render an offline interactive HTML exploration page with inline SVG diagram and live search
provsnap inspect affinity-analysis.lock \
  --all \
  --raw-preview \
  --report-html affinity-explorer.html

# Machine-readable JSON output for automated QC pipelines
provsnap inspect admet-analysis.lock --cid 2244 --json
```

Use `--diagram ascii` (default), `--diagram mermaid`, or `--diagram none` to control data-flow visualization, and `--sample N` or `--all` to control how many matching rows are traced.
Pass `--report-md PATH` to save a shareable Markdown report, or `--report-html PATH` to generate a self-contained offline HTML5 explorer page with an inline SVG diagram, tabbed audits, and live search alongside your exported Parquet tables.

To try the entire `sync`, `verify`, `derive`, `inspect --report-html`, and `export` pipeline immediately with real public-domain PubChem compounds, annotations, and NIH/NCATS BioAssays and zero network access, run from `examples/` (where `examples/.gitignore` keeps generated outputs untracked):

```bash
cd examples
provsnap sync offline-pubchem/raw.lock \
  --from offline-pubchem/raw.bundle.zip
provsnap derive offline-pubchem/raw.lock \
  --transform pubchem_compound_annotations --output pubchem-annotations.lock
provsnap inspect pubchem-annotations.lock \
  --all --report-html annotations-explorer.html
```
