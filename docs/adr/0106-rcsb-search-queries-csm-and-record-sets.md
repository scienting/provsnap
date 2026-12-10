# ADR 0106: RCSB Search API Queries, Multi-Granularity Scoping, Computed Structure Models, and Opt-in Record Sets

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We extend `docs/spec/lock-v1.md`, `src/provsnap/_core/`, the known-answer vectors, `tests/golden/fixtures/golden-v1.lock`, and the blind verifier to support RCSB Search API v2 queries (structured attribute filters, sequence/structure/chemical similarity searches, and raw JSON queries), multi-granularity `return_type` scoping (`entry`, `polymer_entity`, `assembly`, `non_polymer_entity`), Computed Structure Models (CSMs) with a unified source filter, five opt-in raw record sets (`assemblies`, `binding_affinities`, `citations`, `nonpolymer_instances`, `polymer_instances`), and five opt-in file kinds (`assembly_mmcif`, `ccd_cif`, `sf_cif`, `validation_cif`, `validation_xml`).
Because provsnap is pre-`0.1.0`, `RcsbOptions` writes out every member explicitly with its default (matching `PubchemOptions` and section 11.1 rule 4 of `docs/spec/lock-v1.md`), and enforces post-legacy wwPDB practices: mmCIF/BinaryCIF-only file kinds (never legacy `.pdb`), canonical extended PDB IDs (`pdb_xxxxxxxx`) everywhere in locks, tables, and exports, mmCIF `label_asym_id` as the primary chain/instance key, and extended 5-character+ CCD `comp_id` support.
This record amends [ADR 0059](0059-one-source-filter-for-every-source.md) to enable the unified `sources` filter on `rcsb` selections for CSM provenance licensing, and forms Batch 1 of the three-batch RCSB expansion parallel to PubChem [ADR 0102](0102-pubchem-descriptors-pointers-and-prefetch.md) through [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md).

## Context and Problem Statement

In [ADR 0093](0093-rcsb-adapter-and-read-only-post.md), we shipped the baseline `rcsb` adapter covering explicit PDB IDs, half-open `public` date windows, four raw record sets (`entries`, `polymer_entities`, `ligands`, `files`), and two file kinds (`mmcif`, `bcif`).
In [ADR 0059](0059-one-source-filter-for-every-source.md), we excluded a source filter from `rcsb` because experimental wwPDB entries are uniformly `CC0-1.0` and carry no contributor license key.
In [ADR 0101](0101-0-1-release-reconciliation-and-positioning.md), we noted that general RCSB Search API queries remained open work.

Real structure-based drug design (SBDD), protein structure and sequence machine learning, and crystallographic or cryo-EM validation workflows require four capabilities that the baseline `rcsb` selection model cannot express:

1. **Declarative and raw RCSB Search API v2 queries:** Researchers select PDB subsets by experimental method, resolution, R-free, organism taxonomy, UniProt accession, bound ligand `comp_id`, binding-affinity presence, sequence/structure/chemical similarity, or arbitrary [RCSB Search API v2](https://search.rcsb.org/index.html) JSON payloads.
2. **Non-entry return granularities:** The RCSB Search API supports `entry`, `polymer_entity`, `assembly`, and `non_polymer_entity` return types, allowing callers to target specific chains, biological assemblies, or ligand entities without pulling unrelated chains from large macromolecular complexes.
3. **Computed Structure Models (CSMs):** RCSB PDB serves [Computed Structure Models](https://www.rcsb.org/docs/general-help/computed-structure-models-and-rcsb-pdb) from AlphaFold DB (`AF_*`) and ModelArchive (`MA_*`) alongside experimental structures (`pdb_0000xxxx`), under distinct contributor licenses (`CC-BY-4.0` for AlphaFold DB, per-deposit terms for ModelArchive) rather than `CC0-1.0`.
4. **Richer opt-in structural and validation data:** SBDD and protein ML pipelines need biological assemblies, curated binding affinities (`rcsb_binding_affinity`), per-instance polymer and ligand validation metrics, citations, biological assembly coordinates, wwPDB validation reports, X-ray structure factors, and Chemical Component Dictionary (CCD) definitions.

How do we extend `lock-v1` and `src/provsnap/_core/` to represent RCSB Search API v2 queries, multi-granularity scoping, CSM identifiers and source filters, and the new opt-in record sets and file kinds while keeping `tests/golden/fixtures/golden-v1.lock` and all unchanged `rcsb` recipes byte-identical?

## Decision Drivers

- **Backward compatibility with `lock-v1`:** `tests/golden/fixtures/golden-v1.lock` and every existing `rcsb` recipe must continue to validate and hash identically without requiring `lock-v2`.
- **Frozen defaults:** Unchanged `rcsb` recipes must keep their frozen defaults (`entries`, `ligands`, `polymer_entities`; `mmcif` when `files` is selected; `results_content_type = ["experimental"]`; `return_type = "entry"`).
- **Honest tier semantics:** Search API attribute filters, similarity searches, and raw JSON queries depend on mutable upstream indexes and annotations, so locks produced from them must not overclaim `membership` tier guarantees ([ADR 0026](0026-as-of-tiers.md)).
- **Conservative licensing for CSMs:** Experimental PDB entries must remain strictly `CC0-1.0` by default, while opt-in CSM selections must expose a provenance license key and support the unified source filter ([ADR 0030](0030-license-engine.md), [ADR 0059](0059-one-source-filter-for-every-source.md)).
- **Deterministic normalization:** Recipe layout, list ordering, and file paths (`search.query_file`, `ids_file`) must never alter `content` or `snapshot_id` ([ADR 0029](0029-determinism-scope.md)).
- **Specification-first verification:** Every new rule must be specified in `docs/spec/lock-v1.md` and checked by known-answer vectors and the blind verifier in `tests/oracle/` ([ADR 0016](0016-normative-specification-and-blind-verifier.md)).

## Prior Art and Market

Structural biology clients expose RCSB Search API v2 and file downloads without cryptographic lockfiles or provenance-aware license filtering.

- **`rcsb-api` (official Python client):** The [RCSB Python API](https://github.com/rcsb/py-rcsb-api) supports attribute queries, sequence/structure/chemical similarity queries, raw Search API JSON, `results_content_type` (`experimental` and `computational`), and all RCSB return types (`entry`, `polymer_entity`, `assembly`, `non_polymer_entity`), but does not pin weekly releases, wrap queries with cutoff dates, or record canonical query digests.
- **PDBe / wwPDB archives:** The [wwPDB Versioned FTP Archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site) publishes immutable coordinate and structure-factor revisions, while [RCSB ModelServer](https://models.rcsb.org/) and `files.rcsb.org` serve BinaryCIF, biological assemblies, validation reports, and CCD definitions without unified cryptographic manifests.
- **Provsnap ChEMBL and PubChem selections:** [ADR 0036](0036-chembl-query-contract-and-sql-sandbox.md) embeds user SQL text (inline or from `sql_file`) directly into `content`, and [ADR 0058](0058-pubchem-selection-in-the-lock.md) and [ADR 0059](0059-one-source-filter-for-every-source.md) define canonical sub-table selection options and the unified `sources = { include / exclude }` filter.

| Capability | `rcsb-api` | Provsnap `rcsb` (ADR 0093) | Provsnap `rcsb` (ADR 0106) |
| --- | --- | --- | --- |
| Search API v2 queries | Attribute, similarity, raw JSON | Date window only | Attribute, similarity, raw JSON, auto-wrapped with pin cutoff |
| Return granularities | Entry, entity, assembly, nonpolymer | Entry only | Entry, polymer_entity, assembly, non_polymer_entity (scoped) |
| Computed Structure Models | Yes (`computational`) | No | Opt-in `computational` with source filter and license key |
| Raw record sets | N/A | 4 | 9 (4 defaults/existing + 5 opt-in) |
| File kinds | Manual download | 2 (`mmcif`, `bcif`) | 7 (2 existing + 5 opt-in) |
| Cryptographic lockfile | None | `lock-v1` | `lock-v1` (backward-compatible) |

## Considered Options

1. Extend `lock-v1` with backward-compatible optional fields on `RcsbOptions`, opt-in record sets and file kinds per section 13.3 rule 5, CSM IDs with a unified source filter, and Search API v2 query normalization (chosen).
2. Keep `lock-v1` `RcsbOptions` unchanged (`{"files": [...]}` only) and push all Search API discovery into an offline helper outside `provsnap lock`.
3. Bump to `lock-v2` and make all new `RcsbOptions` fields mandatory on every `rcsb` lockfile.

## Decision Outcome

We adopt Option 1.
Because provsnap has not tagged `0.1.0` ([ADR 0054](0054-no-tags-before-0-1.md)), `lock-v1` may accept approved additive extensions while keeping `tests/golden/fixtures/golden-v1.lock` and all existing locks valid.
Omitting new `RcsbOptions` members when they are unused or equal to their frozen defaults preserves exact `snapshot_id` stability for every unchanged `rcsb` recipe while giving researchers first-class, reproducible Search API v2 queries, multi-granularity scoping, and license-audited CSM support directly inside `snapshot.lock`.

### Rules

- **Expanded `rcsb` record-set vocabulary (section 13.3 rule 5):**
    - `RCSB_RECORD_SETS` grows from four to nine sorted members: `assemblies`, `binding_affinities`, `citations`, `entries`, `files`, `ligands`, `nonpolymer_instances`, `polymer_entities`, `polymer_instances`.
    - `RCSB_DEFAULT_RECORD_SETS` remains frozen at `("entries", "ligands", "polymer_entities")` (plus `"files"` when file kinds are stated).
    - The five new record sets are strictly opt-in.
- **Expanded `rcsb` file-kind vocabulary (section 13.3 rule 5):**
    - `RCSB_FILE_KINDS` grows from two to seven sorted members: `assembly_mmcif`, `bcif`, `ccd_cif`, `mmcif`, `sf_cif`, `validation_cif`, `validation_xml`.
    - `RCSB_DEFAULT_FILE_KIND` remains frozen at `"mmcif"`.
- **RCSB identifier grammar (section 11.2):**
    - Recipes strictly require 12-character extended PDB IDs (`^[Pp][Dd][Bb]_[0-9A-Za-z]{8}$`, canonicalized to ASCII lowercase `pdb_xxxxxxxx`) or Computed Structure Model IDs (`^([Aa][Ff]|[Mm][Aa])_[0-9A-Za-z_-]{4,64}$`, canonicalized to ASCII uppercase `AF_*` / `MA_*`).
    - Legacy four-character PDB codes (such as `4HHB` or `6OAV`) are rejected in recipes with `recipe.invalid_id` so every recipe is prepared for wwPDB's retirement of four-character PDB codes.
    - Upstream RCSB API responses that still emit four-character `rcsb_id` values during the wwPDB transition are normalized to `pdb_0000xxxx` at the adapter boundary (`allow_legacy=True`), and `legacy_pdb_id` is removed from `rcsb.entries` in Batch 2.
    - CSM IDs in `select.ids` are accepted only when `"computational"` is present in `results_content_type`, preventing accidental inclusion of non-`CC0-1.0` models in experimental-only recipes.
- **Explicit uniform `RcsbOptions` shape (section 9.12 and section 11.1 rule 4):**
    - Every `RcsbOptions` object in `content` writes out all seven members explicitly, matching `PubchemOptions` and ensuring defaults are always recorded in the lock:
        - `files`: sorted array of `RcsbFileKind`, non-empty iff `"files"` is in `record_sets`.
        - `return_type`: one of `"entry"`, `"polymer_entity"`, `"assembly"`, or `"non_polymer_entity"` (default `"entry"`).
        - `results_content_type`: sorted non-empty array of `"computational"` and/or `"experimental"` (default `["experimental"]`).
        - `sources`: unified `SourceFilter` (`{"exclude": [...] | null, "include": [...] | null}`) keyed on `provenance_source` (for example `"PDB"`, `"AlphaFoldDB"`, `"ModelArchive"`; default `{"exclude": null, "include": null}`).
        - `filters`: normalized structured attribute filter object (floating-point thresholds encoded as canonical RFC 8785 decimal strings to obey section 9.1's no-floats-in-lock rule), or `null` when none are stated.
        - `similarity`: sorted non-empty array of normalized similarity query objects (`kind` in `"chemical"`, `"sequence"`, `"structure"`; floating-point cutoffs encoded as canonical RFC 8785 decimal strings), or `null` when none are stated.
        - `query`: canonical RFC 8785 JSON string of a raw RCSB Search API v2 query node or payload (supplied via `search.query` or `search.query_file`), or `null` when none is stated.
    - In `RcsbOptions`, `query` is mutually exclusive with `filters` and `similarity`.
- **Post-legacy wwPDB readiness:**
    - Legacy `.pdb` coordinate files are permanently excluded from `RCSB_FILE_KINDS`; provsnap supports only mmCIF, BinaryCIF, and wwPDB validation/CCD formats that survive the 4-character PDB ID and 99,999-atom retirements.
    - Every lockfile, stored table, `_id`, and exported filename uses canonical 12-character extended PDB IDs (`pdb_xxxxxxxx`) or CSM IDs (`AF_*`, `MA_*`), never 4-character legacy codes.
    - Chain and ligand instance record sets (`rcsb.polymer_instances`, `rcsb.nonpolymer_instances`) key on mmCIF `label_asym_id` (`asym_id`) rather than `auth_asym_id`, and ligand `comp_id` validation accepts extended 5-character+ CCD codes.
- **Recipe TOML representation (`[source.select]` and `[source.select.search]`):**
    - `[source.select]` for `rcsb` adds optional `results_content_type`, `sources` (amending [ADR 0059](0059-one-source-filter-for-every-source.md)), and `[source.select.search]`.
    - `[source.select.search]` holds optional `return_type`, `filters`, `similarity`, `query` (inline JSON string), and `query_file` (relative path validated by `recipe_path_problem`, listed by `recipe_files`).
    - `search.query` and `search.query_file` are mutually exclusive, and either is mutually exclusive with `search.filters` and `search.similarity`.
    - `search` may compose with `ids`/`ids_file` (intersection) and with `public` date `window`.
- **Pin cutoff auto-wrapping, tier, and matched-entity scoping:**
    - Every Search API v2 query (structured, similarity, or raw JSON) is automatically wrapped by the adapter in an outer `AND` group enforcing `rcsb_accession_info.initial_release_date <= cutoff` (plus the `public` window bounds when present).
    - When a selection includes `[source.select.search]` (any structured filter, similarity clause, or raw JSON query), its `rcsb.*` record sets carry `tier = "forward"`.
      Pure `ids` and/or `window` selections keep `tier = "membership"`.
    - When `return_type` is `"polymer_entity"`, `"assembly"`, or `"non_polymer_entity"`, child record sets (`polymer_entities` / `polymer_instances`, `assemblies` / `assembly_mmcif`, or `ligands` / `nonpolymer_instances`) are scoped to the matched upstream identifiers, while parent `rcsb.entries` rows are retained for every matched entry to preserve `entry_id` foreign-key integrity.

### Consequences

- Good: Researchers can write declarative or raw RCSB Search API v2 recipes, target specific chains or biological assemblies, and opt into CSMs with audited license filtering inside a single reproducible `snapshot.lock`.
- Good: Every `RcsbOptions` default is written out explicitly in `content` (matching `PubchemOptions` and section 11.1 rule 4), with no special-case omitted keys.
- Bad: `docs/spec/lock-v1.md`, `docs/spec/lock-v1.schema.json`, `docs/spec/lock-v1-vectors.json`, `tests/golden/fixtures/golden-v1.lock`, and `tests/oracle/` must all be updated together before `0.1.0` to keep the blind verifier in lockstep.
- Risk: A raw Search API JSON query could reference an upstream attribute name that RCSB later deprecates or renames.
  Strict response parsing in Batch 2 ([ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md)) and Search API HTTP error handling will surface upstream query failures immediately as `UpstreamError` instead of producing silent empty snapshots.

### Confirmation

- `tests/unit/core/test_ids.py` checks experimental PDB and CSM ID canonicalization and rejection of malformed tokens.
- `tests/unit/core/test_selection.py` and `tests/unit/core/test_recipe.py` check `RcsbOptions`, `RcsbSelect`, `rcsb_selection`, `[source.select.search]` normalization, CSM opt-in gating, source filter normalization, and default omission.
- `tests/golden/test_golden_lock.py` verifies `tests/golden/fixtures/golden-v1.lock` continues to pass unchanged.
- `tests/oracle/` and `docs/spec/lock-v1-vectors.json` verify accepted and rejected `rcsb` vectors independently of `src/provsnap/`.
- `pixi run check`, `pixi run cov`, and `pixi run docs` confirm schema sync, type checking, >=95% core branch coverage, and warning-free docs.

## Pros and Cons of the Options

### Extend `lock-v1` with Backward-Compatible Optional `RcsbOptions`, Opt-in Record Sets/File Kinds, and CSM Source Filters

We add optional fields to `RcsbOptions` (omitted when unused/at defaults), grow the closed `rcsb` record-set and file-kind vocabularies per section 13.3 rule 5, extend `rcsb` IDs for CSMs, and enable the unified source filter on `rcsb`.

- Good, because it preserves `golden-v1.lock` and all existing `snapshot_id` digests without needing `lock-v2`.
- Good, because Search API queries, return types, and CSM provenance become first-class, hash-pinned members of `content`.
- Bad, because it requires synchronized updates to `docs/spec/lock-v1.md`, `lock-v1.schema.json`, `lock-v1-vectors.json`, and `tests/oracle/`.

### Offline Search Discovery Helper Only

We would keep `RcsbOptions` limited to `{"files": [...]}` and provide a separate CLI or Python helper to run Search API queries and emit an `ids_file`.

- Good, because `lock-v1.md` and `tests/oracle/` would need no `RcsbOptions` changes.
- Bad, because the query intent, similarity parameters, and `return_type` scoping would live outside `snapshot.lock` and could not be audited or re-run from the lock alone.

### Bump to `lock-v2` with Mandatory `RcsbOptions` Fields

We would introduce `lock_version = 2` and require every `rcsb` lockfile to spell out all new `RcsbOptions` keys.

- Good, because every `rcsb` lockfile would have one uniform key set with no omitted defaults.
- Bad, because bumping `lock_version` before `0.1.0` adds permanent dual-version reader maintenance unnecessarily when additive optional fields preserve full `lock-v1` compatibility.

## Open Questions and Further Research

- Whether `rcsb` should later support `mol_definition` (CCD-only) or `polymer_entity_instance` Search API return types beyond `entry`, `polymer_entity`, `assembly`, and `non_polymer_entity` (research priority: low).
- Whether additional CSM repositories beyond AlphaFold DB (`AF_*`) and ModelArchive (`MA_*`) will be onboarded by RCSB PDB and require additional ID prefixes in section 11.2 (research priority: low).

## Related Decisions

- [ADR 0016](0016-normative-specification-and-blind-verifier.md): normative specification, known-answer vectors, and blind verifier governance.
- [ADR 0024](0024-selection-recorded-in-the-lock.md): canonical selection recording in `content`.
- [ADR 0026](0026-as-of-tiers.md): `membership` vs `forward` tier semantics.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): lock versioning and section 13.3 vocabulary growth.
- [ADR 0059](0059-one-source-filter-for-every-source.md): unified `sources` filter shape, amended here to cover `rcsb` CSM provenance.
- [ADR 0093](0093-rcsb-adapter-and-read-only-post.md): baseline built-in `rcsb` adapter.

## References

1. [RCSB PDB Search API Documentation](https://search.rcsb.org/index.html).
   RCSB PDB.
   Accessed `2026-12-09`.
2. [Computed Structure Models and RCSB PDB](https://www.rcsb.org/docs/general-help/computed-structure-models-and-rcsb-pdb).
   RCSB PDB.
   Accessed `2026-12-09`.
3. [wwPDB Versioned FTP Site](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site).
   Worldwide Protein Data Bank.
   Accessed `2026-12-09`.
4. [`rcsb-api` Repository](https://github.com/rcsb/py-rcsb-api).
   RCSB PDB.
   Accessed `2026-12-09`.
