# RCSB PDB Structures for SBDD, Protein ML, and Cross-Source CADD

This guide explains how to curate hash-pinned experimental PDB structures, Computed Structure Models (CSMs), validation metrics, binding affinities, and multi-kind structure files.
All workflows use the `rcsb` v2 adapter ([ADR 0106](../adr/0106-rcsb-search-queries-csm-and-record-sets.md), [ADR 0107](../adr/0107-modular-rcsb-v2-schemas-search-and-files.md), [ADR 0108](../adr/0108-rcsb-analysis-parquet-derivations-and-guide.md)).

## Post-Legacy wwPDB Readiness

Legacy 4-character PDB codes and `.pdb` coordinate files are nearing retirement across the Worldwide Protein Data Bank (wwPDB).
Rather than letting existing recipes break mid-project, provsnap enforces modern wwPDB conventions up front.

- **Extended PDB IDs only in recipes:** Recipes must write canonical 12-character extended IDs such as `pdb_00004hhb` or `pdb_0001abcd`, or Computed Structure Model IDs (`AF_*` for AlphaFold DB, `MA_*` for ModelArchive).
  Legacy 4-character codes such as `4HHB` are rejected immediately with `recipe.invalid_id`.
  Note that upstream RCSB API responses that still emit 4-character `rcsb_id` values during the wwPDB transition are normalized to `pdb_0000xxxx` at the adapter boundary; `legacy_pdb_id` no longer appears in `rcsb.entries`.
- **No legacy `.pdb` files:** Coordinate downloads use mmCIF (`mmcif`, `assembly_mmcif`) or BinaryCIF (`bcif`) exclusively.
  Large macromolecular assemblies with more than 99,999 atoms or multi-character chain IDs never silently truncate.
- **Canonical `label_asym_id` keys:** Instance tables (`rcsb.polymer_instances` and `rcsb.nonpolymer_instances`) key records on mmCIF `asym_id` (`label_asym_id`) while retaining `auth_asym_id` for display in molecular viewers.
- **Extended CCD ligand codes:** Chemical Component Dictionary (`comp_id`) columns support 5-character and longer identifiers without truncation.

## Record Sets and Enriched v2 Schemas

The `rcsb` v2 adapter (`normalize_version = 2`) exposes nine normalized record sets.
Three core record sets (`entries`, `ligands`, and `polymer_entities`) are selected by default, `files` joins automatically whenever `[source.select].files` is declared, and five specialized record sets are strictly opt-in.
Provsnap tailors each RCSB Data GraphQL batch request to the record sets you select; lightweight entry-only runs do not pull megabytes of unused instance validation JSON.

