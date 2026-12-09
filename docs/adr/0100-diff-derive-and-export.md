# ADR 0100: Snapshot Diffing, Deterministic Derivations, and Licensed Export

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add three snapshot operations that complete the local data lifecycle without modifying any existing lock: `provsnap diff`, `provsnap derive`, and `provsnap export`.
`provsnap diff` compares two locks strictly from their digests without touching the local store, and performs verified record-level index comparison through `ParquetTableStore` when `--records` is passed.
`provsnap derive` executes the two deterministic version 1 built-in transforms of lock version 1 (`provsnap.license_filter` and `provsnap.window`), preserving parent schemas and per-record licenses, storing the new sorted Parquet tables, and writing a strictly validated derived lockfile with `content.parents`.
`provsnap export` verifies a lock against the store, applies the conservative per-record license export gate, writes Parquet or CSV files with `snapshot.lock`, `ATTRIBUTION.md`, and canonical MLCommons Croissant 1.1 JSON-LD metadata (`croissant.json`).
We chose this design so that every downstream comparison, filtered derivative, and published dataset stays end-to-end verifiable under [ADR 0026](0026-as-of-tiers.md), [ADR 0027](0027-derivation-records.md), [ADR 0030](0030-license-engine.md), and [ADR 0038](0038-bundle-verification.md).

## Context and Problem Statement

Earlier milestones established strict lockfiles, content-addressed Parquet tables, verified local reading, and portable bundles.
Three workflows remained unimplemented at the engine, public API, and command-line layers:

1. Comparing two lockfiles to see whether content, schemas, data roots, license roots, or individual records changed ([ADR 0026](0026-as-of-tiers.md)).
2. Producing a new lockfile derived deterministically from an existing verified snapshot by filtering on licenses or public dates ([ADR 0027](0027-derivation-records.md)).
3. Exporting verified, license-screened tables into standard Parquet or CSV files alongside attribution notices and MLCommons Croissant 1.1 metadata for benchmark publication and downstream training pipelines ([ADR 0004](0004-scope-of-0-1.md), [ADR 0030](0030-license-engine.md)).

The pure core already defines record-set diffing (`provsnap._core.diffing`), derivation record models (`provsnap._core.derivation`), date-window semantics (`provsnap._core.dates`), and the per-record export gate (`provsnap._core.bundles`).
We need an explicit decision fixing the engine contracts, Croissant 1.1 mapping, public Python API signatures, and CLI flags for `diff`, `derive`, and `export`.

## Decision Drivers

- Comparing two bare locks must never require or create a local store.
- Record-level diffing must verify both stored tables through the single safe Parquet read mode ([ADR 0086](0086-record-set-tables.md)) and never import `pyarrow.parquet` outside `provsnap._store.tables`.
- Derivations must never mutate a parent lock, must preserve exact parent schemas and per-record licenses, and must produce deterministic `snapshot_id` values that pass both `read_lock` and the independent verifier.
- Exports must enforce the same conservative license export gate as bundles: unverified, forbidden, or unknown-redistribution rows never travel, and noncommercial rows travel only on explicit opt-in.
- Croissant 1.1 metadata generation must live in the pure core with zero disk, network, or clock access and canonical JSON serialization.
- Importing `provsnap` and `provsnap.aio` must stay free of `pyarrow`, `typer`, and the engine via lazy PEP 562 loading ([ADR 0090](0090-command-line-interface-and-python-api.md)).

## Prior Art and Market

[ADR 0026](0026-as-of-tiers.md), [ADR 0027](0027-derivation-records.md), and [ADR 0030](0030-license-engine.md) surveyed DVC, Snakemake, Nextflow, RO-Crate, W3C PROV, and MLCommons Croissant 1.1.
Croissant 1.1 defines `sc:Dataset` with `conformsTo: "http://mlcommons.org/croissant/1.1"`, `cr:FileObject` entries carrying `contentUrl`, `encodingFormat`, `sha256`, and `contentSize`, `cr:RecordSet` and `cr:Field` schema mappings, dataset-level SPDX `license` URLs, and W3C `prov:wasDerivedFrom` links for derived datasets ([Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html)).

| Operation | Inputs | Store Access | Outputs |
| --- | --- | --- | --- |
| `diff` (bare) | Two lockfiles | None | `DiffReport` (IDs, added/removed/changed/unchanged record sets) |
| `diff --records` | Two lockfiles | Read-only verified tables | `DiffReport` with added, removed, changed, and license-changed `_id` lists |
| `derive` | Parent lockfile + transform parameters | Read-write run store | Derived Parquet tables, catalog rows, snapshot, and derived lockfile |
| `export` | Lockfile + output directory | Read-only verified tables | Parquet or CSV files, `snapshot.lock`, `ATTRIBUTION.md`, and `croissant.json` |

## Considered Options

1. Dedicated pure Croissant 1.1 builder plus three focused engine modules (`diffing`, `deriving`, `exporting`) sharing `ParquetTableStore` and `export_decision`, exposed lazily on `provsnap`, `provsnap.aio`, and the CLI (chosen).
2. Generating Croissant metadata via `mlcroissant` at runtime inside the engine.
3. Implementing `derive` as an in-place filter flag on `export` without writing a derived lockfile.

