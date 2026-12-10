# RCSB PDB Structures for SBDD, Protein ML, and Cross-Source CADD

This guide explains how to curate hash-pinned experimental PDB structures, Computed Structure Models (CSMs), validation metrics, binding affinities, and multi-kind structure files using the `rcsb` v2 adapter ([ADR 0106](../adr/0106-rcsb-search-queries-csm-and-record-sets.md), [ADR 0107](../adr/0107-modular-rcsb-v2-schemas-search-and-files.md), [ADR 0108](../adr/0108-rcsb-analysis-parquet-derivations-and-guide.md)).

## Post-Legacy wwPDB Readiness

Provsnap strictly enforces modern wwPDB identifiers and file formats so recipes remain valid after legacy 4-character PDB codes and `.pdb` files are retired:

- **Extended PDB IDs only in recipes:** Recipes must write canonical 12-character extended IDs such as `pdb_00004hhb` or `pdb_0001abcd`, or CSM IDs (`AF_*`, `MA_*`).
  Legacy 4-character codes such as `4HHB` are rejected with `recipe.invalid_id`.
- **No legacy `.pdb` files:** Coordinate downloads use mmCIF (`mmcif`, `assembly_mmcif`) or BinaryCIF (`bcif`) exclusively.
- **Canonical `label_asym_id` keys:** Instance tables (`rcsb.polymer_instances` and `rcsb.nonpolymer_instances`) key records on mmCIF `asym_id` (`label_asym_id`) while retaining `auth_asym_id` for display.
- **Extended CCD ligand codes:** `comp_id` supports 5-character and longer Chemical Component Dictionary identifiers.

## Record Sets and File Kinds

The `rcsb` adapter exposes nine raw record sets:

| Record Set | Default | Purpose |
| --- | --- | --- |
| `entries` | Yes | Entry title, provenance, methods, resolution, R-work/R-free, space group, refinement software, entity counts, MW, keywords, `global_plddt`, and revision numbers |
| `polymer_entities` | Yes | Canonical and raw sequences, SHA-256 digests, taxonomy, organisms, expression hosts, UniProt IDs, gene names, EC numbers, `asym_ids`, mutations, and homology clusters (`cluster_id_30`..`cluster_id_100`) |
| `ligands` | Yes | Non-polymer CCD ligands with formula, MW, `is_ligand_of_interest`, SMILES, InChI, InChIKey, DrugBank, ChEMBL, and PubChem CIDs |
| `files` | When `files` stated | Cryptographic digests of downloaded structure and validation files (`file_kind`, `file_qualifier`, `content_sha256`, `raw_sha256`) |
| `assemblies` | Opt-in | Biological assembly oligomeric count, details, symmetry symbol/type, stoichiometry, and polymer composition |
| `binding_affinities` | Opt-in | Curated `Kd`, `Ki`, `IC50`, `EC50` values with unit, symbol, provenance code, and sequence identity |
| `nonpolymer_instances` | Opt-in | Per-instance ligand validation (`rscc`, `rsr`, `lldf`, `occupancy`, `average_b_factor`, Mogul RMSZ, `is_covalent`) |
| `polymer_instances` | Opt-in | Per-chain validation (`clashscore`, Ramachandran/rotamer/RSRZ outliers, modeled/unmodeled residue counts) |
| `citations` | Opt-in | Primary and secondary publication titles, journals, years, PMIDs, and DOIs |

Seven file kinds are supported under `[source.select].files`: `mmcif`, `bcif`, `assembly_mmcif`, `sf_cif` (automatically skipped for non-diffraction entries), `validation_cif`, `validation_xml`, and `ccd_cif` (deduplicated once per unique `comp_id` across selected entries).

## Search API v2 Queries and Multi-Granularity Scoping

You can discover entries via `[source.select.search]` using structured `filters`, `similarity` (`sequence`, `structure`, or `chemical`), or a raw Search API v2 JSON `query` / `query_file`.
Provsnap automatically wraps every search query in an outer `AND` group enforcing `initial_release_date <= cutoff` and any `[source.select.public]` date window.

Setting `return_type` to `"polymer_entity"`, `"assembly"`, or `"non_polymer_entity"` scopes the emitted polymer, assembly, or ligand rows (and `assembly_mmcif` downloads) strictly to the sub-entities matched by the Search API.

## Computed Structure Models (CSMs) and Provenance Licensing

Experimental structures are selected by default (`results_content_type = ["experimental"]`).
To include Computed Structure Models such as AlphaFold DB (`AF_*`) or ModelArchive (`MA_*`), opt in explicitly with `results_content_type = ["experimental", "computational"]` (or `["computational"]`).

Every `rcsb.*` record carries a non-null `provenance_source` column keyed in `src/provsnap/licenses/registry.toml`:

- `PDB` records receive `CC0-1.0`.
- `AlphaFoldDB` records receive `CC-BY-4.0`.
- Other CSM repositories (such as `ModelArchive`) remain conservatively tagged as `LicenseRef-provsnap-unverified` unless excluded via `[source.select.sources]`.

## Analysis-Ready Parquet Derivations

Run `provsnap derive` followed by `provsnap export --format parquet` to produce flat, Croissant-documented Parquet tables:

```bash
# 1. SBDD protein-ligand complexes with p_affinity and crystallization-artifact flags
provsnap lock examples/rcsb-sbdd-complexes.toml --output sbdd.lock
provsnap derive sbdd.lock --transform rcsb_complex_table --output sbdd-complexes.lock
provsnap export sbdd-complexes.lock ./sbdd-export --format parquet --include-files

# 2. Protein ML dataset with homology cluster IDs and aggregated validation metrics
provsnap lock examples/rcsb-protein-ml.toml --output protein-ml.lock
provsnap derive protein-ml.lock --transform rcsb_protein_ml_table --output protein-ml-table.lock
provsnap export protein-ml-table.lock ./protein-ml-export --format parquet

# 3. Cross-source join between rcsb.ligands and pubchem.compounds
provsnap derive multi-source.lock --transform rcsb_pubchem_join --output joined.lock
provsnap export joined.lock ./joined-export --format parquet
```

Every derived table records full `derived_from` Merkle provenance back to its parent record sets and enforces conservative row-level license governance on export.