| Record Set | Default | Primary Key (`_id`) | Key Column Groups |
| --- | --- | --- | --- |
| `entries` | Yes | `pdb:<pdb_id>` | `pdb_id`, `provenance_source`, `title`, `keywords`, `experimental_methods`, `resolution_angstrom`, `r_work`, `r_free`, `space_group`, `refinement_software`, `polymer_entity_count`, `nonpolymer_entity_count`, `water_count`, `assembly_count`, `molecular_weight_kda`, `global_plddt`, `deposit_date`, `initial_release_date`, `revision_date`, `major_revision`, `minor_revision`, `status_code` |
| `polymer_entities` | Yes | `pdb.polymer:<pdb_id>_<entity_id>` | `pdb_id`, `entity_id`, `provenance_source`, `sequence` (canonical), `sequence_raw`, `sequence_sha256`, `length`, `molecule_type`, `taxon_ids`, `organism_names`, `expression_hosts`, `uniprot_accessions`, `gene_names`, `ec_numbers`, `asym_ids`, `auth_asym_ids`, `mutation_count`, `formula_weight_kda`, and homology clusters `cluster_id_30`, `cluster_id_50`, `cluster_id_70`, `cluster_id_90`, `cluster_id_95`, `cluster_id_100` |
| `ligands` | Yes | `pdb.ligand:<pdb_id>_<entity_id>` | `pdb_id`, `entity_id`, `comp_id`, `provenance_source`, `name`, `formula`, `formula_weight`, `comp_type`, `is_ligand_of_interest`, `smiles`, `smiles_stereo`, `inchi`, `inchikey`, `drugbank_id`, `chembl_id`, `pubchem_cid` |
| `files` | When `files` stated | `pdb.file:<pdb_id>:<file_kind>` (plus `:<qualifier>` when qualified) | `pdb_id`, `file_kind`, `file_qualifier`, `provenance_source`, `content_sha256`, `raw_sha256`, `byte_length`, `media_type`, `url` |
| `assemblies` | Opt-in | `pdb.assembly:<pdb_id>_<assembly_id>` | `pdb_id`, `assembly_id`, `provenance_source`, `oligomeric_count`, `oligomeric_details`, `polymer_entity_instance_count`, `nonpolymer_entity_instance_count`, `polymer_composition`, `symmetry_symbol`, `symmetry_type`, `oligomeric_state`, `stoichiometry` |
| `binding_affinities` | Opt-in | `pdb.affinity:<pdb_id>_<index>` | `pdb_id`, `comp_id`, `provenance_source`, `affinity_type` (`Kd`, `Ki`, `IC50`, `EC50`), `value`, `unit`, `symbol`, `provenance_code`, `link`, `reference_sequence_identity` |
| `nonpolymer_instances` | Opt-in | `pdb.nonpolymer_instance:<pdb_id>_<asym_id>` | `pdb_id`, `entity_id`, `asym_id`, `auth_asym_id`, `auth_seq_id`, `comp_id`, `provenance_source`, `rscc`, `rsr`, `lldf`, `occupancy`, `average_b_factor`, `mogul_bonds_rmsz`, `mogul_angles_rmsz`, `is_covalent` |
| `polymer_instances` | Opt-in | `pdb.polymer_instance:<pdb_id>_<asym_id>` | `pdb_id`, `entity_id`, `asym_id`, `auth_asym_id`, `provenance_source`, `clashscore`, `ramachandran_outliers_percent`, `rotamer_outliers_percent`, `rsrz_outliers_percent`, `modeled_residue_count`, `unmodeled_residue_count` |
| `citations` | Opt-in | `pdb.citation:<pdb_id>_<citation_id>` | `pdb_id`, `citation_id`, `provenance_source`, `is_primary`, `title`, `journal_abbrev`, `year`, `pubmed_id`, `doi` |

Every record set also carries `_public_on` (populated from `initial_release_date` at day precision), `_public_precision`, `_license`, `_license_rule`, and `_record_sha256`.
That date column lets you build non-overlapping temporal train/test splits locally with `provsnap derive --transform date_window`.

## Multi-Kind Structure and Validation Files

Seven file kinds are supported under `[source.select].files`.
Provsnap routes each kind to its canonical host, verifies every downloaded blob against SHA-256 digests, skips inapplicable conditional files cleanly, and materializes verified files under `<export_dir>/files/` when you pass `--include-files` to `provsnap export`.

| File Kind | Upstream Host | Conditional Behavior | Exported Filename Pattern |
| --- | --- | --- | --- |
| `mmcif` | `files-versioned.wwpdb.org` (experimental PDB) or `models.rcsb.org` (CSMs) | Default when `files` is selected; version-pinned for experimental PDB entries. | `<pdb_id>.cif.gz` |
| `bcif` | `models.rcsb.org` | Compact BinaryCIF coordinates for both experimental structures and CSMs. | `<pdb_id>.bcif.gz` |
| `assembly_mmcif` | `files.rcsb.org` | Biological assembly coordinates (`file_qualifier = assembly_id`); skipped for CSMs and scoped to matched assemblies when `return_type = "assembly"`. | `<pdb_id>_<assembly_id>.cif.gz` |
| `sf_cif` | `files.rcsb.org` | Structure factors; planned only for experimental entries whose `experimental_methods` include X-ray or neutron diffraction. | `<pdb_id>.sf.cif.gz` |
| `validation_cif` | `files.rcsb.org` | wwPDB validation report in mmCIF format; skipped for CSMs. | `<pdb_id>.validation.cif.gz` |
| `validation_xml` | `files.rcsb.org` | wwPDB validation report in XML format; skipped for CSMs. | `<pdb_id>.validation.xml.gz` |
| `ccd_cif` | `files.rcsb.org` | Chemical Component Dictionary ligand definition (`file_qualifier = comp_id`); deduplicated once per unique `comp_id` across all selected entries. | `<comp_id>.ccd.cif` |

