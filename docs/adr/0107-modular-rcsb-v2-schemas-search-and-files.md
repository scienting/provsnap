# ADR 0107: Modular RCSB Adapter v2, Enriched Structural Schemas, Search API v2 Compilation, and Multi-Kind Files

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We modularize `src/provsnap/sources/rcsb/` into `schemas.py`, `queries.py`, `responses.py`, and `adapter.py`, bump `RcsbAdapter.normalize_version` to `2`, enrich the four existing record sets (removing `legacy_pdb_id` from `rcsb.entries`), implement the five opt-in record sets (`assemblies`, `binding_affinities`, `citations`, `nonpolymer_instances`, `polymer_instances`), and support all seven file kinds (`assembly_mmcif`, `bcif`, `ccd_cif`, `mmcif`, `sf_cif`, `validation_cif`, `validation_xml`).
We add a dedicated `RCSB_FILES` host policy for `files.rcsb.org` in `src/provsnap/_net/policy.py`, key all nine `rcsb.*` record sets on `provenance_source` in `src/provsnap/licenses/registry.toml` (`"PDB"` under `CC0-1.0`, `"AlphaFoldDB"` under `CC-BY-4.0`, and conservative `LicenseRef-provsnap-unverified` fallback for mixed CSM repositories), and expand `_RCSB_FILE_EXTENSIONS` in `src/provsnap/_engine/exporting.py`.
This record implements Batch 2 of the RCSB expansion governed by [ADR 0106](0106-rcsb-search-queries-csm-and-record-sets.md).

## Context and Problem Statement

[ADR 0106](0106-rcsb-search-queries-csm-and-record-sets.md) extended `docs/spec/lock-v1.md`, `src/provsnap/_core/`, the known-answer vectors, and the blind verifier with nine `rcsb` record sets, seven file kinds, RCSB Search API v2 query options, multi-granularity `return_type` scoping, strict 12-character extended PDB IDs in recipes, and opt-in Computed Structure Models (CSMs) with a unified `sources` filter.
The baseline `RcsbAdapter` in `src/provsnap/sources/rcsb/adapter.py` ([ADR 0093](0093-rcsb-adapter-and-read-only-post.md)) still implements `normalize_version = 1` with only four minimal record sets, two file kinds, date-window-only Search API queries, a `legacy_pdb_id` column, and no CSM or provenance license handling.

How do we structure `src/provsnap/sources/rcsb/`, define the nine enriched Arrow schemas and strict GraphQL/Search response parsers, compile structured/similarity/raw Search API v2 queries with cutoff auto-wrapping and matched-entity scoping, download all seven file kinds safely across experimental and CSM structures, and enforce per-record CSM licensing?

## Decision Drivers

- **Post-legacy wwPDB readiness:** Drop `legacy_pdb_id` from `rcsb.entries`, key instance tables on mmCIF `label_asym_id` (`asym_id`), accept extended 5-character+ CCD `comp_id` values, and avoid legacy 4-character assumptions in URL builders and file names.
- **Modular architecture:** Split schemas, query compilation, strict response parsing, and adapter orchestration into focused modules mirroring `src/provsnap/sources/pubchem/` ([ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md)).
- **Strict response validation:** Every RCSB Search API, GraphQL, and holdings JSON response must validate exact keys and types ([ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md)) so upstream schema drift fails loudly.
- **Conservative CSM licensing:** Every `rcsb.*` record carries a non-null `provenance_source` license key so experimental PDB records receive `CC0-1.0`, AlphaFold DB CSMs receive `CC-BY-4.0`, and mixed/custom CSM repositories (such as ModelArchive) safely default to `LicenseRef-provsnap-unverified` ([ADR 0030](0030-license-engine.md)).
- **Bandwidth efficiency:** Request only the GraphQL subtrees needed for the selected `record_sets`, deduplicate `ccd_cif` downloads per unique `comp_id`, and skip inapplicable conditional files (such as `sf_cif` for non-X-ray entries or wwPDB validation reports for CSMs).

## Prior Art and Market

