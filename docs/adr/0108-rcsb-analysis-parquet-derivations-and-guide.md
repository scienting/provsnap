# ADR 0108: RCSB Analysis-Ready Parquet Derivations, Cross-Source PubChem Joins, and User Guide

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We add a pure core analysis module (`src/provsnap/_core/rcsb_analysis.py`) and an engine derivation module (`src/provsnap/_engine/rcsb_derivations.py`) implementing three deterministic analysis-ready Parquet derivations for `provsnap derive`: `rcsb_complex_table` (`derived.rcsb_complexes`), `rcsb_protein_ml_table` (`derived.rcsb_protein_ml`), and `rcsb_pubchem_join` (`derived.rcsb_pubchem_join`).
We wire all three transforms into `src/provsnap/_engine/deriving.py` and `src/provsnap/cli/commands.py`, add starter recipes for structure-based drug design and protein ML workflows, and ship a user guide in `docs/guides/rcsb-structures.md`.
This record completes Batch 3 of the RCSB expansion governed by [ADR 0106](0106-rcsb-search-queries-csm-and-record-sets.md) and [ADR 0107](0107-modular-rcsb-v2-schemas-search-and-files.md).

## Context and Problem Statement

[ADR 0107](0107-modular-rcsb-v2-schemas-search-and-files.md) delivered nine normalized `rcsb.*` raw record sets (`entries`, `polymer_entities`, `ligands`, `assemblies`, `binding_affinities`, `nonpolymer_instances`, `polymer_instances`, `citations`, `files`) and seven file kinds.
For day-to-day structure-based drug design (SBDD), protein machine learning, and multi-source CADD benchmarks, researchers still face three repetitive post-processing steps before training or analysis:

1. **SBDD protein-ligand complex assembly:** Combining entry resolution and R-free, ligand chemistry (`smiles`, `inchikey`, DrugBank/ChEMBL/PubChem IDs), per-instance density validation (`rscc`, `rsr`, `occupancy`, `is_covalent`), curated binding affinity (`Kd`, `Ki`, `IC50` converted to `affinity_value_um` and `p_affinity`), and flagging common crystallization artifacts, solvents, buffers, cryoprotectants, and simple ions (`SO4`, `GOL`, `EDO`, `PEG`, `DMS`, `MG`, `ZN`, `HOH`).
2. **Protein ML dataset preparation:** Joining entry experimental metadata and `global_plddt`, polymer sequences and homology cluster IDs (`cluster_id_30` through `cluster_id_100`), per-chain validation quality (`clashscore`, `ramachandran_outliers_percent`, `rotamer_outliers_percent`, `modeled_residue_count`), and primary biological assembly stoichiometry without Cartesian duplication across chains or assemblies.
3. **Cross-source RCSB and PubChem joining:** Linking `rcsb.ligands` to `pubchem.compounds` inside a multi-source snapshot by `inchikey` (with `pubchem_cid` fallback) while preserving conservative row-level license governance.

How do we deliver flat, deterministic, Croissant-ready Parquet tables for these three workflows through `provsnap derive` and `provsnap export` while obeying our pure-core and licensing invariants?

## Decision Drivers

- **Pure core determinism:** All unit conversion, `p_affinity` calculation, crystallization-artifact classification, aggregation, and row assembly must live in `src/provsnap/_core/rcsb_analysis.py` using only ASCII-deterministic rules ([ADR 0019](0019-unicode-without-normalization.md)) with at least 95% branch coverage ([ADR 0045](0045-test-guards.md)).
- **Zero Cartesian explosion:** `derived.rcsb_protein_ml` emits one row per `(pdb_id, entity_id)` by summarizing per-chain validation metrics and selecting the primary assembly; `derived.rcsb_complexes` summarizes entry-level UniProt and taxonomy annotations rather than crossing ligands against polymer chains.
- **Conservative row-level licensing:** Cross-source joins never weaken license obligations (`CC0-1.0` + `CC-BY-4.0` yields `CC-BY-4.0`; any unverified or incompatible pair yields `LicenseRef-provsnap-unverified`).
- **Consistency with PubChem derivations:** Mirror `src/provsnap/_core/pubchem_analysis.py` and `src/provsnap/_engine/pubchem_derivations.py` ([ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md)).