In other words, you can request `files = ["mmcif", "sf_cif", "validation_cif", "ccd_cif"]` on a mixed cryo-EM and X-ray dataset without manual branching.
Diffraction entries receive structure factors, cryo-EM entries skip `sf_cif` cleanly, and shared ligands such as `ATP` or `HEM` are downloaded and hashed only once.

## RCSB Search API v2 Queries and Multi-Granularity Scoping

Instead of hardcoding PDB ID lists by hand, you can discover structures directly inside `[source.select.search]`.
Three query styles are supported: structured attribute `filters`, `similarity` searches (`sequence`, `structure`, or `chemical`), and raw Search API v2 JSON (`query` or `query_file`).
Note that `query` / `query_file` is mutually exclusive with `filters` and `similarity`; however, `[source.select.search]` composes cleanly with `ids` / `ids_file` (intersection) and `[source.select.public]` half-open date windows.

### Pin Cutoff Wrapping and Tier Semantics

Provsnap automatically wraps every Search API v2 query in an outer `AND` group enforcing `rcsb_accession_info.initial_release_date <= cutoff` (plus any `[source.select.public]` bounds).
Structures released after your `as_of` pin never leak into the snapshot.
Because upstream Search API indexes and annotations can still change over time, locks built from `[source.select.search]` carry `tier = "forward"` rather than overclaiming `membership` guarantees ([ADR 0026](../adr/0026-as-of-tiers.md), [ADR 0106](../adr/0106-rcsb-search-queries-csm-and-record-sets.md)).
Pure `ids` and `public` window selections keep `tier = "membership"`.

### Structured Attribute Filters (`[source.select.search.filters]`)

| Filter Key | Type | Upstream RCSB Attribute / Operator |
| --- | --- | --- |
| `experimental_methods` | `list[str]` | `exptl.method` (`in`, e.g., `["X-RAY DIFFRACTION", "ELECTRON MICROSCOPY"]`) |
| `resolution_max` / `resolution_min` | `float` | `rcsb_entry_info.resolution_combined` (`less_or_equal` / `greater_or_equal`, in angstroms) |
| `r_free_max` | `float` | `refine.ls_R_factor_R_free` (`less_or_equal`) |
| `polymer_types` | `list[str]` | `entity_poly.rcsb_entity_polymer_type` (`in`, e.g., `["Protein", "DNA", "RNA"]`) |
| `taxon_ids` | `list[int]` | `rcsb_entity_source_organism.ncbi_taxonomy_id` (`in`, e.g., `[9606]` for human) |
| `uniprot_ids` | `list[str]` | `rcsb_polymer_entity_container_identifiers.uniprot_ids` (`in`, e.g., `["P00533"]`) |
| `comp_ids` | `list[str]` | `rcsb_nonpolymer_entity_container_identifiers.nonpolymer_comp_id` (`in`, e.g., `["ATP", "STI"]`) |
| `oligomeric_state` | `list[str]` | `rcsb_struct_symmetry.oligomeric_state` (`in`, e.g., `["Monomer", "Homo 2-mer"]`) |
| `sequence_length_min` / `sequence_length_max` | `int` | `entity_poly.rcsb_sample_sequence_length` (`greater_or_equal` / `less_or_equal`) |
| `plddt_min` | `float` | `rcsb_ma_qa_metric_global.ma_qa_metric_global.value` (`greater_or_equal`, for CSMs) |
| `has_binding_affinity` | `bool` | `rcsb_binding_affinity.value` (`exists` when `true`) |
| `has_ligand` | `bool` | `rcsb_entry_info.nonpolymer_entity_count` (`greater` than `0` when `true`) |

### Similarity Clauses (`[[source.select.search.similarity]]`)

Multiple similarity clauses combine under the outer `AND` group alongside any structured `filters`:

- **Sequence (`kind = "sequence"`):** Takes `value` (amino-acid or nucleotide sequence) plus optional `sequence_type` (`"protein"`, `"dna"`, or `"rna"`, default `"protein"`), `evalue_cutoff`, and `identity_cutoff` (between `0` and `1`).
- **Structure (`kind = "structure"`):** Takes `value` (a canonical extended PDB or CSM ID) plus optional `assembly_id`, `chain_id` (`asym_id`), and `operator` (default `"strict_shape_match"`).
- **Chemical (`kind = "chemical"`):** Takes `value` (SMILES or InChI string) plus optional `descriptor_type` (`"SMILES"` or `"InChI"`, default `"SMILES"`) and `match_type` (default `"graph-relaxed"`).

