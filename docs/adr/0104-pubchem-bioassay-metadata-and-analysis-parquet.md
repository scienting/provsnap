# ADR 0104: Modular PubChem BioAssay Metadata, Bulk Catalog Parsers, Analysis-Ready Parquet Derivations, and Current Limitations

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We split the PubChem source and derivation pipeline into focused schema, response, bulk FTP, pure analysis, and engine derivation modules.
We enrich `pubchem.bioactivities` and `pubchem.bioactivity_summaries` (bumping `PubchemAdapter.normalize_version` to `3`) so experimental metadata (`assay_name`, `assay_source_id`, `assay_description`, `assay_protocol`, `assay_comment`), CSV `RESULT_*` unit and type definitions (`result_metadata`), `depositor_smiles`, `activity_url`, `activity_unit`, `sid_group`, and `pmid` are preserved verbatim instead of discarded.
We add bounded streaming parsers in `src/provsnap/sources/pubchem/bulk.py` for NCBI `bioassays.tsv.gz`, `CID-SMILES.gz`, `CID-InChI-Key.gz`, and `CID-Synonym-filtered.gz`, and we add two analysis-ready derivation transforms (`provsnap.pubchem_bioaffinity_table` and `provsnap.pubchem_compound_annotations`) that export directly to analysis-ready Parquet tables with `p_activity`, row-level target resolution, experimental context, and compound descriptors.
We also record the concrete scope boundaries, upstream limitations, and operational rough edges of PubChem support in this repository.

## Context and Problem Statement

After expanding PubChem compound descriptors ([ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md)) and JSON-unpacking annotation parsers ([ADR 0103](0103-pubchem-json-unpacking-annotation-parsers.md)), we audited the full pipeline against real PubChem ground-truth data.
That corpus spans 25 version-pinned BioAssay CSVs across ChEMBL, BindingDB, EPA ToxCast, and PDBbind, 750 assay summaries, the 2.9 GiB `bioactivities.tsv.gz` (303.8 million rows), the 1.7 million-assay `bioassays.tsv.gz`, and 744,519 annotations across 123 headings.
Four practical gaps surfaced for computational chemistry and computational biology studies:

1. **Dropped experimental and unit metadata:** `parse_assay_summaries` discarded `SourceID`, `Description`, `Protocol`, `Comment`, `HasScore`, `NumberOfTIDs`, `CIDCountAll`, and `CIDCountActive`, and `BIOACTIVITIES_SCHEMA` omitted even `assay_name`.
   Meanwhile, `parse_assay_csv` dropped all five `RESULT_*` header rows (`RESULT_TYPE`, `RESULT_UNIT`, `RESULT_DESCR`, `RESULT_IS_ACTIVE_CONCENTRATION`, and `RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER`), `PUBCHEM_EXT_DATASOURCE_SMILES`, and `PUBCHEM_ACTIVITY_URL`.
   In real EPA ToxCast (`AID 2282934`), BindingDB (`AID 1798641`), and PDBbind (`AID 977610`) CSVs, the measurement unit (`MICROMOLAR` or `NANOMOLAR`) and the active-concentration marker (`RESULT_IS_ACTIVE_CONCENTRATION = TRUE`) exist only in those header rows.
   Likewise, `parse_bioactivities_tsv` dropped `Activity Unit`, `PMID`, and `SID Group`, and `BIOACTIVITY_SUMMARIES_SCHEMA` omitted assay experimental descriptions.
2. **Multi-target Cartesian explosion risk:** Assays such as BindingDB isoform panels (`AID 1798641`, 12 Carbonic Anhydrase isoforms) and PDBbind (`AID 977610`, thousands of PDB protein chains) list all targets in `AssaySummary.Target` (`pubchem.bioactivity_target_links`) while naming the row-specific target inside CSV columns typed `TARGET_NCBI_PROTEIN_ACCESSION` and `TARGET_NAME`.
   Joining `pubchem.bioactivities` to `pubchem.bioactivity_target_links` solely on `aid` multiplies every measurement across unrelated targets.
