# ADR 0102: Expanded PubChem Compound Descriptors, Pointer Classification, and Prefetch Reuse

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We expand `pubchem.compounds` from 15 to 24 descriptor columns using nine additional properties that appear verbatim in both PUG-REST CSV and PubChem 2D bulk SDF files, preserving cross-path Merkle root equality and bumping `PubchemAdapter.normalize_version` to `2`.
We fix pointer classification in `src/provsnap/sources/pubchem/responses.py` so PUG-View values carrying `ExternalTableName` alongside `ExternalTableNumRows` are marked as pointers, and we document that the undocumented PubChem SDQ CGI endpoint returns HTTP 404.
We eliminate duplicate heading-page HTTP requests by caching `PlannedRequest` reads made during `plan()` and reusing those context-issued `Retrieved` objects inside `PubchemAdapter.fetch()`.
We expand `src/provsnap/licenses/registry.toml` to version `2026-12-09` with `CC-BY-NC-SA-3.0-IGO` and newly audited depositors from our 552-heading PubChem census.

## Context and Problem Statement

In [ADR 0095](0095-pubchem-api-adapter.md) and [ADR 0096](0096-pubchem-record-schemas.md), we shipped the initial `pubchem` adapter with 15 compound descriptors, pointer detection for `ExternalTableName`, per-heading discovery during `plan()`, and an initial set of audited annotation depositors.
On 2026-12-09, we collected a local ground-truth PubChem corpus covering page 1 of all 552 `Compound` headings and 20 benchmark compound records.
We also harvested all 728 pages (665,141 annotations across 58 depositors) of 101 curated ADMET, SBDD, cheminformatics, toxicology, and pharmacology headings plus their 20 `(Complete)` variants, along with official PubChem SDF and API documentation.
Four concrete gaps surfaced from that empirical census:

1. Cheminformatics and SBDD workflows commonly require IUPAC names, monoisotopic mass, stereocenter and isotope counts, component counts, and 2D CACTVS fingerprints, all of which PubChem provides identically in both PUG-REST CSV and 2D `CURRENT-Full/SDF` dumps.
2. Over 5,000 annotations on page 1 alone (and 23,816 annotations across the 121-heading full corpus) carry `{"ExternalTableName": "...", "ExternalTableNumRows": N}`, which `responses._extract_values` misclassified as `is_pointer = False` because it checked exact key equality with `{"ExternalTableName"}`.
   Probing 22 external table collections against `https://pubchem.ncbi.nlm.nih.gov/sdq/sdqagent.cgi` returned HTTP 404 on every collection, confirming that the undocumented SDQ CGI endpoint is unavailable and absent from official PubChem PUG-View documentation.
3. During `plan()`, `PubchemAdapter` fetched page 1 of every heading (and pages 2 through `TotalPages` when `linked_compounds` was true) using bare URL strings, then scheduled pages 1 through `TotalPages` again in `Plan.requests`, causing `BaseAdapter.fetch()` to send every heading page twice over the network.
4. Across all 552 `Compound` headings, 91 depositors on page 1 and several high-volume depositors on deeper pages (including `SangsterLogP`, `IUPAC Digitized pKa Dataset`, `DrugCentral`, `NIOSH`, `OSHA`, `LactMed`, `Open Targets`, `ChEBI`, `LIPID MAPS`, `PDBe`, `JECFA`, `WHO Model Lists of Essential Medicines`, and EPA, FDA, NCI, USDA, and USGS sources) were absent from `src/provsnap/licenses/registry.toml`, leaving clean public-domain and Creative Commons records tagged as `LicenseRef-provsnap-unverified`.

How do we broaden PubChem compound coverage, fix pointer classification and duplicate heading requests, handle external tables safely, and expand verified depositor licensing without breaking cross-path determinism or `lock-v1` compatibility?

## Decision Drivers

- Cross-path determinism: PUG-REST CSV and bulk 2D `CURRENT-Full/SDF` must continue to yield identical `pubchem.compounds` Arrow batches and Merkle roots ([ADR 0035](0035-pubchem-fetch-paths.md)).
- Politeness and efficiency: `PubchemAdapter` must not fetch the same heading page twice in one run ([ADR 0033](0033-network-politeness.md), [ADR 0060](0060-pubchem-rate-and-throttling-status.md)).
- Official endpoints only: provsnap must not depend on undocumented or retired CGI endpoints.
- Conservative license attribution: every new rule in `src/provsnap/licenses/registry.toml` must cite a primary license statement checked on `2026-12-09`, while mixed, custom, or proprietary depositors remain unlisted ([ADR 0030](0030-license-engine.md)).
- Specification stability: changes must remain strictly compatible with `lock-v1` ("The Derivation Record" and "Options of the Built-in Sources" in `docs/spec/lock-v1.md`).

## Prior Art and Market