The official [`rcsb-api`](https://github.com/rcsb/py-rcsb-api) Python package queries the [RCSB Data GraphQL API](https://data.rcsb.org/graphql) and [RCSB Search API v2](https://search.rcsb.org/index.html) across experimental and computational structures, while [wwPDB Versioned FTP](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site) and `files.rcsb.org` serve coordinates, biological assemblies, structure factors, validation reports, and CCD definitions.
None of those tools combine strict schema validation, per-record CSM license tagging, deduplicated CCD hashing, and deterministic Parquet record sets.

## Considered Options

1. Split `src/provsnap/sources/rcsb/` into `schemas.py`, `queries.py`, `responses.py`, and `adapter.py`, bump `normalize_version` to `2`, add `RCSB_FILES` host policy for `files.rcsb.org`, and key all nine `rcsb.*` record sets on `provenance_source` in `registry.toml` (chosen).
2. Keep all schemas, query builders, and adapter logic inside one monolithic `adapter.py`.
3. Fetch all nine GraphQL subtrees unconditionally on every run regardless of `source.record_sets`.

## Decision Outcome

We adopt Option 1.
Separating schemas, query builders, strict response readers, and adapter orchestration keeps each module compact, testable, and aligned with `src/provsnap/sources/pubchem/`.
Tailoring the GraphQL query to the requested `record_sets` avoids unnecessary payload bloat for lightweight entry-only runs while delivering complete SBDD, protein ML, and validation metadata when requested.

### Rules

- **Modular package layout (`src/provsnap/sources/rcsb/`):**
    - `schemas.py`: defines all nine Arrow schemas, `RecordSetDeclaration` objects, and batch builders (`ENTRIES`, `POLYMER_ENTITIES`, `LIGANDS`, `FILES`, `ASSEMBLIES`, `BINDING_AFFINITIES`, `NONPOLYMER_INSTANCES`, `POLYMER_INSTANCES`, `CITATIONS`).
    - `queries.py`: builds deterministic Search API v2 JSON queries from `NormalizedSource` (`filters`, `similarity`, raw `query`, `return_type`, `results_content_type`, `window`, and `cutoff` auto-wrapped in an outer `AND` group) and modular GraphQL query bodies.
    - `responses.py`: strictly parses holdings status, Search API v2 pages (handling `entry`, `polymer_entity`, `assembly`, and `non_polymer_entity` return types), planning GraphQL batches, and full GraphQL batches across all nine record sets.
    - `adapter.py`: implements `RcsbAdapter` (`normalize_version = 2`), Search API discovery + `ids` intersection, `sources` provenance filtering, matched-entity scoping, and multi-kind file planning and normalization.
- **Enriched and new schemas (`RcsbAdapter.normalize_version = 2`):**
    - Every one of the nine `rcsb.*` record sets carries a non-null `provenance_source` (`string`) column (`"PDB"` for experimental wwPDB entries, `"AlphaFoldDB"` for `AF_*` CSMs, `"ModelArchive"` for `MA_*` CSMs, or upstream `rcsb_comp_model_provenance.source_db` when present).
    - `rcsb.entries` removes `legacy_pdb_id` and adds `provenance_source`, `r_work`, `r_free`, `space_group`, `refinement_software`, `polymer_entity_count`, `nonpolymer_entity_count`, `water_count`, `assembly_count`, `molecular_weight_kda`, `keywords`, and `global_plddt`.
    - `rcsb.polymer_entities` adds `provenance_source`, `sequence_raw`, `organism_names`, `expression_hosts`, `gene_names`, `ec_numbers`, `asym_ids` (`label_asym_id`s), `auth_asym_ids`, `mutation_count`, `formula_weight_kda`, and `cluster_id_30` through `cluster_id_100`.
    - `rcsb.ligands` adds `provenance_source`, `formula_weight`, `comp_type`, `is_ligand_of_interest`, `drugbank_id`, `chembl_id`, and `pubchem_cid`.
    - `rcsb.files` adds `provenance_source` and nullable `file_qualifier` (`assembly_id` for `assembly_mmcif`, `comp_id` for `ccd_cif`, `null` otherwise).
    - `rcsb.assemblies` (`pdb.assembly:<pdb_id>_<assembly_id>`), `rcsb.binding_affinities` (`pdb.affinity:<pdb_id>_<index>`), `rcsb.nonpolymer_instances` (`pdb.nonpolymer_instance:<pdb_id>_<asym_id>`), `rcsb.polymer_instances` (`pdb.polymer_instance:<pdb_id>_<asym_id>`), and `rcsb.citations` (`pdb.citation:<pdb_id>_<citation_id>`) provide opt-in SBDD, protein ML, validation, and citation records.
- **Host policy and file routing:**
    - `src/provsnap/_net/policy.py` adds `RCSB_FILES` (`files.rcsb.org`, `HostKind.FILE`, `ResumeRule.STRONG_ETAG`, `rate = 5.0`, `connections = 4`).
    - `mmcif` uses `files-versioned.wwpdb.org` for experimental PDB entries and `models.rcsb.org` for CSMs; `bcif` uses `models.rcsb.org`; `assembly_mmcif`, `sf_cif`, `validation_cif`, `validation_xml`, and `ccd_cif` use `files.rcsb.org` (or `files-versioned.wwpdb.org` for versioned `sf_cif` when available).
    - `sf_cif` is planned only for experimental entries whose `experimental_methods` include X-ray or neutron diffraction; `validation_cif`, `validation_xml`, and `assembly_mmcif` are skipped cleanly for CSMs; `ccd_cif` is deduplicated once per unique `comp_id` across selected entries.
- **Shipped license registry (`src/provsnap/licenses/registry.toml`):**
    - All nine `rcsb.*` record sets declare `columns = ["provenance_source"]`.
    - Each record set maps `provenance_source = "PDB"` to `CC0-1.0` ([RCSB Usage Policy](https://www.rcsb.org/pages/usage-policy)) and `provenance_source = "AlphaFoldDB"` to `CC-BY-4.0` ([AlphaFold DB FAQ](https://alphafold.ebi.ac.uk/faq)), checked on `2026-12-09`.
    - Other CSM sources remain unlisted and conservatively tag as `LicenseRef-provsnap-unverified`.

### Consequences

- Good: Researchers can lock rich SBDD, protein ML, assembly, validation, citation, and CSM datasets in one reproducible `snapshot.lock` with automatic row-level license attribution.
- Good: Removing `legacy_pdb_id` and keying instances on `label_asym_id` eliminates legacy 4-character PDB and single-character chain fragility.
- Bad: `RcsbAdapter.normalize_version` bumps to `2`, so existing v1 RCSB snapshots keep v1 hashes and new runs emit v2 hashes.
- Risk: RCSB GraphQL fields for CSMs or newer validation metrics may be null or absent on older entries.
  Strict response readers allow nullable leaf values while still rejecting unexpected or renamed object keys (`record.column_mismatch`).

### Confirmation

- `tests/unit/net/test_policy.py` verifies `RCSB_FILES` (`files.rcsb.org`).
- `tests/unit/core/test_licensing.py` verifies all nine `rcsb.*` registry rules (`PDB` -> `CC0-1.0`, `AlphaFoldDB` -> `CC-BY-4.0`, `ModelArchive` -> `LicenseRef-provsnap-unverified`).
- `tests/unit/sources/test_rcsb.py` and `tests/contract/test_rcsb_contract.py` test all nine record sets, all seven file kinds, Search API v2 query compilation (`filters`, `similarity`, raw `query`, `return_type` scoping, `sources` filter, CSMs), and `provsnap.testing.check_adapter`.
- `pixi run ruff check`, `pixi run ty check`, and `pixi run pytest` pass cleanly.

## Pros and Cons of the Options

### Modular `src/provsnap/sources/rcsb/` with Enriched v2 Schemas, `RCSB_FILES`, and `provenance_source` Licensing

We split schemas, query builders, response parsers, and adapter orchestration, enrich existing tables, add five opt-in record sets and five file kinds, add `files.rcsb.org`, and tag records by `provenance_source`.

- Good, because each module has a single clear responsibility and mirrors `src/provsnap/sources/pubchem/`.
- Good, because CSMs receive exact per-record licensing without weakening `CC0-1.0` experimental PDB attribution.
- Bad, because it increments `RcsbAdapter.normalize_version` to `2`.

### Monolithic `adapter.py`

We would add all nine schemas and Search API v2 query builders directly into `adapter.py`.

- Good, because no new files are created.
- Bad, because `adapter.py` would exceed 2,000 lines and mix schema, query, and orchestration concerns.

### Unconditional Full GraphQL Fetch

We would always request all nine GraphQL subtrees on every `rcsb` run.

- Good, because there is only one static GraphQL query string.
- Bad, because simple `entries`-only runs would pull megabytes of unused instance and ligand validation JSON per batch.

## Open Questions and Further Research

- Whether `rcsb.files` should later fetch versioned structure-factor files directly from `files-versioned.wwpdb.org` once revision-pinned structure-factor URLs are audited across a large live corpus (research priority: low).
- Whether `RcsbAdapter` should later reuse prefetched GraphQL planning responses when only `entries`-level planning fields are requested (research priority: low).

## Related Decisions

- [ADR 0030](0030-license-engine.md): conservative license registry attribution.
- [ADR 0033](0033-network-politeness.md): host policy groups and rate limits.
- [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md): strict upstream response validation.
- [ADR 0093](0093-rcsb-adapter-and-read-only-post.md): baseline RCSB PDB adapter.
- [ADR 0106](0106-rcsb-search-queries-csm-and-record-sets.md): `lock-v1` extensions implemented here.

## References

1. [RCSB PDB Data API GraphQL Documentation](https://data.rcsb.org/index.html).
   RCSB PDB.
   Accessed `2026-12-09`.
2. [RCSB PDB Search API v2 Documentation](https://search.rcsb.org/index.html).
   RCSB PDB.
   Accessed `2026-12-09`.
3. [RCSB PDB Usage Policy](https://www.rcsb.org/pages/usage-policy).
   RCSB PDB.
   Accessed `2026-12-09`.
4. [AlphaFold Protein Structure Database FAQ](https://alphafold.ebi.ac.uk/faq).
   EMBL-EBI and Google DeepMind.
   Accessed `2026-12-09`.