## Decision Outcome

We chose Option 1.
Building Croissant 1.1 JSON-LD directly in the pure core keeps runtime dependencies minimal, guarantees canonical JSON output, and allows 100% branch-coverage unit testing without filesystem state.
Keeping `derive` as a first-class lock-producing operation preserves the end-to-end hashed lineage chain required by [ADR 0027](0027-derivation-records.md).

### Rules

- **Pure Croissant 1.1 builder (`provsnap._core.croissant`):**

    - `build_croissant(lock, exported_files, *, distribution_format)` builds a pure JSON-LD dictionary with `@context` (including `sc`, `cr`, `dct`, and `prov`), `@type: "sc:Dataset"`, `conformsTo: "http://mlcommons.org/croissant/1.1"`, `name`, `version`, `identifier` (`lock.snapshot_id`), `isLiveDataset: false`, and `description` carrying the legal disclaimer of [ADR 0030](0030-license-engine.md).
      It includes sorted distinct SPDX license URLs or `LicenseRef-` identifiers, `cr:FileObject` distribution entries (`contentUrl`, `encodingFormat`, 64-hex `sha256`, and `contentSize`), and `cr:RecordSet` entries mapping every declared schema field (`bool`, `int`, `float64`, `string`, `date32`, and `list<T>` with `repeated: true`).
    - When `lock.content.parents` is nonempty, `prov:wasDerivedFrom` lists the parent snapshot IDs in order.
    - `croissant_to_bytes` serializes the document with `canonical_json` plus a trailing linefeed.

- **Diffing (`provsnap._engine.diffing`):**

    - `diff_run(lock_a, lock_b, *, records=False, environ)` reads both locks strictly through `read_lock`.
    - When `records=False`, it never opens or touches the store and classifies `snapshot_id`, `licensing_id`, and added, removed, changed, and unchanged record sets with per-record-set `records_a`, `records_b`, `root_changed`, `license_root_changed`, and `schema_changed`.
    - When `records=True`, it opens the store read-only (`open_read`), loads and cryptographically verifies both tables of each shared record set through `ParquetTableStore`, and runs `provsnap._core.diffing.diff_snapshots` to produce exact sorted `added`, `removed`, `changed`, and `license_changed` `_id` tuples.

- **Deterministic derivations (`provsnap._engine.deriving`):**

    - `derive_run(parent_lock, *, transform, output, record_set=None, params, environ)` strictly reads `parent_lock`, opens the store (`open_run`), verifies each selected parent record-set table through `ParquetTableStore`, and applies one of two exact version 1 transforms:

        - `license_filter` (lock transform ID `provsnap.license_filter`, version 1, `recompute: "exact"`): accepts either `allowed_licenses` (nonempty license IDs) or `mode` (`"commercial"` for licenses with `redistribution="allowed"` and `commercial_use="allowed"`, or `"academic"` for licenses with `redistribution="allowed"`, resolved against the shipped license registry).
          It records sorted `derived_from` references of kinds `license_map` (parent license root) and `record_set` (parent data root) and `excluded: null`.
        - `date_window` (lock transform ID `provsnap.window`, version 1, `recompute: "exact"`): accepts `since` and `before` validated via `dates.parse_window`, keeps rows whose `dates.window_outcome(dates.public_interval(_public_on, Precision(_public_precision)), window)` is `Outcome.PASS`, records `excluded` counts (`imprecise`, `undated`), and records a `derived_from` reference of kind `record_set` (parent data root).

    - Remaining rows keep their exact parent schema, `_license`, `_license_rule`, and `_record_sha256` values, and `licensing.registry` equals the parent lock's registry reference.
    - Filtered tables are written through `ParquetTableStore.open_table`, registered in the catalog, assembled into a derived lockfile (`content.parents = [parent.snapshot_id]`, `content.sources = []`, `content.artifacts = []`, `inputs = "listed"`, tier inherited via `weakest_tier`), verified by `read_lock`, stored via `write_snapshot`, and written atomically to `output`.

- **Licensed export (`provsnap._engine.exporting`):**

    - `export_run(lock, output_dir, *, fmt="parquet", allow_noncommercial=False, croissant=True, environ)` verifies the lock and every record-set table in `open_read`, applies `export_decision` to every row, and writes one file per record set (`<record_set>.parquet` through `write_table_bytes` or `<record_set>.csv` deterministically formatted with UTF-8 CSV), `snapshot.lock`, `ATTRIBUTION.md`, and `croissant.json` when `croissant=True`.
    - Unverified, conflict, forbidden-redistribution, and unknown-redistribution rows are always omitted and recorded in `ExportResult.omissions`; noncommercial rows travel only when `allow_noncommercial=True`.

