# ADR 0105: CLI Snapshot Inspection, Lineage Tracing, Transformation Audits, and Flow Diagrams

## Status

Accepted

## Date

2026-12-09

## Decision in Brief

We add `provsnap inspect LOCK` to the command-line interface, backed by pure lineage, audit, and diagram builders in `src/provsnap/_core/inspecting.py`, an offline interactive HTML5/SVG explorer renderer in `src/provsnap/_core/inspecting_html.py`, read-only store orchestration in `src/provsnap/_engine/inspecting.py`, and `read_snapshot_lock` in `src/provsnap/_store/snapshots.py`.
Skeptical scientists can probe any raw or derived snapshot offline to view the full parent-to-child lineage graph, per-transformation row and schema deltas, and automatic parsing and binding-affinity quality audits.
They can also inspect side-by-side raw-versus-transformed records filtered by CID, AID, heading, or `parser_rule`, plus decoded previews of raw upstream HTTP blobs.
Supported outputs include ASCII and Mermaid `flowchart LR` diagrams, JSON, standalone Markdown audit reports, and self-contained interactive HTML exploration pages.

## Context and Problem Statement

Even when a dataset snapshot is cryptographically locked and verified (`provsnap verify`), computational chemists and biologists routinely need to audit how raw upstream PubChem responses were parsed, filtered, joined, and converted into derived Parquet tables.
Before this change, checking what a raw PubChem PUG-View JSON annotation or BioAssay CSV row looked like, or how `pubchem_parse_annotations` or `pubchem_bioaffinity_table` transformed it, required ad-hoc Python scripts.
Inspecting `"unparsed"` rates or tracking column and row-count changes across derivation hops likewise meant querying `provsnap.read_table` and the store's retrieval manifests manually.

How do we give users a first-class, read-only CLI workflow to inspect raw inputs, transformation deltas, quality summaries, before-and-after record traces, and visual data-flow diagrams without mutating the store or contacting upstream servers?

## Decision Drivers

- End-to-end provenance: every derived row should trace back to its parent raw record, upstream URL, and raw HTTP artifact SHA-256 stored locally.
- Skeptical verification: users must be able to inspect either a quick sample (`--sample N`), every matching row (`--all`), or targeted slices (`--cid`, `--aid`, `--heading`, `--rule unparsed`), plus optional raw payload byte previews (`--raw-preview`).
- Visual and shareable outputs: researchers need quick terminal ASCII flow diagrams, reusable Mermaid flowcharts, machine-readable `--json`, and standalone Markdown reports (`--report-md`) suitable for supplementary material or code review.
- Read-only safety and core purity: inspection must open the store read-only (`open_read`), verify every table through `ParquetTableStore.load_verified_with_schema`, and keep all report, audit, and rendering logic pure inside `src/provsnap/_core/inspecting.py` ([ADR 0045](0045-test-guards.md)).

## Considered Options

1. Add `provsnap inspect LOCK` with recursive local-store parent lineage walking, per-transformation row/column deltas, automatic annotation/binding-affinity audits, filterable before-and-after traces, `--raw-preview`, ASCII/Mermaid diagrams, `--json`, and `--report-md` (chosen).
2. Add only a `--verbose` flag to `provsnap verify`.
3. Ship an external notebook script outside the CLI.

## Decision Outcome

We adopt Option 1.
A dedicated `provsnap inspect` command keeps `verify` fast and focused on cryptographic integrity while giving researchers a rich, read-only provenance and transformation workbench directly from the CLI.

### Rules

