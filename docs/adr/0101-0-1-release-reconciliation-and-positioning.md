# ADR 0101: Release 0.1 Reconciliation, Open-Core Positioning, and Provisional Adapter Extensions

## Status

Accepted.

## Date

2026-12-08.

## Decision in Brief

We reconcile the final 0.1 release surface against earlier design records by shipping the full 0.1 feature set (`licenses`, upstream-rebuilding `sync`, PubChem bulk summaries and parsing derivations, `export --paper-kit`, `mlcroissant` validation, and approved `lock-v1` with subset `--record-set` derivations).
We also broaden positioning to biomedical and scientific data under a free Apache-2.0 zero-host core, and relax the provisional adapter protocol (`hosts = ()` and `window`/`options` selection rules) ahead of 0.2 stabilization.
We also supersede the `Snapshot` return type and `bundle=` keyword name from [ADR 0011](0011-public-api-shape.md) in favor of the shipped `LockResult`, `SyncResult`, and `from_bundle=` names, while keeping store layout version 1 free of a partial-tables namespace.

## Context and Problem Statement

Between [ADR 0004](0004-scope-of-0-1.md) and [ADR 0100](0100-diff-derive-and-export.md), provsnap evolved from an initial biomedical lockfile design into a working implementation with four built-in adapters (`rcsb`, `pubchem`, `chembl`, `huggingface`), portable bundles, deterministic derivations, and Croissant 1.1 export.
Before tagging release 0.1 and freezing `lock-v1`, an audit identified five concrete gaps between earlier records and the release candidate:

1. [ADR 0011](0011-public-api-shape.md) still described a `Snapshot` return type and `sync(..., bundle=...)`, whereas the implemented Python API ([ADR 0090](0090-command-line-interface-and-python-api.md), [ADR 0098](0098-bundle-format-and-sync.md)) uses `LockResult`, `SyncResult`, and `from_bundle=`.
2. [ADR 0084](0084-adapter-protocol-and-contract-suite.md) required every adapter to declare at least one HTTPS host and limited `SelectionRule` to `ids`, `ids_file`, and `record_sets`, which prevented local-vault, database, and warehouse adapters from implementing the protocol without workarounds.
3. Several items promised in [ADR 0004](0004-scope-of-0-1.md), [ADR 0026](0026-as-of-tiers.md), [ADR 0035](0035-pubchem-fetch-paths.md), and [ADR 0057](0057-pubchem-bioactivities.md) remained unfinished.
   These included standalone `provsnap licenses`, upstream-rebuilding `provsnap sync`, PubChem bulk `bioactivity_summaries` and derivations, publication-kit export, offline `mlcroissant` validation, and final approval of `docs/spec/lock-v1.md` alongside a permanent golden v1 lockfile ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
4. `docs/spec/lock-v1.md` required derived `provsnap.window` and `provsnap.license_filter` locks to carry every record set of the parent even when the caller requested `--record-set`, contradicting [ADR 0100](0100-diff-derive-and-export.md) and the implementation.
5. Package metadata and documentation described provsnap narrowly as a tool for "public biomedical data".
   In practice, the lockfile format and adapter protocol apply to biomedical and scientific data broadly, while the zero-host Apache-2.0 core remains strictly separate from any future commercial companion tooling.

How should we reconcile these discrepancies before freezing `lock-v1` and cutting release 0.1?

## Decision Drivers

- Keep `lock-v1` frozen and self-consistent at 0.1 so third-party verifiers and permanent golden locks never face a breaking v1 revision.
- Preserve the zero-host, Apache-2.0 open core ([ADR 0003](0003-provsnap-hosts-nothing.md), [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md)) with zero telemetry, zero required cloud accounts, and clean separation from future commercial companions.
- Avoid freezing unnecessary restrictions in the adapter protocol before external and private-vault adapters arrive in 0.2.
- Keep the local store layout version 1 simple and verifiable without introducing unhashed partial-table namespaces.
- Make academic adoption frictionless through one-command citation export, validated Croissant 1.1 metadata, and runnable starter recipes.

## Prior Art and Market