3. **Manual multi-table assembly before analysis:** Building a single analysis-ready Parquet table for QSAR, ADMET, or protein-ligand affinity modeling required joining three to five separate tables (`bioactivities`, `bioactivity_compound_links`, `bioactivity_target_links`, `compounds`, or the annotation equivalents).
   Researchers also had to normalize molar units, compute `p_activity`, parse ChEMBL comment blocks, and track `(Complete)` sibling availability manually.
4. **Monolithic files and missing offline catalog discovery:** `adapter.py` grew to nearly 1,900 lines and `deriving.py` embedded PubChem-specific schemas inline.
   In addition, CLI `provsnap derive` did not expose `--chembl-aid` or list the PubChem transforms in its help text, and `bulk.py` lacked a streaming parser for `bioassays.tsv.gz` for offline AID discovery.

How do we organize PubChem retrieval and processing into focused modules, preserve complete binding-affinity, target, and experimental metadata, deliver analysis-ready Parquet tables through `provsnap derive` and `provsnap export`, and document every current limitation transparently?

## Decision Drivers

- Lock specification compatibility: `lock-v1` fixes the closed list of seven `pubchem.*` raw record-set names (`compounds`, `annotations`, `annotation_compound_links`, `bioactivities`, `bioactivity_compound_links`, `bioactivity_target_links`, `bioactivity_summaries`), while adapter ADRs govern columns and `derived.*` record sets are open.
- Zero lost experimental context: every assay description, protocol, comment, `RESULT_*` column definition, depositor SMILES, activity URL, `Activity Unit`, and `PMID` returned by PubChem must survive normalization.
- Scientific safety against silent wrong attribution: multi-target assays must resolve row-level target overrides first and collapse unresolved multi-target assay lists into one row per measurement rather than duplicating binding-affinity rows.
- Modular architecture and pure core: schema definitions, bulk parsers, pure analysis builders, and engine derivations must live in focused modules obeying the layering, purity, and Unicode-table guards ([ADR 0019](0019-unicode-without-normalization.md), [ADR 0045](0045-test-guards.md)).
- Honest limitation tracking: researchers must be able to see every upstream constraint and rough edge before designing a benchmark or study.

## Prior Art and Market