### Multi-Granularity `return_type` Scoping

By default, `return_type = "entry"` emits all child entities for every matched PDB entry.
Setting `return_type` to `"polymer_entity"`, `"assembly"`, or `"non_polymer_entity"` restricts the corresponding child record sets strictly to the upstream identifiers matched by the Search API:

- `return_type = "polymer_entity"` scopes `rcsb.polymer_entities` and `rcsb.polymer_instances`.
- `return_type = "assembly"` scopes `rcsb.assemblies` and `assembly_mmcif` downloads.
- `return_type = "non_polymer_entity"` scopes `rcsb.ligands` and `rcsb.nonpolymer_instances`.

Parent `rcsb.entries` rows are always retained for every matched entry so `pdb_id` foreign-key joins remain intact.

## Computed Structure Models (CSMs) and Provenance Licensing

Experimental structures are selected by default (`results_content_type = ["experimental"]`).
To include Computed Structure Models such as AlphaFold DB (`AF_*`) or ModelArchive (`MA_*`), opt in explicitly with `results_content_type = ["experimental", "computational"]` (or `["computational"]`).
Recipes that list `AF_*` or `MA_*` identifiers in `select.ids` without `"computational"` in `results_content_type` are rejected so non-`CC0-1.0` models never enter an experimental-only dataset by accident.

Every row in all nine `rcsb.*` record sets carries a non-null `provenance_source` column keyed in `src/provsnap/licenses/registry.toml`:

- `PDB` records receive `CC0-1.0`.
- `AlphaFoldDB` records receive `CC-BY-4.0`.
- Other CSM repositories (such as `ModelArchive`, whose deposits carry heterogeneous per-model terms) remain conservatively tagged as `LicenseRef-provsnap-unverified`.

You can exclude unverified CSM providers up front with `[source.select.sources]` (`exclude = ["ModelArchive"]` or `include = ["PDB", "AlphaFoldDB"]`), or lock everything and split subsets later with `provsnap derive --transform license_filter`.

## Worked Recipes and Workflows

Every TOML recipe below is validated automatically in `tests/unit/test_docs_site.py`.
Set `PROVSNAP_CONTACT` once per shell session before running any online `provsnap lock` command:

```bash
export PROVSNAP_CONTACT="you@institution.edu"
```

### 1. Experimental Coordinates for PyMOL or ChimeraX

This minimal recipe (`examples/pdb-kinase.toml`) pins two canonical extended PDB IDs as of a fixed date and fetches their versioned `mmcif` coordinate files:

```toml
name = "pdb-kinase-starter"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-01-15

[source.select]
ids = ["pdb_00001tup", "pdb_00004hhb"]
record_sets = ["entries", "polymer_entities", "files"]
files = ["mmcif"]
```

Lock the recipe and materialize verified `.cif.gz` files for `PyMOL` or `ChimeraX`:

```bash
provsnap lock examples/pdb-kinase.toml --output pdb-kinase.lock
provsnap verify pdb-kinase.lock
provsnap export pdb-kinase.lock ./pdb-export --paper-kit --include-files
```

### 2. SBDD Protein-Ligand Complexes (`rcsb-sbdd-complexes.toml`)

This recipe (`examples/rcsb-sbdd-complexes.toml`) discovers high-resolution X-ray structures (resolution <= 2.0 angstroms, R-free <= 0.25) with bound ligands and curated binding affinities.
It locks per-instance ligand validation (`nonpolymer_instances`) alongside `mmcif`, `assembly_mmcif`, and deduplicated `ccd_cif` files:

```toml
name = "rcsb-sbdd-complexes"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = [
    "entries",
    "polymer_entities",
    "ligands",
    "binding_affinities",
    "nonpolymer_instances",
    "files",
]
files = ["mmcif", "assembly_mmcif", "ccd_cif"]

[source.select.search]
return_type = "entry"

[source.select.search.filters]
experimental_methods = ["X-RAY DIFFRACTION"]
resolution_max = 2.0
r_free_max = 0.25
has_binding_affinity = true
has_ligand = true
```

Lock the raw record sets, derive the flat SBDD complex table (`derived.rcsb_complexes`), and export Parquet plus Croissant 1.1 metadata and coordinate files:

```bash
provsnap lock examples/rcsb-sbdd-complexes.toml --output sbdd.lock
provsnap derive sbdd.lock --transform rcsb_complex_table --output sbdd-complexes.lock
provsnap export sbdd-complexes.lock ./sbdd-export --format parquet --croissant --paper-kit --include-files
```

### 3. Protein ML Dataset with Experimental Structures and AlphaFold DB CSMs (`rcsb-protein-ml.toml`)

This recipe (`examples/rcsb-protein-ml.toml`) scopes Search API results to protein chains (`return_type = "polymer_entity"`, length 50 to 1024 residues) and downloads compact BinaryCIF (`bcif`) coordinates.
It opts into both experimental structures (`CC0-1.0`) and AlphaFold DB CSMs (`CC-BY-4.0`) while excluding `ModelArchive`:

```toml
name = "rcsb-protein-ml"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = [
    "entries",
    "polymer_entities",
    "polymer_instances",
    "assemblies",
    "files",
]
files = ["bcif"]
results_content_type = ["experimental", "computational"]

[source.select.sources]
exclude = ["ModelArchive"]

[source.select.search]
return_type = "polymer_entity"

[source.select.search.filters]
polymer_types = ["Protein"]
resolution_max = 2.5
sequence_length_min = 50
sequence_length_max = 1024
```

Lock, audit the mixed `CC0-1.0` / `CC-BY-4.0` license verdict, derive one row per `(pdb_id, entity_id)`, and export Parquet:

```bash
provsnap lock examples/rcsb-protein-ml.toml --output protein-ml.lock
provsnap licenses protein-ml.lock
provsnap derive protein-ml.lock --transform rcsb_protein_ml_table --output protein-ml-table.lock
provsnap export protein-ml-table.lock ./protein-ml-export --format parquet --croissant
```

### 4. Similarity Search and Raw Search API v2 JSON Queries

When attribute filters alone are too coarse, combine `filters` with `[[source.select.search.similarity]]` for sequence, structure, or chemical similarity discovery.
This recipe searches for human high-resolution structures containing a ligand chemically similar to imatinib (`graph-relaxed` SMILES match):

```toml
name = "rcsb-chemical-similarity"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries", "ligands", "binding_affinities"]

[source.select.search]
return_type = "entry"

[source.select.search.filters]
taxon_ids = [9606]
resolution_max = 2.5

[[source.select.search.similarity]]
kind = "chemical"
descriptor_type = "SMILES"
match_type = "graph-relaxed"
value = "Cc1ccc(NC(=O)c2ccc(CN3CCN(C)CC3)cc2)cc1Nc1nccc(-c2cccnc2)n1"
```

For advanced boolean trees (such as nested `OR` groups across arbitrary RCSB attributes), supply a raw Search API v2 JSON node inline via `query` (or point to a checked-in file with `query_file`):

```toml
name = "rcsb-raw-query"
version = "1"

[[source]]
id = "rcsb"
as_of = 2026-12-02

[source.select]
record_sets = ["entries", "citations"]

[source.select.search]
return_type = "entry"
query = '{"type":"terminal","service":"text","parameters":{"attribute":"rcsb_entry_info.resolution_combined","operator":"less_or_equal","value":1.5}}'
```

Provsnap canonicalizes the JSON payload via RFC 8785 before hashing `snapshot_id` and still wraps your raw node inside the outer `AND` group enforcing `initial_release_date <= cutoff`.

### 5. Cross-Source RCSB and PubChem Join (`multi-source-cadd.toml`)

Combine `rcsb` ligands and `pubchem` compounds inside one multi-source lockfile (`examples/multi-source-cadd.toml`), then join them deterministically on exact `inchikey` (with `pubchem_cid` fallback):

```bash
provsnap lock examples/multi-source-cadd.toml --output cadd.lock
provsnap derive cadd.lock --transform rcsb_pubchem_join --output cadd-joined.lock
provsnap export cadd-joined.lock ./cadd-export --format parquet --croissant --paper-kit
```

## Analysis-Ready Parquet Derivations

Raw `rcsb.*` record sets stay normalized and immutable in the parent lockfile.
To obtain flat, Croissant-documented Parquet tables without writing ad hoc join scripts, run `provsnap derive` with one of the three built-in RCSB transforms ([ADR 0108](../adr/0108-rcsb-analysis-parquet-derivations-and-guide.md)).