- `src/provsnap/_store/snapshots.py` provides `read_snapshot_lock(root, snapshot_id)` bounded by `MAX_LOCK_SIZE` so `inspect_run` can walk `content.parents` through the store's checked file seam.
- `src/provsnap/_core/inspecting.py` provides pure models (`LineageNode`, `RecordSetSummary`, `TransformDelta`, `ColumnProfile`, `ParseAuditSummary`, `BioaffinityAuditSummary`, `RecordTrace`, `ArtifactSummary`, `InspectReport`) and pure renderers (`render_ascii_flow`, `render_mermaid_flow`, `render_markdown_report`, `report_to_json`).
- `src/provsnap/_core/inspecting_html.py` provides pure `render_svg_flow` and `render_html_report` functions for self-contained, zero-CDN HTML5 exploration pages with inline SVG lineage diagrams, tabbed panels, and client-side search, escaping upstream strings via `html.escape` and `</` JSON escaping.
- `src/provsnap/_engine/inspecting.py` implements `inspect_run`, opening the store read-only (`open_read`), verifying every loaded table via `ParquetTableStore.load_verified_with_schema`, reading retrieval manifests via `read_manifest`, and reading optional bounded raw blob previews via `StoreBlobs.read_blob` (decompressing gzip headers safely when needed).
- `src/provsnap/cli/commands.py` registers `provsnap inspect LOCK` with `--record-set`, `--sample`, `--all`, `--cid`, `--aid`, `--heading`, `--rule`, `--raw-preview`, `--diagram ascii|mermaid|none`, `--report-md PATH`, `--report-html PATH`, and `--json`.
- `render_mermaid_flow` emits valid `flowchart LR` syntax with quoted labels and no raw HTML tags, connecting upstream sources to root record sets and parent record sets through labeled transform nodes to derived record sets.

### Current Limitations and Rough Edges

- **Parent snapshots must exist in the local store:** Lineage walking stops at any parent snapshot ID absent from the local store (for example, if a user shares only a derived lockfile without syncing its parent snapshot).
- **In-memory row inspection:** `inspect_run` materializes inspected record sets to compute column profiles, audits, and traces; for multi-million-row tables, pass `--record-set`, `--cid`, `--aid`, `--heading`, or `--rule` with a bounded `--sample` instead of `--all`.
- **Raw blob previews are bounded:** `--raw-preview` reads at most 64 KiB and displays a single-line decoded excerpt (default 400 characters) so large CSV or JSON responses stay readable in terminals and Markdown reports.

### Consequences

- Good: Users can verify raw PubChem inputs, transformation logic, parsing hit rates, target-resolution modes, and schema/row deltas in one offline command.
- Good: Standalone `--report-md` files include embedded Mermaid diagrams and trace tables ready for peer review or documentation.
- Neutral: Inspection reads only local verified artifacts and never alters store state or lock hashes.

### Confirmation

- `tests/unit/core/test_inspecting.py` tests column profiling, transform deltas, parsing, and binding-affinity audits, filtered traces, ASCII flow, Mermaid `flowchart LR`, Markdown reports, inline SVG/HTML reports (including script-injection escaping), and JSON serialization with over 95% branch coverage on `src/provsnap/_core/inspecting.py` and `src/provsnap/_core/inspecting_html.py`.
- `tests/unit/engine/test_inspect_run.py` tests end-to-end lineage walking, raw blob previews, report writing for Markdown and HTML, validation errors, and CLI execution in text, Mermaid, and `--json` modes on both `asyncio` and `trio`.
- Offline testing against our real PubChem ground-truth corpus confirmed full end-to-end inspection of real BindingDB, ChEMBL, and ADMET/SBDD snapshots.

## Pros and Cons of the Options

### Dedicated `provsnap inspect` Command

We add a standalone read-only CLI command and engine entry point for lineage, audits, traces, and flow diagrams.

- Good, because `provsnap verify` remains fast and minimal while `inspect` can offer rich filtering, diagrams, and Markdown reports.
- Good, because all pure logic stays testable in `_core/inspecting.py`.
- Bad, because it adds one new top-level CLI subcommand to maintain.

### Overloading `provsnap verify`

We would print diagrams and sample rows from `provsnap verify --verbose`.

- Good, because no new command is added.
- Bad, because `verify` is designed for scriptable pass/fail integrity checks and would accumulate unrelated filter and formatting flags.

### External Inspection Script

We would ship a standalone Python script in `examples/`.

- Good, because core code stays untouched.
- Bad, because users would have to locate and maintain scripts manually instead of running a verified built-in CLI command.

## Related Decisions

- [ADR 0027](0027-derivation-records.md): deterministic derivation records and `derived_from` lineage.
- [ADR 0088](0088-retrieval-manifest-repeated-lock-and-verify.md): retrieval manifests and read-only store verification.
- [ADR 0090](0090-command-line-interface-and-python-api.md): CLI printer and `--json` envelope conventions.
- [ADR 0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md): modular PubChem BioAssay metadata and analysis-ready Parquet derivations.