[ChEMBL](https://www.ebi.ac.uk/chembl/) standardizes molar potency measurements into `pChEMBL` (`-log10(value_M)`) alongside explicit target types, confidence scores, and data validity comments.
[Papyrus](https://jcheminf.biomedcentral.com/articles/10.1186/s13321-022-00672-x) and [BindingDB](https://www.bindingdb.org/) assemble flat bioactivity tables pairing ligand SMILES, UniProt accessions, assay context, and standardized affinity values, but distribute static snapshots without cryptographic lockfiles or row-level license tracking.
By keeping raw immutable `pubchem.*` record sets separate from versioned `derived.pubchem_bioaffinity` and `derived.pubchem_compound_annotations` tables, provsnap delivers flat, analysis-ready Parquet files with full Croissant 1.1 metadata, row-level license enforcement, and deterministic provenance back to exact upstream bytes.

## Considered Options

1. Split PubChem into `schemas.py`, `responses.py`, `bulk.py`, `adapter.py`, `_core/pubchem_analysis.py`, and `_engine/pubchem_derivations.py`; enrich `pubchem.bioactivities` and `pubchem.bioactivity_summaries` (`normalize_version = 3`); add bulk catalog and compound-extra parsers; and ship `pubchem_bioaffinity_table` and `pubchem_compound_annotations` derivations exported via `provsnap export --format parquet` (chosen).
2. Leave raw BioAssay schemas minimal and fetch `/assay/aid/<aid>/description/JSON` separately at export time.
3. Add new raw `pubchem.*` record sets (such as `pubchem.assays` or `pubchem.compound_3d`) directly to `PubchemAdapter`.

## Decision Outcome

We adopt Option 1.
It keeps `lock-v1` strictly intact, captures every experimental and unit field already returned by PubChem without extra HTTP requests, provides one-command Parquet exports ready for computational chemistry and biology studies, and keeps the codebase modular and maintainable.

### Rules

- **Modular package layout:**
    - `src/provsnap/sources/pubchem/schemas.py` defines all seven `lock-v1` Arrow schemas, `RecordSetDeclaration` objects, `encode_id_part`, and record-batch builders (reexported by `adapter.py` for backwards compatibility).
    - `src/provsnap/sources/pubchem/responses.py` parses PUG-REST and PUG-View HTTP responses, including `AssaySummary` experimental fields (`source_id`, `description`, `protocol`, `comment`, `has_score`, `number_of_tids`, `cid_count`, `active_cid_count`) and BioAssay CSV `RESULT_*` metadata (`result_metadata` canonical JSON), `depositor_smiles`, and `activity_url`.
    - `src/provsnap/sources/pubchem/bulk.py` provides bounded streaming FTP parsers (`parse_sdf_compounds`, `parse_cid_dates`, `parse_cid_smiles`, `parse_cid_inchikey`, `parse_cid_synonyms`, `parse_bioactivities_tsv`, `parse_bioassays_tsv`, and `verify_ncbi_md5`).
    - `src/provsnap/_core/pubchem_analysis.py` implements pure, ASCII-deterministic `extract_bioaffinity_from_assay_row`, `normalize_molar_unit`, `compute_p_activity`, `build_bioaffinity_rows`, and `build_compound_annotation_rows`.
    - `src/provsnap/_engine/pubchem_derivations.py` houses all five PubChem derivation schemas and builders invoked by `derive_run`.
- **Enriched raw BioAssay schemas (`PubchemAdapter.normalize_version = 3`):**
    - `pubchem.bioactivities` appends `assay_name`, `assay_source_id`, `assay_description`, `assay_protocol`, `assay_comment`, `depositor_smiles` (role `molecule.smiles`), `activity_url`, and non-null `result_metadata` (canonical JSON mapping TID column names to `type`, `unit`, `descr`, `is_active_concentration`, and `is_active_concentration_qualifier`).
    - `pubchem.bioactivity_summaries` appends `sid_group`, `activity_unit`, `pmid`, `assay_name`, `assay_source_id`, `assay_method`, `assay_description`, `assay_protocol`, and `assay_comment`, and converts other molar units (`fM`, `pM`, `nM`, `mM`, `M`) cleanly into `activity_value_um`.
- **Analysis-ready derived Parquet tables:**
    - `pubchem_bioaffinity_table` (`provsnap.pubchem_bioaffinity_table`, version `1`) writes `derived.pubchem_bioaffinity` (50 data columns plus 6 reserved columns) from `pubchem.bioactivities` (with `bioactivity_compound_links` and `bioactivity_target_links`) and/or `pubchem.bioactivity_summaries`, optionally enriched with `pubchem.compounds`.
      It extracts `activity_type`, `activity_relation`, `activity_value`, `activity_unit`, `activity_value_um`, `p_activity` (`6 - log10(activity_value_um)` rounded to 6 decimals for finite positive molar values), `pmid`, `pdb_id`, `data_validity_comment`, ChEMBL comment metadata (`target_chembl_id`, `target_type`, `target_confidence`), and `is_chembl_duplicate`.
      It recognizes real NCBI `RESULT_IS_ACTIVE_CONCENTRATION` and `RESULT_IS_ACTIVE_CONCENTRATION_QUALIFIER` flags (`TRUE`, `true`, `1`, `yes`).
      Target attribution obeys strict precedence: `row_override` (from row-level `TARGET_NCBI_PROTEIN_ACCESSION` / `TARGET_NAME`), then `assay_single_target`, then `assay_multi_target` (semicolon-joined sorted accessions in a single row with `target_count`, preventing Cartesian duplication), then `assay_no_target` (or `bulk_row` for `pubchem.bioactivity_summaries`).
    - `pubchem_compound_annotations` (`provsnap.pubchem_compound_annotations`, version `1`) writes `derived.pubchem_compound_annotations` (43 data columns plus 6 reserved columns) by joining `pubchem.annotations`, `pubchem.annotation_compound_links`, `parse_annotation_value` (version 2), and optional `pubchem.compounds`, adding `base_heading`, `is_complete_variant`, and `has_complete_sibling`.
    - Both derived tables declare semantic `ColumnRole` definitions (`molecule.smiles`, `molecule.inchikey`, and `property` roles for `activity_value_um`, `p_activity`, `xlogp`, `tpsa`, and `complexity`) so `provsnap export --format parquet` emits self-describing Parquet files and Croissant 1.1 metadata.
- **CLI exposure:** `provsnap derive` exposes all seven transforms (`license_filter`, `date_window`, `pubchem_parse_annotations`, `pubchem_merge_compounds`, `chembl_pubchem_dedup`, `pubchem_compound_annotations`, and `pubchem_bioaffinity_table`) and accepts repeatable `--chembl-aid` for `chembl_pubchem_dedup` and `pubchem_bioaffinity_table`.

### Current Limitations and Rough Edges

Researchers and maintainers should account for the following deliberate scope boundaries and upstream PubChem constraints:

1. **Closed `lock-v1` record-set list and explicit AID selection:** `lock-v1` fixes exactly seven `pubchem.*` raw record sets and requires explicit AID lists in `[source.select.assays]` (up to ~490,000 AIDs under the 64 MiB lock ceiling).
   Dynamic target-to-AID or compound-to-AID discovery is intentionally outside `provsnap lock`.
   Use `parse_bioassays_tsv` over a locally downloaded `Bioassay/Extras/bioassays.tsv.gz` to discover AIDs offline by UniProt accession, Gene ID, Taxonomy ID, or depositor, then pin the resulting explicit AID list in a recipe.
2. **Compound `HeadingType` only:** `lock-v1` restricts `heading_type` to `Compound` (552 headings).
   Non-compound PubChem annotation namespaces (`Substance`, `Patent`, `Gene`, `Protein`, `Pathway`, `Cell`, and `Taxonomy`) are not currently selectable.
3. **External table pointers and unavailable SDQ CGI:** 23,816 annotations in our 123-heading ground-truth corpus (including `Drug Targets`, `Chemical-Target Interactions`, `Protein Bound 3D Structures`, `EPA Ecotoxicity`, `IUPAC Digitized pKa Dataset`, and `ToxValDB` OEL tables) are pointer-only (`ExternalTableName`).
   All 22 probed collections on `sdqagent.cgi` returned HTTP 404 on `2026-12-09` ([ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md)), so provsnap does not dereference pointer tables.
   Lock binding affinity through `[source.select.assays]` or the `chembl` adapter, and lock 3D protein-ligand complexes through the `rcsb` adapter using `pdb_id` from `PDBe Structure Code` or `derived.pubchem_bioaffinity`.
4. **No 3D conformers, Substance records, or patent tables in `pubchem.compounds`:** 3D conformer descriptors (`Volume3D`, conformer coordinates, MMFF94 energies) and patent counts are absent from 2D `CURRENT-Full/SDF` dumps and are excluded from `pubchem.compounds` to preserve API-versus-bulk Merkle root equality ([ADR 0035](0035-pubchem-fetch-paths.md), [ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md)).
5. **Unparsed narrative prose and single primary value per annotation:** Narrative headings (`Drugs`, `Metabolism/Metabolites`, `Adverse Effects`, `Mechanism of Action`, `Pharmacodynamics`, `Toxicity Summary`) intentionally return `parser_rule = "unparsed"` when they contain no unambiguous measurement or structured identifier, preserving precision over recall.
   Annotations containing multiple measurements emit one primary parsed value plus `item_count` and verbatim `value_text`; multi-row explosion remains future work ([ADR 0103](0103-pubchem-json-unpacking-annotation-parsers.md)).
   Measurement units in `derived.pubchem_compound_annotations` remain in their normalized depositor units (for example `mg/mL`, `g/L`, `mmHg`, `degC`) rather than being converted to a single SI unit.
6. **Bulk `bioactivities.tsv.gz` size, mutability, and streaming speed:** Live NCBI `bioactivities.tsv.gz` is 2.9 GiB gzipped (303,861,220 rows as of `2026-12-09`), requires `MAX_BYTES >= 4 GiB`, is rewritten in place by NCBI (`tier = "dated"` rather than `exact`), and takes minutes to decompress in pure Python.
   For targeted datasets (tens to thousands of assays), version-pinned BioAssay CSVs (`pubchem.bioactivities`, `tier = "exact"`) are faster, immutable at `(version, revision)`, and carry richer TID metadata.
7. **Target identifier heterogeneity across depositors:** PubChem BioAssay mixes UniProt accessions (`P00533`), NCBI RefSeq/GenBank protein IDs (`NP_446335`, `AGS09764`), PDB chain identifiers (`10GS_A`), NCBI Gene IDs (`5914`), and organism Taxonomy IDs (`2697049`).
   Version-pinned `AssaySummary.Target` JSON exposes only `(Accession, Name)` and omits `GeneID` and `TaxID`, whereas bulk `bioactivities.tsv.gz` and `bioassays.tsv.gz` include `Gene ID`, `Target TaxID`, and `UniProts IDs`.
   Additionally, `pubchem.bioactivities` carries `assay_description` and `assay_protocol` as free text; temperature, buffer pH, cell line, and incubation time are preserved verbatim for inspection rather than regex-extracted into structured columns.
8. **Conservative license gating and unverified depositors:** In our 121-heading corpus, 64.3% of annotations belong to 127 audited depositors in `registry.toml`, while ~35.7% come from mixed, custom, or proprietary sources tagged `LicenseRef-provsnap-unverified`.
   Some BioAssay depositors, such as Shanghai Institute of Organic Chemistry (PDBbind), also remain unverified.
   `provsnap export` omits unverified rows by design and omits noncommercial rows (`DrugBank`, `HMDB`, `IUPAC pKa`, `WHO ATC`, `JECFA`) unless `--allow-noncommercial` is passed.
9. **Rate limits, ceiling accounting, and `ListKey` paging:** PubChem enforces 5 requests per second (provsnap paces at 4 requests per second with `X-Throttling-Control` backoff), and default `MAX_REQUESTS = 500` must be raised for large whole-heading harvests.
   In addition, `check_plans` counts planning reads plus planned requests conservatively even though prefetch reuse eliminates duplicate HTTP traffic.
   Assays exceeding 10,000 substance IDs require an extra `listkey` request and 10,000-row slicing; if PubChem updates a heading mid-run and `TotalPages` drifts, normalization aborts with `UpstreamError`.
10. **Upstream encoding quirks:** Some PUG-View pages (such as WHO ATCvet) and older BioAssay CSVs contain invalid UTF-8 bytes repaired through Windows-1252 (`repaired = true` on `pubchem.annotations`).
    In `derived.pubchem_bioaffinity`, if a recipe requests `[source.select.assays]` without requesting all tested CIDs in `[source.select.compounds]`, `smiles` and compound descriptor columns are populated only for CIDs present in `pubchem.compounds` (while `depositor_smiles` from the assay CSV remains available whenever the depositor supplied it).

### Consequences

- Good: Computational chemists and biologists can run `lock` -> `derive` -> `export --format parquet` to produce self-contained, Croissant-documented Parquet tables carrying quantitative binding affinity (`p_activity`, `activity_value_um`), target attribution without multi-target Cartesian explosions, full assay experimental context, and compound descriptors.
- Good: PubChem code is split into small, focused modules (`schemas.py` at 100% test coverage, `_core/pubchem_analysis.py` above 95% branch coverage).
- Good: Every real-world PubChem limitation and rough edge is documented alongside concrete workarounds.
- Bad: `PubchemAdapter.normalize_version` bumps to `3` because `pubchem.bioactivities` and `pubchem.bioactivity_summaries` gain columns.
- Neutral: Repeating `assay_description`, `assay_protocol`, and `assay_comment` per bioactivity row adds modest Parquet storage overhead that Parquet dictionary and Zstd compression fold down tightly.

### Confirmation

- `tests/unit/core/test_pubchem_analysis.py` tests unit normalization, `p_activity`, ChEMBL/BindingDB/ToxCast/PDBbind extraction (including real NCBI `RESULT_IS_ACTIVE_CONCENTRATION = TRUE`), all five target-resolution modes, and compound-annotation sibling flagging with over 95% branch coverage.
- `tests/unit/sources/test_pubchem.py` and `tests/unit/sources/test_pubchem_bulk.py` test enriched `AssaySummary` / `parse_assay_csv`, `normalize_version == 3`, `parse_bioassays_tsv`, `parse_bioactivities_tsv` (`Activity Unit`, `PMID`, `SID Group`, molar conversion), and Compound Extras parsers.
- `tests/unit/engine/test_pubchem_derivations.py` verifies `pubchem_compound_annotations`, `pubchem_bioaffinity_table`, CLI option parsing (`--chembl-aid`), and end-to-end `export_run(..., fmt="parquet")` with Croissant 1.1 and paper-kit output.
- Offline replay against our local ground-truth corpus verified `parse_bioassays_tsv` over the full NCBI `bioassays.tsv.gz` catalog and end-to-end Parquet export across real BindingDB, ChEMBL, EPA ToxCast, PDBbind, and ADMET/SBDD annotation records.

## Pros and Cons of the Options

### Split Modules, Enrich Raw BioAssays, Add Bulk Catalog Parsers, and Ship Analysis-Ready Parquet Derivations

We split schemas, analysis builders, and derivations into dedicated modules, capture all returned assay and `RESULT_*` metadata in raw tables, and provide flat `derived.pubchem_bioaffinity` and `derived.pubchem_compound_annotations` Parquet tables.

- Good, because no extra HTTP requests are needed to capture experimental descriptions, protocols, comments, or TID units.
- Good, because `lock-v1` remains completely unchanged and every analysis table carries full cryptographic provenance and row-level licensing.
- Bad, because `PubchemAdapter.normalize_version` increments to `3`.

### Fetch Assay Descriptions Lazily at Export Time

We would keep minimal raw `pubchem.bioactivities` rows and query PubChem `/description/JSON` during export.

- Good, because raw `normalize_version` would stay at `2`.
- Bad, because `provsnap export` must be strictly offline and reproducible from the local verified store ([ADR 0100](0100-diff-derive-and-export.md)).

### Add New Raw `pubchem.*` Record Sets

We would introduce `pubchem.assays`, `pubchem.substances`, and `pubchem.compound_3d` as raw adapter record sets.

- Good, because assay metadata would be normalized into its own raw table.
- Bad, because `lock-v1` defines a closed seven-table vocabulary for `pubchem`, so adding raw record sets would require a `lock-v2` specification bump.

## Open Questions and Further Research

- Should a future `lock-v2` revision add optional `pubchem.assays`, `pubchem.compound_3d`, or non-`Compound` `heading_type` selections?
  (research priority: medium)
- Should a future derivation transform auto-fetch or join `bioassays.tsv.gz` UniProt/GeneID/TaxID mappings onto version-pinned `derived.pubchem_bioaffinity` tables when both `pubchem.bioactivities` and `pubchem.bioactivity_summaries` are present?
  (research priority: medium)
- Should a future derivation transform harmonize `derived.pubchem_compound_annotations` physical units (such as converting all solubility values to `mol/L` using `molecular_weight`) into canonical SI columns?
  (research priority: medium)

## Related Decisions

- [ADR 0019](0019-unicode-without-normalization.md): cross-Python determinism and ASCII regex rules.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem fetch paths and API-versus-bulk root equality.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem bioactivity record separation and ChEMBL deduplication.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): bounded streaming parsers for bulk FTP files.
- [ADR 0095](0095-pubchem-api-adapter.md): the built-in PubChem API adapter.
- [ADR 0096](0096-pubchem-record-schemas.md): PubChem record schemas and value preservation.
- [ADR 0100](0100-diff-derive-and-export.md): deterministic derivations and licensed Parquet export.
- [ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md): expanded compound descriptors, pointer classification, and prefetch reuse.
- [ADR 0103](0103-pubchem-json-unpacking-annotation-parsers.md): JSON-unpacking, source-aware annotation parsers.

## References

1. [PUG-REST Documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
2. [PUG-View Documentation](https://pubchem.ncbi.nlm.nih.gov/docs/pug-view).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
3. [PubChem BioAssay Downloads and Bulk Extras](https://pubchem.ncbi.nlm.nih.gov/docs/downloads).
   National Center for Biotechnology Information (NCBI).
   Accessed `2026-12-09`.
4. [Papyrus: A Large-Scale Curated Dataset Aimed at Bioactivity Predictions](https://jcheminf.biomedcentral.com/articles/10.1186/s13321-022-00672-x).
   Olivier Béquignon et al., Journal of Cheminformatics 15, 3 (2023).
   Accessed `2026-12-09`.
5. [BindingDB](https://www.bindingdb.org/).
   University of California, San Diego.
   Accessed `2026-12-09`.