| Exported Parquet Table | Transform Name | Parent Record Sets (Required / Optional) | Key Column Groups |
| --- | --- | --- | --- |
| `derived.rcsb_complexes.parquet` | `rcsb_complex_table` | Required: `rcsb.entries`, `rcsb.ligands`. Optional: `rcsb.nonpolymer_instances`, `rcsb.binding_affinities`, `rcsb.polymer_entities`. | **Entry & target context:** `pdb_id`, `provenance_source`, `experimental_methods_json`, `resolution_angstrom`, `r_free`, `uniprot_accessions_json`, `taxon_ids_json`. **Ligand & artifact flags:** `entity_id`, `comp_id`, `ligand_name`, `formula`, `formula_weight`, `is_ligand_of_interest`, `is_crystallization_artifact`, `artifact_category`, `smiles`, `inchikey`, `drugbank_id`, `chembl_id`, `pubchem_cid`. **Instance validation:** `asym_id`, `auth_asym_id`, `rscc`, `rsr`, `lldf`, `occupancy`, `average_b_factor`, `mogul_bonds_rmsz`, `mogul_angles_rmsz`, `is_covalent`. **Binding affinity:** `affinity_type`, `affinity_value`, `affinity_unit`, `affinity_symbol`, `affinity_value_um`, `p_affinity` (`6 - log10(affinity_value_um)`), `affinity_provenance`. |
| `derived.rcsb_protein_ml.parquet` | `rcsb_protein_ml_table` | Required: `rcsb.entries`, `rcsb.polymer_entities`. Optional: `rcsb.polymer_instances`, `rcsb.assemblies`. | **Structure & quality:** `pdb_id`, `entity_id`, `provenance_source`, `experimental_methods_json`, `resolution_angstrom`, `r_work`, `r_free`, `global_plddt`. **Sequence & clusters:** `sequence`, `sequence_raw`, `sequence_sha256`, `length`, `molecule_type`, `taxon_ids`, `organism_names_json`, `uniprot_accessions_json`, `ec_numbers_json`, `asym_ids_json`, `mutation_count`, `formula_weight_kda`, `cluster_id_30` through `cluster_id_100`. **Aggregated chain validation:** `chain_instance_count`, `mean_clashscore`, `max_ramachandran_outliers_percent`, `max_rotamer_outliers_percent`, `max_rsrz_outliers_percent`, `total_modeled_residues`, `total_unmodeled_residues`. **Primary biological assembly:** `primary_oligomeric_count`, `primary_oligomeric_details`, `primary_symmetry_symbol`, `primary_stoichiometry_json`. |
| `derived.rcsb_pubchem_join.parquet` | `rcsb_pubchem_join` | Required: `rcsb.ligands`, `pubchem.compounds`. Optional: `rcsb.entries`. | **Join provenance:** `pdb_id`, `provenance_source`, `resolution_angstrom`, `entity_id`, `comp_id`, `join_key` (`inchikey` or `pubchem_cid`), `cid`, `inchikey`. **Cross-source descriptors:** `rcsb_smiles`, `pubchem_smiles`, `molecular_formula`, `molecular_weight`, `xlogp`, `tpsa`, `h_bond_donor_count`, `h_bond_acceptor_count`, `rotatable_bond_count`. |

### Crystallization Artifacts, Molar Affinities, and Cross-Source Licensing

Three design choices keep these derived tables transparent and safe for downstream modeling:

1. **Non-destructive artifact flagging:** `rcsb_complex_table` classifies common crystallization agents into seven categories (`solvent`, `cryoprotectant`, `buffer`, `precipitant`, `detergent`, `ion`, and `unknown`, such as `HOH`, `GOL`, `SO4`, `DMS`, `MG`, and `ZN`).
   Each row records `is_crystallization_artifact` and `artifact_category` without dropping anything silently.
   If your study keeps catalytic `ZN` or `MG` ions while dropping solvents and cryoprotectants, filter on `artifact_category` directly.
2. **Standardized molar affinity:** When `rcsb.binding_affinities` is present, molar units (`M`, `mM`, `uM`, `nM`, `pM`, `fM`) are converted into `affinity_value_um` and `p_affinity` (`6 - log10(affinity_value_um)`, rounded to 6 decimal places).
   Non-molar or missing units leave `affinity_value_um` and `p_affinity` null while preserving verbatim `affinity_value` and `affinity_unit`.