- **Public API and CLI:**

    - `provsnap` lazily exports `diff`, `derive`, `export`, `DiffReport`, and `ExportResult`; `provsnap.aio` lazily exports `diff`, `derive`, and `export`.
    - The CLI registers `provsnap diff`, `provsnap derive`, and `provsnap export` with text and `--json` output through the single escaping printer ([ADR 0090](0090-command-line-interface-and-python-api.md)).

### Consequences

- Good: Two bare locks compare without a store, while `--records` provides verified per-record audit trails.
- Good: Rerunning `derive` on the same verified parent snapshot and parameters yields the exact same `snapshot_id`, and derived locks pass `verify`, `read_table`, `bundle`, `storecheck`, `tablecheck`, and the independent lock verifier.
- Good: Every export enforces the conservative license gate, produces a human-readable `ATTRIBUTION.md` with the legal disclaimer, and emits canonical Croissant 1.1 JSON-LD metadata carrying `prov:wasDerivedFrom` for derived datasets.
- Bad: CSV export flattens nested `list<...>` columns as canonical JSON strings inside CSV cells, so consumers needing typed list columns should choose Parquet.
- Neutral: `export` writes a zero-row file with headers or schema when all rows of a record set are gated, keeping `croissant.json` distribution entries uniform without leaking gated data.

### Confirmation

- `tests/unit/core/test_croissant.py` checks 100% of branches in `src/provsnap/_core/croissant.py`, covering all schema types, repeated lists, SPDX and `LicenseRef-` licenses, Parquet, CSV, derived `prov:wasDerivedFrom` links, canonical JSON serialization, and input validation.
- `tests/unit/engine/test_diff_derive_export.py` checks bare and record-level diffs, `license_filter` and `date_window` derivations, determinism, and round-trip checks through `verify`, `read_table`, `bundle`, `storecheck`, `tablecheck`, and the oracle lock reader.
  It also checks Parquet and CSV exports with license gating and Croissant metadata, CLI text and `--json` flows, and `asyncio` and `trio` calls.
- `tests/unit/test_package.py`, `tests/contract/test_public_api.py`, `tests/contract/test_cli_contract.py`, and the purity, layering, and Parquet guards check the public surface and architectural invariants.

## Pros and Cons of the Options

### Pure Core Croissant Builder and Focused Engine Modules

Build Croissant 1.1 JSON-LD purely in `provsnap._core.croissant` and keep `diff`, `derive`, and `export` in separate engine modules over `ParquetTableStore`.

- Good, because no runtime dependency on `mlcroissant` is needed for exports.
- Good, because all Parquet reading and writing stays confined to `provsnap._store.tables`.
- Good, because each operation has a clear responsibility and small surface.
- Bad, because Croissant 1.1 schema mappings must be maintained in our core module when Croissant evolves.

### Runtime `mlcroissant` Generation Inside the Engine

Import `mlcroissant` directly when building `croissant.json`.

- Good, because `mlcroissant` validates its own object graph directly.
- Bad, because `mlcroissant` is an optional extra with a large dependency closure that violates our core dependency constraints ([ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)).

### Filtering Only During Export Without Derived Lockfiles

Apply license and date filters as flags on `provsnap export` instead of shipping `provsnap derive`.

- Good, because fewer commands exist.
- Bad, because filtered datasets would have no `snapshot_id` of their own and no hashed provenance chain back to their parent snapshot ([ADR 0027](0027-derivation-records.md)).

## Open Questions and Further Research

- Should future milestones add multi-parent merge and split transforms (such as scaffold or cluster splits) that declare `recompute: "pinned"` alongside external tool versions?
  (research priority: medium)
- Should `croissant.json` also emit `cr:references` edges from `ref_to` schema attributes once multi-table foreign-key schemas ship across adapters?
  (research priority: low)

## Related Decisions

- [ADR 0004](0004-scope-of-0-1.md): scope of version 0.1 including Croissant export and core commands.
- [ADR 0021](0021-schema-hash.md): canonical schema descriptions and roles mapped into Croissant fields.
- [ADR 0025](0025-date-window-semantics.md): half-open date windows and precision intervals used by `date_window`.
- [ADR 0026](0026-as-of-tiers.md): diff contracts and tier inheritance.
- [ADR 0027](0027-derivation-records.md): derivation record structure, typed references, and exact built-in transforms.
- [ADR 0030](0030-license-engine.md): license facts, export gate, and legal disclaimer.
- [ADR 0038](0038-bundle-verification.md): export gate parity between bundles and exports.
- [ADR 0086](0086-record-set-tables.md): single safe Parquet read mode and sorted table format.
- [ADR 0090](0090-command-line-interface-and-python-api.md): lazy PEP 562 API exports and escaping CLI printer.

## References

1. [Croissant Format Specification, Version 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec-1.1.html).
   MLCommons, January 29, 2026.
   Accessed 2026-12-08.
2. [PROV-O: The PROV Ontology](https://www.w3.org/TR/prov-o/).
   W3C Recommendation, April 30, 2013.
   Accessed 2026-12-08.
3. [SPDX License List](https://spdx.org/licenses/).
   The Linux Foundation, SPDX project.
   Accessed 2026-12-08.