Data-versioning tools such as [DVC](https://dvc.org/doc) and [lakeFS](https://docs.lakefs.io/) center on hosted object storage or central servers, while [Croissant 1.1](https://docs.mlcommons.org/croissant/docs/croissant-spec.html) defines machine-readable dataset metadata validated by the [MLCommons `mlcroissant` reference library](https://github.com/mlcommons/croissant).
Academic venues and funders increasingly require explicit Data Availability Statements, BibTeX dataset citations, and reproducible data digests alongside code.
Open-core developer infrastructure tools routinely keep the core specification, CLI, and local engine permissive (Apache-2.0) while packaging enterprise connectors or compliance services in separate distributions.

## Considered Options

1. Reconcile and complete the 0.1 surface now, approve `lock-v1`, relax the provisional adapter protocol, and broaden positioning (chosen).
2. Defer `licenses`, upstream-rebuilding `sync`, PubChem bulk summaries, and `lock-v1` approval until 0.2 and ship 0.1 with an unapproved draft spec.
3. Add a `partial_tables/` store namespace so partial bundles can be read directly by `read_table` without a prior `derive` step.

## Decision Outcome

We choose Option 1: reconcile and complete the 0.1 surface before tagging 0.1, freeze `lock-v1` as Final (Approved), keep `provsnap.sources` and `provsnap.testing` provisional until 0.2 with relaxed host and selection rules, and position provsnap as an Apache-2.0 zero-host core for biomedical and scientific data.
Option 2 would ship 0.1 with a draft lockfile specification and mismatched CLI/API promises.
Option 3 would complicate store layout version 1 and blur the guarantee that every table in the store matches its full lockfile Merkle root, whereas `provsnap derive --transform license_filter` already produces a clean, complete derived lockfile and bundle for offline `read_table`.

### Rules

- `provsnap` is positioned as a free, Apache-2.0, zero-host core for biomedical and scientific data.
  Any future enterprise or commercial companion tooling (such as private-vault adapters, salted commitments, or compliance hosting) lives in separate packages and never weakens the open core.
- The public Python API supersedes `Snapshot` and `bundle=` from [ADR 0011](0011-public-api-shape.md) with `LockResult`, `SyncResult`, `LicenseReport`, and `sync(..., from_bundle=...)`, and adds `licenses` / `provsnap.aio.licenses` and `export(..., paper_kit=False)`.
- `provsnap sync LOCK` without `--from` verifies the local store and rebuilds missing source record sets from upstream according to the outcome table of [ADR 0026](0026-as-of-tiers.md) (exit 4 on `exact` mismatch or local corruption, exit 5 on `membership`/`dated`/`forward` drift, exit 6 on upstream failure).
- `provsnap.sources` and `provsnap.testing` remain explicitly provisional until 0.2; `Adapter.hosts` may be empty (`()`) when `ceilings.max_requests` is empty, and `SelectionRule` permits `"window"` and `"options"` alongside `"ids"`, `"ids_file"`, and `"record_sets"`.
- `docs/spec/lock-v1.md` is Final (Approved) with zero open items in section 15, permits nonempty subset `--record-set` derivations for `provsnap.window` and `provsnap.license_filter`, and is backed by the permanent `tests/golden/fixtures/golden-v1.lock` artifact ([ADR 0028](0028-lock-versioning-and-strict-reading.md)).
- PubChem bulk `pubchem.bioactivity_summaries`, bounded SDF/`CID-Date.gz` parsers, NCBI `.md5` verification, and the built-in `pubchem_parse_annotations`, `pubchem_merge_compounds`, and `chembl_pubchem_dedup` derivations ship in 0.1; RCSB Search API queries, ChEMBL query sequence record sets, and PubChem assay selection by target wait for 0.2.
- Store layout version 1 has no `partial_tables/` namespace; callers who need offline `read_table` on a redistributable subset run `provsnap derive --transform license_filter` before `provsnap bundle`.
- `provsnap export --paper-kit` emits deterministic `references.bib` and `data_availability.md`, and `pixi run check` validates exported Croissant 1.1 files offline with `mlcroissant`.
- Outside pull requests remain closed in `CONTRIBUTING.md` during 0.1.

### Consequences

- Good: release 0.1 ships with a frozen, approved `lock-v1` specification, a permanent golden v1 lockfile, real `mlcroissant` validation, and zero contradictions across ADRs, docs, CLI, and Python API.
- Good: external and private-vault adapter authors can target `provsnap.sources` without needing fake HTTPS hosts or nonstandard option bypasses.
- Good: researchers get one-command BibTeX and Data Availability output alongside verified Parquet/CSV and Croissant 1.1 exports.
- Bad: maintaining `croissant-test` in `pixi run check` adds a fourth test gate environment alongside `py312` through `py315` and `py312-min`.
- Neutral: `provsnap.sources` and `provsnap.testing` stay provisional for one more minor release so 0.2 can incorporate feedback from real third-party adapters before freezing the protocol.
- Risk: `mlcroissant` or `rdflib` upstream changes could alter validation warnings in the `croissant` environment; pinning `mlcroissant>=1.1.1,<1.2` and testing offline catches any regression immediately in `pixi run check`.

### Confirmation

- `tests/unit/core/test_adapters.py`, `tests/unit/core/test_recipe_declared.py`, and `tests/contract/test_adapter_suite.py` check empty `hosts = ()` and `window`/`options` selection rules.
- `tests/unit/engine/test_licenses.py`, `tests/contract/test_public_api.py`, and `tests/contract/test_cli_contract.py` check `provsnap licenses` and the reconciled public API names.
- `tests/unit/engine/test_sync_upstream.py` checks every outcome of upstream-rebuilding `provsnap sync`.
- `tests/unit/sources/test_pubchem_bulk.py`, `tests/unit/core/test_pubchem_parsers.py`, and `tests/unit/engine/test_pubchem_derivations.py` check M4b bulk parsers, cross-path equality, and PubChem derivations.
- `tests/unit/core/test_paper_kit.py` and `tests/croissant/test_mlcroissant_validation.py` (`pixi run croissant-test`) check `--paper-kit` and real `mlcroissant` validation.
- `tests/golden/test_golden_ids.py` checks `tests/golden/fixtures/golden-v1.lock` against both `provsnap._core.reader.read_lock` and the independent oracle.

## Pros and Cons of the Options

### Reconcile and Complete the 0.1 Surface Now

Close every specification, API, and feature gap before tagging 0.1, freeze `lock-v1`, and keep the adapter protocol provisional until 0.2.

- Good, because `lock-v1` is approved and verified against a permanent golden lockfile before any user commits locks to a paper or repository.
- Good, because every documented 0.1 command works end to end without stub errors or contradictory specs.
- Bad, because it adds modest pre-0.1 implementation and verification work across engine, PubChem bulk, and export modules.

### Defer Gaps Until 0.2 and Ship with a Draft Spec

Release 0.1 earlier while leaving `lock-v1` as Draft, `sync` bundle-only, and `licenses` unimplemented.

- Good, because it reduces pre-0.1 engineering time.
- Bad, because users cannot trust lockfile stability under an unapproved draft spec, and advertised commands fail with stubs.
- Bad, because relaxing `hosts` later would require breaking early adapter assumptions.

### Add a Partial-Tables Namespace to Store Layout Version 1

Store license-filtered partial tables alongside verified full tables so `read_table` works directly on partial bundles.

- Good, because a recipient of a partial bundle could call `read_table` without deriving a new lock first.
- Bad, because it weakens the invariant that every stored table matches the lockfile's full Merkle root and complicates store layout version 1 and catalog rebuilds.
- Neutral, because `provsnap derive --transform license_filter` already solves the redistributable-subset workflow with a complete, independently verifiable lockfile.

## Open Questions and Further Research

- When stabilizing `provsnap.sources` in 0.2, should database and warehouse adapters share a helper class for read-only connection sandboxing and query-text pinning?
  (research priority: medium)
- Which 0.2 selection extensions (RCSB Search API queries, ChEMBL query sequence record sets, PubChem assay selection by target) require lock version 2 versus additive optional fields?
  (research priority: medium)

## Related Decisions

- [ADR 0003](0003-provsnap-hosts-nothing.md): keeps the core zero-host and free of central infrastructure.
- [ADR 0004](0004-scope-of-0-1.md): defines the initial 0.1 scope that this record reconciles.
- [ADR 0005](0005-apache-original-code-no-gpl-in-runtime.md): fixes the Apache-2.0 open-core license.
- [ADR 0011](0011-public-api-shape.md): partially superseded by this record for `Snapshot` and `bundle=`.
- [ADR 0026](0026-as-of-tiers.md): defines the sync drift and integrity outcome table implemented here.
- [ADR 0028](0028-lock-versioning-and-strict-reading.md): requires the permanent golden v1 lockfile committed here.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): defines the adapter protocol kept provisional until 0.2.
- [ADR 0035](0035-pubchem-fetch-paths.md): defines the PubChem bulk path and cross-path root equality implemented here.
- [ADR 0057](0057-pubchem-bioactivities.md): defines `pubchem.bioactivity_summaries` implemented here.
- [ADR 0069](0069-m4-split-into-api-and-bulk-milestones.md): defines the M4b bulk parsers completed here.
- [ADR 0084](0084-adapter-protocol-and-contract-suite.md): relaxed here to allow `hosts = ()` and `window`/`options` selection rules.
- [ADR 0090](0090-command-line-interface-and-python-api.md): extended here with `provsnap licenses` and `export --paper-kit`.
- [ADR 0098](0098-bundle-format-and-sync.md): extended here with upstream-rebuilding `sync` and clarified for partial-bundle derivation.
- [ADR 0100](0100-diff-derive-and-export.md): extended here with PubChem derivations, `--paper-kit`, and `mlcroissant` validation.

## References

1. [MLCommons Croissant 1.1 Specification](https://docs.mlcommons.org/croissant/docs/croissant-spec.html).
   MLCommons Croissant Working Group, version 1.1.
   Accessed `2026-12-08`.
2. [MLCommons `mlcroissant` Reference Library](https://github.com/mlcommons/croissant).
   MLCommons, version 1.1.1.
   Accessed `2026-12-08`.
3. [DVC Documentation](https://dvc.org/doc).
   Iterative.
   Accessed `2026-12-08`.
4. [lakeFS Documentation](https://docs.lakefs.io/).
   Treeverse.
   Accessed `2026-12-08`.