[PubChemPy](https://pubchempy.readthedocs.io/) exposes PUG-REST compound properties including stereocenter counts, `monoisotopic_mass`, `iupac_name`, `covalent_unit_count`, and `cactvs_fingerprint`, but does not enforce cross-path equivalence with bulk SDF dumps or content-addressed lockfiles.
[ChEMBL](https://www.ebi.ac.uk/chembl/) and [RDKit](https://www.rdkit.org/) compute or store stereochemistry, salt-component counts, and substructure keys as standard first-pass cheminformatics filters for ADMET and SBDD dataset curation.
In PubChem's own documentation, the [PUG-View documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view) documents per-compound, per-heading, and `/rest/pug_view/structure/compound/<cid>/JSON` endpoints, and does not document any public SDQ query endpoint.

## Considered Options

1. Add the nine cross-path-equal SDF and PUG-REST compound descriptors, fix `ExternalTableNumRows` pointer detection without adding SDQ fetching, reuse prefetched `PlannedRequest` artifacts in `PubchemAdapter.fetch()`, and add verified primary-source rules to `registry.toml` (chosen).
2. Add 3D conformer descriptors (such as `Volume3D`) and patent counts to `pubchem.compounds`, which are absent from 2D `CURRENT-Full/SDF` files.
3. Keep `PubchemAdapter` using `BaseAdapter.fetch()` unchanged and leave duplicate heading-page requests in place.
4. Scrape undocumented PubChem web endpoints to dereference `ExternalTableName` pointers.

## Decision Outcome

We adopt Option 1.
It maximizes cheminformatics value while preserving exact API-versus-bulk Merkle root equality, halves HTTP traffic for linked-compound annotation runs, avoids brittle undocumented endpoints, and keeps license tagging conservative and auditable.

### Rules

- `COMPOUND_PROPERTIES`, `COMPOUNDS_SCHEMA`, `CompoundRow`, `parse_compounds_csv`, `parse_sdf_compounds`, and `_compounds_batch` include nine additional columns in fixed order after `heavy_atom_count`:
    - `iupac_name` (`string`, `IUPACName` / `PUBCHEM_IUPAC_NAME`),
    - `monoisotopic_mass` (`string` verbatim, `MonoisotopicMass` / `PUBCHEM_MONOISOTOPIC_WEIGHT`),
    - `isotope_atom_count` (`int64`, `IsotopeAtomCount` / `PUBCHEM_ISOTOPIC_ATOM_COUNT`),
    - `defined_atom_stereo_count` (`int64`, `DefinedAtomStereoCount` / `PUBCHEM_ATOM_DEF_STEREO_COUNT`),
    - `undefined_atom_stereo_count` (`int64`, `UndefinedAtomStereoCount` / `PUBCHEM_ATOM_UDEF_STEREO_COUNT`),
    - `defined_bond_stereo_count` (`int64`, `DefinedBondStereoCount` / `PUBCHEM_BOND_DEF_STEREO_COUNT`),
    - `undefined_bond_stereo_count` (`int64`, `UndefinedBondStereoCount` / `PUBCHEM_BOND_UDEF_STEREO_COUNT`),
    - `covalent_unit_count` (`int64`, `CovalentUnitCount` / `PUBCHEM_COMPONENT_COUNT`), and
    - `fingerprint_2d` (`string`, `Fingerprint2D` / `PUBCHEM_CACTVS_SUBSKEYS`).
- `PubchemAdapter.normalize_version` increases from `1` to `2` because `pubchem.compounds` gains columns and `is_pointer` changes for annotations carrying `ExternalTableNumRows`.
- `responses._extract_values` classifies an annotation as `is_pointer = True` when `values` is nonempty and every `Value` object has `"ExternalTableName"` present and keys that are a subset of `{"ExternalTableName", "ExternalTableNumRows"}`.
- Provsnap does not call `sdqagent.cgi` or any undocumented PubChem endpoint; pointer annotations retain their verbatim `value_text` and `external_table_name` for structured downstream parsing ([ADR 0103](0103-pubchem-json-unpacking-annotation-parsers.md)) and cross-linking to official sources such as `rcsb` and `chembl`.
- During `plan()`, `PubchemAdapter` reads heading pages through exact `PlannedRequest` objects via `context.read_api(planned_req)` and stores each returned `Retrieved` in a per-run prefetch map cleared on `_reset_run_state()`.
- `PubchemAdapter.fetch()` returns the cached context-issued `Retrieved` whenever `(request.url, request.body)` matches an entry in the prefetch map whose `request` equals the planned request, and sends only uncached requests through `context.read_api` or `context.download`.
- `src/provsnap/licenses/registry.toml` bumps `version` to `"2026-12-09"`, adds license facts for `CC-BY-NC-SA-3.0-IGO`, and adds matching `pubchem.annotations` and `pubchem.annotation_compound_links` rules for every newly verified depositor with its primary `statement_url` and `checked_on = 2026-12-09`.
- `parse_bioactivities_tsv` in `src/provsnap/sources/pubchem/bulk.py` accepts both the live NCBI `bioactivities.tsv.gz` column names (`Activity Value`, `Protein Accession`, `Gene ID`, `Target TaxID`) and the legacy aliases (`Activity Value [uM]`, `Target Accession`, `Target GeneID`, `TaxID`).

### Consequences

- Good: Users receive stereochemistry, isotope, salt-component, monoisotopic mass, IUPAC name, and 881-bit CACTVS 2D fingerprints in `pubchem.compounds` without losing API-versus-bulk Merkle root equality.
- Good: Annotation runs eliminate every duplicate page-1 fetch and halve total HTTP traffic for `linked_compounds = true` selections.
- Good: Pointers with row counts are accurately flagged as `is_pointer = True`, and tens of thousands of additional real PubChem annotations receive verified SPDX or US federal public-domain licenses.
- Bad: `PubchemAdapter.normalize_version` increments to `2`, so existing version 1 `pubchem` locks keep their version 1 hashes and new runs produce version 2 hashes.
- Neutral: `check_plans` continues to count both planning reads and planned requests conservatively against `MAX_REQUESTS`, while actual wire traffic drops.
- Risk: PubChem could rename an SDF tag or CSV column in the future.
  We would detect this immediately via `UpstreamError` in strict parsers or cross-path root tests in `tests/unit/sources/test_pubchem_bulk.py`.

### Confirmation

- `tests/unit/sources/test_pubchem_bulk.py` verifies exact Arrow batch and RFC 6962 Merkle root equality between PUG-REST CSV and gzipped SDF chunks across all 24 `pubchem.compounds` columns.
- `tests/unit/sources/test_pubchem.py` verifies `is_pointer = True` for `ExternalTableNumRows` records, verifies `PubchemAdapter.normalize_version == 2`, verifies single-fetch reuse of prefetched heading pages, and runs `check_adapter`.
- `tests/unit/core/test_licensing.py` and `pixi run reuse` verify the updated `src/provsnap/licenses/registry.toml`.

## Pros and Cons of the Options

### Add Nine Cross-Path-Equal Descriptors, Fix Pointers, Reuse Prefetched Pages, and Expand Audited Registry

We extend `pubchem.compounds` strictly to fields present in both API CSV and 2D bulk SDF, fix pointer classification, cache context-issued heading reads across `plan()` and `fetch()`, and expand `registry.toml` only with primary-verified depositors.

- Good, because it preserves cross-path determinism ([ADR 0035](0035-pubchem-fetch-paths.md)) while delivering core cheminformatics descriptors.
- Good, because reusing context-issued `Retrieved` objects satisfies `_fetch` and `check_adapter` identity checks without double-fetching.
- Bad, because it bumps `normalize_version` to `2`.

### Add 3D Conformer and Patent Descriptors

We would include PUG-REST-only properties such as `Volume3D` and `PatentCount` in `pubchem.compounds`.

- Good, because callers using PUG-REST would receive extra columns.
- Bad, because 2D `CURRENT-Full/SDF` files lack those tags, breaking cross-path Merkle root equality ([ADR 0035](0035-pubchem-fetch-paths.md)).

### Keep Default `BaseAdapter.fetch()` Without Prefetch Reuse

We would leave `PubchemAdapter` inheriting `BaseAdapter.fetch()` unchanged.

- Good, because it avoids overriding `fetch()`.
- Bad, because every heading page read during `plan()` is requested a second time over HTTP, wasting PubChem quota and wall-clock time.

### Dereference External Tables Through Undocumented SDQ Endpoints

We would attempt to fetch external table rows through `sdqagent.cgi`.

- Good, because it would have inline rows if the endpoint worked.
- Bad, because all 22 probed collections returned HTTP 404 on 2026-12-09 and the endpoint is undocumented.

## Open Questions and Further Research

- Should a future release add an optional separate record set (for example `pubchem.compound_3d_properties` or `pubchem.structures`) backed by 3D conformer SDF dumps or `/rest/pug_view/structure/compound/<cid>/JSON` without disturbing `pubchem.compounds` cross-path equality?
  (research priority: medium)
- Should `check_plans` deduplicate already-prefetched `PlannedRequest` entries from the combined `sent + planned` ceiling count so multi-heading `linked_compounds = true` runs do not count each prefetched page twice toward `MAX_REQUESTS`?
  (research priority: low)

## Related Decisions

- [ADR 0030](0030-license-engine.md): license registry schema and conservative unverified fallback.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem fetch paths and API-versus-bulk root equality.
- [ADR 0095](0095-pubchem-api-adapter.md): the built-in PubChem API adapter.
- [ADR 0096](0096-pubchem-record-schemas.md): PubChem record schemas and value preservation.
- [ADR 0103](0103-pubchem-json-unpacking-annotation-parsers.md): JSON-unpacking, source-aware annotation parsers for ADMET and SBDD headings.
- [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md): modular BioAssay metadata, analysis-ready Parquet derivations, and the consolidated limitations and rough-edges inventory for PubChem.

## References

1. [PUG-REST Documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
2. [PUG-View Documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
3. [PubChem Downloads and SD Tags](https://pubchem.ncbi.nlm.nih.gov/docs/downloads).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
4. [PubChemPy Documentation](https://pubchempy.readthedocs.io/).
   Matt Swain.
   Accessed `2026-12-09`.
5. [Creative Commons Attribution-NonCommercial-ShareAlike 3.0 IGO](https://creativecommons.org/licenses/by-nc-sa/3.0/igo/).
   Creative Commons.
   Accessed `2026-12-09`.
