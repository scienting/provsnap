# ADR 0095: The PubChem API Adapter

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add the built-in `pubchem` adapter in `src/provsnap/sources/pubchem/` for the three API selection parts defined in `lock-v1`: whole headings, named compounds, and version-pinned BioAssays.
We upgrade `LicenseTagger` to evaluate per-record key columns so multi-source PubChem record sets receive exact DSN-keyed licenses from `licenses/registry.toml`.
We extend `Plan` and `account_requested` with optional `PubchemAccounting` so the engine and contract suite account for named compounds, linked compounds, and pinned assays uniformly.
We leave PubChem bulk FTP downloads (`bioactivity_summaries` and compound SDF chunks) to the follow-up M4b milestone.

## Context and Problem Statement

[ADR 0035](0035-pubchem-fetch-paths.md) and [ADR 0057](0057-pubchem-bioactivities.md) establish PubChem's API fetch strategy, politeness rules, and version-pinning rules.
The pure core (`_core/pubchem.py`, `_core/recipe.py`, and `_core/selection.py`) already implements PubChem recipe normalization, heading validation, DSN resolution, annotation deduplication, and three-part accounting.
The engine needs three additions to run a built-in `pubchem` adapter end to end:

- Per-record license tagging over key columns such as `source_dsn` in `_engine/tagging.py`.
- Loading `annotation_labels` from the shipped registry and fetching `sourcetable/all/CSV` when a recipe states PubChem source filters before `normalize_recipe` resolves display names to immutable DSNs.
- Passing `PubchemAccounting` from `Plan.parts` through `account_requested` into `select_value`.

## Decision Outcome

We implement `PubchemAdapter` under `src/provsnap/sources/pubchem/` and register `"pubchem"` in `BUILT_IN_ADAPTERS`.

### Politeness and Ceilings

`PubchemAdapter` declares one host, `https://pubchem.ncbi.nlm.nih.gov`, bound to the existing `PUBCHEM` policy in `_net/policy.py` (4 requests per second default, hard cap 5, 4 connections, `X-Throttling-Control` feedback, and the off-hours advisory note above 100 planned requests).
Default ceilings are 500 requests to `https://pubchem.ncbi.nlm.nih.gov` and 512 MiB of downloaded bytes per plan.

### Source Table and Heading Validation

`resolve` returns `Resolution(releases=None, upstream_state=None)` because PubChem has no releases (`pin.kind = "rolling"`).
During planning (or before normalization when a recipe states `sources` filters), provsnap fetches `/rest/pug/sourcetable/all/CSV` once and parses `SourceRow(dsn, name)` entries.
For annotation selections, `plan` fetches `/rest/pug/annotations/headings/JSON` and calls `_core.pubchem.headings_read` to reject misspelled headings and expand `(Complete)` variants.

### Three-Part Fetch Plan

1. **Whole headings (`options.headings`):** `plan` reads page 1 of each heading and its `(Complete)` variant from `/rest/pug_view/annotations/heading/JSON` to discover `TotalPages` and plans pages `1..TotalPages`.
   When `linked_compounds` is true and `compounds` is selected, `plan` collects linked CIDs across filtered annotations and plans batched PUG-REST compound property CSV and Create Date requests.
   During `normalize`, the adapter verifies that `TotalPages` stays constant and `ANID` values stay strictly ascending within every page.
2. **Named compounds (`select.ids` and `options.compounds`):** `plan` batches CIDs in POST requests of up to 100 IDs to `/rest/pug/compound/cid/property/.../CSV` (keeping exact `float64` `Complexity` and verbatim mass strings) and `/rest/pug/compound/cid/dates/JSON` (retrieving `CreationDate` for `_public_on` and half-open window filtering).
   For named-compound annotations, `plan` chooses the cheaper request count between per-CID `/rest/pug_view/data/compound/<cid>/JSON` and filtered heading pages.
3. **BioAssays (`options.assays`):** `plan` queries `/rest/pug/assay/aid/<batch>/summary/JSON` in batches of up to 100 AIDs to resolve depositor DSNs, pin `(version, revision)`, and filter `excluded_source`, `removed`, or `not_found` assays.
   For each pinned assay, `plan` schedules `/rest/pug/assay/aid/<aid>/CSV?version=<v>.<r>`, paging via `listkey` in slices of 10,000 substances whenever `SIDCountAll` exceeds 10,000.

### Windows-1252 Repair Rule

Several PubChem annotation pages (such as WHO ATCvet pages under `ATC Code`) carry raw Windows-1252 bytes inside responses labeled UTF-8.
We decode bytes strictly as UTF-8 first (`repaired = False`).
When strict UTF-8 decoding fails, we walk the byte stream, preserving valid UTF-8 sequences and decoding each invalid byte through `cp1252`.
The five undefined Windows-1252 bytes (`0x81`, `0x8D`, `0x8F`, `0x90`, and `0x9D`) fall back to `U+FFFD`, and affected records carry `repaired = True` as a hashed column.

### Shipped PubChem License Rules

We populate `src/provsnap/licenses/registry.toml` with curated rules for `pubchem.compounds` (US federal public domain) and high-use verified annotation and BioAssay sources keyed by immutable `source_dsn` from the 2026-11-29 census.
Every rule cites its upstream policy URL and review date, and any unmatched DSN falls safely to `LicenseRef-provsnap-unverified`.

## Related Decisions

- [ADR 0030](0030-license-engine.md): license registry format and conservative verdict rules.
- [ADR 0035](0035-pubchem-fetch-paths.md): PubChem annotation and compound fetch paths.
- [ADR 0057](0057-pubchem-bioactivities.md): PubChem version-pinned BioAssays.
- [ADR 0096](0096-pubchem-record-schemas.md): PubChem record schemas and value preservation.