## Prior Art and Market

[PDBbind](http://www.pdbbind.org.cn/), [Binding MOAD](https://bindingmoad.org/), [BioLiP2](https://zhanggroup.org/BioLiP/), and [PLINDER](https://www.plinder.sh/) curate protein-ligand complex tables with resolution, density fit, artifact filtering, and binding affinities, while [ProteinNet](https://github.com/aqlaboratory/proteinnet) and [CATH](https://www.cathdb.info/) prepare clustered protein ML splits.
None of those distributions attach cryptographic `lock-v1` provenance, deterministic derivation manifests, and per-row license attribution to every exported Parquet row.

## Considered Options

1. Implement `src/provsnap/_core/rcsb_analysis.py` and `src/provsnap/_engine/rcsb_derivations.py` with three built-in `provsnap derive` transforms (`rcsb_complex_table`, `rcsb_protein_ml_table`, `rcsb_pubchem_join`), expose them in `provsnap derive`, and add starter recipes and `docs/guides/rcsb-structures.md` (chosen).
2. Leave multi-table assembly to user-written Polars or DuckDB scripts outside `provsnap derive`.
3. Materialize denormalized complex and ML tables directly inside `RcsbAdapter.normalize`.

## Decision Outcome

We adopt Option 1.
Keeping raw `rcsb.*` record sets normalized and providing deterministic `derived.rcsb_*` tables via `provsnap derive` separates immutable upstream facts from analytical views, preserves exact Merkle provenance back to every parent record set, and mirrors [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md).

### Rules

- **Pure analysis builders (`src/provsnap/_core/rcsb_analysis.py`):**
    - `classify_crystallization_artifact(comp_id)`: classifies common crystallization buffers, cryoprotectants, detergents, precipitants, solvents, and simple inorganic ions using a deterministic ASCII-uppercase lookup table, returning `(is_artifact, category)`.
    - `build_complex_rows(...)`: builds `derived.rcsb_complexes` rows (`provsnap.rcsb_complex_table`, version `1`) from `rcsb.entries`, `rcsb.ligands`, and optional `rcsb.nonpolymer_instances`, `rcsb.binding_affinities`, and `rcsb.polymer_entities`.
      Converts molar affinity units to `affinity_value_um` (`uM`) and computes `p_affinity` (`6 - log10(affinity_value_um)`, rounded to 6 decimals) using `normalize_molar_unit` and `compute_p_activity`.
    - `build_protein_ml_rows(...)`: builds `derived.rcsb_protein_ml` rows (`provsnap.rcsb_protein_ml_table`, version `1`) from `rcsb.entries`, `rcsb.polymer_entities`, and optional `rcsb.polymer_instances` and `rcsb.assemblies`, producing one row per `(pdb_id, entity_id)` with aggregated chain validation metrics (`mean_clashscore`, `max_ramachandran_outliers_percent`, `max_rotamer_outliers_percent`, `max_rsrz_outliers_percent`, `total_modeled_residues`, `total_unmodeled_residues`, `chain_instance_count`) and primary biological assembly metadata (`primary_oligomeric_count`, `primary_oligomeric_details`, `primary_symmetry_symbol`, `primary_stoichiometry`).
    - `build_rcsb_pubchem_join_rows(...)`: builds `derived.rcsb_pubchem_join` rows (`provsnap.rcsb_pubchem_join`, version `1`) joining `rcsb.ligands` (plus optional `rcsb.entries`) with `pubchem.compounds` on exact `inchikey` (with `pubchem_cid` fallback), resolving row-level `_license` conservatively across both sources.
- **Engine derivations and CLI (`src/provsnap/_engine/rcsb_derivations.py`, `src/provsnap/_engine/deriving.py`, `src/provsnap/cli/commands.py`):**
    - `RCSB_TRANSFORMS` registers `rcsb_complex_table`, `rcsb_protein_ml_table`, and `rcsb_pubchem_join`.
    - Each derived table declares semantic `ColumnRole` definitions (`molecule.smiles`, `molecule.inchikey`, `sequence.polymer`, `sequence.digest`, and `property` roles for `resolution_angstrom`, `affinity_value_um`, `p_affinity`, `xlogp`, and `tpsa`) for self-describing Parquet and Croissant 1.1 export.
    - `provsnap derive --transform` accepts all three new transforms and lists them in its help text.
- **Recipes and documentation:**
    - Add starter recipes in `examples/rcsb-sbdd-complexes.toml` and `examples/rcsb-protein-ml.toml`.
    - Add `docs/guides/rcsb-structures.md` covering post-legacy extended PDB IDs, Search API v2 queries, CSM provenance and licensing, multi-kind file downloads, and `lock -> derive -> export` workflows.

### Consequences

- Good: SBDD, protein ML, and cross-source CADD researchers get one-command `provsnap derive` -> `provsnap export --format parquet` tables with standardized `p_affinity`, crystallization-artifact flags, homology cluster IDs, validation metrics, and Croissant 1.1 metadata.
- Good: Cross-source joins enforce conservative license propagation rather than silently dropping attribution obligations.
- Neutral: `classify_crystallization_artifact` flags common crystallization agents as metadata columns (`is_crystallization_artifact`, `artifact_category`) without dropping rows, so users can filter or keep cofactors and ions according to their study design.

### Confirmation

- `tests/unit/core/test_rcsb_analysis.py` tests `classify_crystallization_artifact`, `build_complex_rows`, `build_protein_ml_rows`, and `build_rcsb_pubchem_join_rows` with at least 95% branch coverage on `src/provsnap/_core/rcsb_analysis.py`.
- `tests/unit/engine/test_rcsb_derivations.py` tests end-to-end `derive_run` and `export_run` for all three transforms.
- `pixi run ruff check`, `pixi run ty check`, `pixi run pytest`, and repository guards pass cleanly.

## Pros and Cons of the Options

### Dedicated Pure Core + Engine Derivations

We place pure row builders in `src/provsnap/_core/rcsb_analysis.py` and Parquet orchestration in `src/provsnap/_engine/rcsb_derivations.py`.

- Good, because pure core builders are fast to unit-test, deterministic across Python releases, and protected by coverage and purity guards.
- Good, because every derived Parquet table carries full `lock-v1` cryptographic provenance and Croissant 1.1 metadata.
- Bad, because it adds two modules and three transform names to maintain.

### External User Scripts Only

We would ask users to write custom Polars or DuckDB joins against the nine raw `rcsb.*` tables.

- Good, because zero derivation code is added to provsnap.
- Bad, because every researcher would reimplement molar unit conversion, crystallization-artifact flagging, chain-validation aggregation, and cross-source license resolution.

### Denormalized Tables Directly in `RcsbAdapter`

We would emit denormalized complex and ML tables directly from `RcsbAdapter.normalize`.

- Good, because no `provsnap derive` step is needed.
- Bad, because it violates `lock-v1`'s closed `rcsb.*` record-set list and cannot perform cross-source joins with `pubchem.compounds`.

## Open Questions and Further Research

- Whether `rcsb_complex_table` should later include binding-site pocket residue lists parsed from downloaded `mmcif` files (research priority: medium).
- Whether `rcsb_pubchem_join` should later incorporate `derived.pubchem_bioaffinity` rows alongside `pubchem.compounds` in one join pass (research priority: low).

## Related Decisions

- [ADR 0019](0019-unicode-without-normalization.md): pure core ASCII determinism.
- [ADR 0027](0027-derivations-and-derived-locks.md): deterministic derived snapshots.
- [ADR 0030](0030-license-engine.md): conservative license tagging and export gating.
- [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md): PubChem analysis-ready Parquet derivations.
- [ADR 0106](0106-rcsb-search-queries-csm-and-record-sets.md): `lock-v1` RCSB extensions.
- [ADR 0107](0107-modular-rcsb-v2-schemas-search-and-files.md): modular `rcsb` v2 adapter and nine raw record sets.

## References

1. [RCSB PDB Data API GraphQL Documentation](https://data.rcsb.org/index.html).
   RCSB PDB.
   Accessed `2026-12-09`.
2. [BioLiP2: An Updated Structure Database for Biologically Relevant Ligand-Protein Interactions](https://zhanggroup.org/BioLiP/).
   Zhang Lab.
   Accessed `2026-12-09`.