3. **Conservative license propagation:** In `rcsb_pubchem_join`, row-level `_license` never weakens obligations (`CC0-1.0` joined with `CC-BY-4.0` yields `CC-BY-4.0`; any unverified or incompatible pair yields `LicenseRef-provsnap-unverified`).

### Querying Exported Parquet Tables in Python

Every exported Parquet table keeps `_license`, `_license_rule`, and `_record_sha256` alongside `croissant.json`, `ATTRIBUTION.md`, and `snapshot.lock`.
Load and filter them directly with PyArrow or Polars:

```python
import pyarrow.compute as pc
import pyarrow.parquet as pq

# Filter SBDD complexes to non-artifact ligands with strong density fit (RSCC >= 0.9) and p_affinity >= 6
complexes = pq.read_table("sbdd-export/derived.rcsb_complexes.parquet")
clean_binders = complexes.filter(
    pc.and_(
        pc.and_(
            pc.invert(complexes["is_crystallization_artifact"]),
            pc.greater_equal(complexes["rscc"], 0.9),
        ),
        pc.greater_equal(complexes["p_affinity"], 6.0),
    )
)

# Deduplicate protein ML chains to one representative per 30% sequence-identity cluster
ml = pq.read_table("protein-ml-export/derived.rcsb_protein_ml.parquet")
low_clash = ml.filter(
    pc.or_(
        pc.is_null(ml["mean_clashscore"]),
        pc.less_equal(ml["mean_clashscore"], 10.0),
    )
)
```

## Request Ceilings, Rate Limits, and Current Scope Boundaries

Provsnap enforces conservative host-level politeness and per-run ceilings ([ADR 0033](../adr/0033-network-politeness.md), [ADR 0107](../adr/0107-modular-rcsb-v2-schemas-search-and-files.md)):

- **API and ModelServer host group (`rcsb-api`):** `search.rcsb.org`, `data.rcsb.org`, and `models.rcsb.org` share a default rate of 10 requests per second (user-configurable up to RCSB's published 50 requests per second ceiling) and 4 concurrent connections.
  GraphQL metadata calls batch up to 300 entries per request (`BATCH_SIZE = 300`), and Search API v2 pages fetch up to 1,000 identifiers per request (`SEARCH_PAGE_SIZE = 1000`).
- **File download hosts (`rcsb-files` and `wwpdb-versioned`):** `files.rcsb.org` and `files-versioned.wwpdb.org` default to 5 requests per second, 4 concurrent connections, and strong-ETag download resumption.
- **Per-run ceilings:** `RcsbAdapter` defaults to `500` requests per host and `4 GiB` of downloaded bytes.
  For large corpus harvests or multi-kind file downloads, raise ceilings explicitly on the CLI:

```bash
provsnap lock examples/rcsb-protein-ml.toml \
  --max-requests https://models.rcsb.org=5000 \
  --max-bytes 20GiB \
  --output protein-ml.lock
```

Keep four current scope boundaries in mind when planning a study:

- **Search API queries yield `forward` tier locks:** Because upstream RCSB Search indexes can change after a cutoff date, reproducibility of query membership is weaker than explicit `ids` (`membership` tier).
  If you need a frozen identifier list for a benchmark release, lock your Search API recipe once and check the generated `snapshot.lock` into Git.
- **No binding-site coordinate parsing in `rcsb_complex_table`:** `derived.rcsb_complexes` joins GraphQL metadata, ligand chemistry, per-instance validation, and curated affinities; it does not parse 3D pocket residue contacts out of downloaded `mmcif` files.
- **Unverified CSM repositories are omitted on export:** By design, `provsnap export` omits `LicenseRef-provsnap-unverified` rows (such as `ModelArchive` deposits) and records every omission in `ATTRIBUTION.md`.
- **Single-source `rcsb_pubchem_join` scope:** `rcsb_pubchem_join` joins `rcsb.ligands` against `pubchem.compounds`; combining `derived.rcsb_complexes` with `derived.pubchem_bioaffinity` remains a downstream Polars or DuckDB join for now.

Once a snapshot is locked, every derivation (`rcsb_complex_table`, `rcsb_protein_ml_table`, `rcsb_pubchem_join`, `date_window`, `license_filter`), verification, bundle transfer, and Parquet export runs completely offline against your local store.
