# Architecture Decision Records

Each record states one design decision: the problem, how comparable tools and standards handle it, the options we weighed, the rules we chose and how we check them, and the questions that remain open.
A record is written before the code it governs, and a decision is changed only by a new record, never by editing an old one.
[ADR 0001](0001-record-architecture-decisions.md) sets out these rules, and [the template](0000-template.md) gives the format.

The records are numbered in dependency order, area by area, from Product and Scope to Process and Release, as the Area column shows.
Each record ends with its open questions, and a question that deserves significant research is marked "(research priority: high)".

| ADR | Title | Area | Status |
| --- | --- | --- | --- |
| [0001](0001-record-architecture-decisions.md) | Record Architecture Decisions, and When a Record Needs Approval | Product and Scope | Accepted |
| [0002](0002-the-lockfile-is-the-product.md) | The Lockfile Is the Product | Product and Scope | Accepted |
| [0003](0003-provsnap-hosts-nothing.md) | Provsnap Hosts Nothing; Locks Travel as Recipe plus Hashes | Product and Scope | Accepted |
| [0004](0004-scope-of-0-1.md) | The Scope of 0.1: Its Sources, and What Waits | Product and Scope | Accepted |
| [0005](0005-apache-original-code-no-gpl-in-runtime.md) | Apache-2.0, Original Code, and a GPL-Free Runtime Closure | Product and Scope | Accepted |
| [0006](0006-data-is-never-apache-licensed.md) | Data Files Are Never Licensed Apache-2.0 | Product and Scope | Accepted |
| [0007](0007-supported-platforms-and-python-versions.md) | Linux and Mac Platforms, Python 3.12 to 3.15 | Product and Scope | Accepted |
| [0008](0008-pure-core-behind-six-ports.md) | A Pure Core Behind Six Ports | Architecture | Accepted |
| [0009](0009-anyio-for-concurrency.md) | Concurrency Through AnyIO, and the Async Runtime Contract | Architecture | Accepted |
| [0010](0010-pydantic-strict-frozen-json-native-lock-fields.md) | Pydantic 2, Strict and Frozen, with JSON-Native Lock Fields | Architecture | Accepted |
| [0011](0011-public-api-shape.md) | The Shape of the Public Python API | Architecture | Accepted |
| [0012](0012-typer-with-a-cli-contract-test.md) | Typer, Pinned, with a CLI Contract Test | Architecture | Accepted |
| [0013](0013-exit-codes-and-error-model.md) | Exit Codes and the Error Model | Architecture | Accepted |
| [0014](0014-toml-recipes.md) | Recipes Are TOML | Recipes and the Specification | Accepted |
| [0015](0015-toml-1-0-with-fixed-limits.md) | TOML 1.0 on Every Interpreter, with Fixed Limits | Recipes and the Specification | Accepted |
| [0016](0016-normative-specification-and-blind-verifier.md) | The Normative Specification, Known-Answer Vectors, and a Blind Verifier | Recipes and the Specification | Accepted |
| [0017](0017-lock-in-three-parts.md) | The Lock in Three Parts: Content, Licensing, Context | Recipes and the Specification | Accepted |
| [0018](0018-canonical-json-and-number-domain.md) | Canonical JSON and the Number Domain | Recipes and the Specification | Accepted |
| [0019](0019-unicode-without-normalization.md) | Unicode Without Normalization | Hashing | Accepted |
| [0020](0020-record-hash-coverage.md) | What a Record's Hash Covers, and the `_id` Rules | Hashing | Accepted |
| [0021](0021-schema-hash.md) | The Schema Hash over a Canonical Description | Hashing | Accepted |
| [0022](0022-sequence-digest.md) | The Sequence Digest and Its Alphabet | Hashing | Accepted |
| [0023](0023-record-set-root-merkle-tree.md) | The Record-Set Root as an RFC 6962 Merkle Tree | Hashing | Accepted |
| [0024](0024-selection-recorded-in-the-lock.md) | The Selection Recorded in the Lock | Lock Semantics | Accepted |
| [0025](0025-date-window-semantics.md) | Date Windows and Record Dates | Lock Semantics | Accepted |
| [0026](0026-as-of-tiers.md) | As-of Tiers and the Outcomes of Sync, Verify, and Diff | Lock Semantics | Accepted |
| [0027](0027-derivation-records.md) | Derivation Records | Lock Semantics | Accepted |
| [0028](0028-lock-versioning-and-strict-reading.md) | Lock Versioning and Strict Reading | Lock Semantics | Accepted |
| [0029](0029-determinism-scope.md) | What `snapshot_id` Is a Function Of | Lock Semantics | Accepted |
| [0030](0030-license-engine.md) | The License Engine | Licensing and the Network | Accepted |
| [0031](0031-adapter-protocol-and-plugin-loading.md) | The Adapter Protocol and Plugin Loading | Licensing and the Network | Accepted |
| [0032](0032-httpx2-behind-one-transport-module.md) | The `httpx2` Client Behind One Transport Module, Configured Explicitly | Licensing and the Network | Accepted |
| [0033](0033-network-politeness.md) | Network Politeness, with Limits Shared Across Processes | Licensing and the Network | Accepted |
| [0034](0034-user-agent-with-a-contact-address.md) | A User-Agent with a Contact Address | Sources and Storage | Accepted |
| [0035](0035-pubchem-fetch-paths.md) | PubChem Fetch Paths | Sources and Storage | Accepted |
| [0036](0036-chembl-query-contract-and-sql-sandbox.md) | The ChEMBL Query Contract and SQL Sandbox | Sources and Storage | Accepted |
| [0037](0037-store-and-catalog-consistency.md) | Store and Catalog Consistency | Sources and Storage | Accepted |
| [0038](0038-bundle-verification.md) | Bundles and Their Verification | Sources and Storage | Accepted |
| [0039](0039-toolchain-pixi-hatchling-ruff.md) | The Toolchain of `pixi`, `hatchling` and `hatch-vcs`, and Ruff `ALL` | Toolchain | Accepted |
| [0040](0040-one-configuration-file-per-tool.md) | One Configuration File Per Tool | Toolchain | Accepted |
| [0041](0041-pixi-environments-and-dependency-floors.md) | The `pixi` Environments and Dependency Floors Set by Test | Toolchain | Accepted |
| [0042](0042-ty-type-gate-and-anyio-argument-rule.md) | `ty` Alone as the Type Gate, with the `anyio` Argument Rule | Toolchain | Accepted |
| [0043](0043-google-style-docstrings.md) | Google-Style Docstrings, in Markdown | Toolchain | Accepted |
| [0044](0044-coverage-floors-and-mutation-testing.md) | Coverage Floors and Mutation Testing | Toolchain | Accepted |
| [0045](0045-test-guards.md) | The Test Suite's Guards | Quality and Documentation | Accepted |
| [0046](0046-local-gates-as-the-source-of-truth.md) | Local Gates as the Source of Truth | Quality and Documentation | Accepted |
| [0047](0047-reuse-and-spdx-headers.md) | REUSE and SPDX Headers | Quality and Documentation | Accepted |
| [0048](0048-docs-toolchain.md) | The Docs Toolchain | Quality and Documentation | Accepted |
| [0049](0049-one-sentence-per-line.md) | One Sentence Per Line in Markdown | Quality and Documentation | Accepted |
| [0050](0050-grammar-and-spelling-with-harper.md) | Grammar and Spelling Checked with Harper | Quality and Documentation | Accepted |
| [0051](0051-branches-review-batches-and-merges.md) | Branches, Review Batches, and Merges | Process and Release | Accepted |
| [0052](0052-milestones-with-local-exit-criteria.md) | Milestones with Local Exit Criteria | Process and Release | Accepted |
| [0053](0053-commit-messages-and-changelog.md) | Commit Messages and a Hand-Written Changelog | Process and Release | Accepted |
| [0054](0054-no-tags-before-0-1.md) | No Git Tags Before 0.1 | Process and Release | Accepted |
| [0055](0055-releases-through-trusted-publishing.md) | Releases Through PyPI Trusted Publishing | Process and Release | Accepted |
| [0056](0056-dependency-updates.md) | Dependency Updates, with a Split Write Token | Process and Release | Accepted |
| [0057](0057-pubchem-bioactivities.md) | PubChem Bioactivities: Per-Assay Records with Pinned Versions, and a Bulk Option | Sources and Storage | Accepted |
| [0058](0058-pubchem-selection-in-the-lock.md) | A PubChem Selection in Two Parts, with Filters Per Heading, a Pinned Label Registry, and Assays by ID | Sources and Storage | Accepted |
| [0059](0059-one-source-filter-for-every-source.md) | One Source Filter for Every Source, Keyed on PubChem's DSN and ChEMBL's `src_id`, and None for the RCSB PDB | Sources and Storage | Accepted |
| [0060](0060-pubchem-rate-and-throttling-status.md) | PubChem at 4 Requests a Second, Held at Yellow and Slowed at Red | Licensing and the Network | Accepted |
| [0061](0061-named-files-only-on-file-hosts.md) | Named Files Only, Never a Listing, on the File Hosts of NCBI and EMBL-EBI | Licensing and the Network | Accepted |
| [0062](0062-request-and-byte-ceilings.md) | Request and Byte Ceilings for Every Plan, with Every Request Sent Counted | Licensing and the Network | Accepted |
| [0063](0063-host-lock-in-a-per-user-location.md) | One Host Lock Per User and Machine, in the User's State Directory, Not in the Store | Licensing and the Network | Accepted |
| [0064](0064-politeness-numbers.md) | One Table of Default Numbers for Retries, Pauses, the Breaker, Hops, Timeouts, and Response Caps | Licensing and the Network | Accepted |
| [0065](0065-redacting-http-library-log-records.md) | A Log Filter Redacts the URLs of `httpx2` and Drops the Debug Records of `httpcore2` for Provsnap's Own Requests | Licensing and the Network | Accepted |
| [0066](0066-network-events-through-an-injected-sink.md) | Network Events Reach the Run Journal Through an Injected Sink, Not a New Port | Licensing and the Network | Accepted |
| [0067](0067-mutation-testing-of-the-politeness-modules.md) | Mutation Testing Also Covers the Limiter, Retry, and URL Modules, with Every Survivor Explained | Toolchain | Accepted |
| [0068](0068-strict-response-schemas-for-every-built-in-adapter.md) | Every Built-in Adapter Validates Each Response Against a Strict Schema | Sources and Storage | Accepted |
| [0069](0069-m4-split-into-api-and-bulk-milestones.md) | Milestone M4 Becomes M4a, the PubChem API Path, and M4b, the Optional Bulk Path | Process and Release | Accepted |
| [0070](0070-one-order-for-every-error-family.md) | One Order for Every Error Family, from an Interrupt First to Drift Last | Architecture | Accepted |
| [0071](0071-transport-resolves-proxies.md) | Provsnap's Transport, Not the HTTP Library, Honors the Proxy Variables | Licensing and the Network | Accepted |
| [0072](0072-blobs-hashed-on-every-read-and-healed.md) | Every Read of a Blob Is Hashed, and a Promotion Heals a Blob That Fails Its Hash | Sources and Storage | Accepted |
| [0073](0073-store-permissions-temporaries-and-modes.md) | The Store Sets Exact Modes, Refuses Links Below Its Root, and Creates Temporary Files Exclusively Under Random Names | Sources and Storage | Accepted |
| [0074](0074-catalog-checked-open-and-connection.md) | The Catalog Is Created and Checked by the Store's Own Open, Hardened Before Any Row Is Read, and Used Through One Connection Per Open Store | Sources and Storage | Accepted |
| [0075](0075-temporaries-partials-and-resume-after-a-kill.md) | A Resumable Partial File Survives an Error or an Interrupt, Keyed by Digests of Its URLs, and Every Other Temporary File Is Removed | Sources and Storage | Accepted |
| [0076](0076-disk-space-before-and-during-a-run.md) | Free Space Is Checked Before a Run's First Request and Again at Each File, and a Full Disk Is a Store Error | Sources and Storage | Accepted |
| [0077](0077-revalidating-stored-files.md) | Stored File Downloads Are Revalidated with Their ETag Through `If-None-Match`, and API Responses Are Fetched Again | Sources and Storage | Accepted |
| [0078](0078-store-paths-location-and-run-id.md) | The Store's Default Location, Paths Built Only from Checked Digests and Fixed Names, and Run IDs of Time and Random Bits | Sources and Storage | Accepted |
| [0079](0079-run-journal-file.md) | Each Run's Journal Is a Header Line and Then One Event Per Line, Fed Through a Queue of 10,000 Events, and Linked from Its Snapshot | Sources and Storage | Accepted |
| [0080](0080-store-lock-gc-and-rebuild.md) | Runs Share the Store Lock and Wait out `gc`, Which Removes Only Old Blobs That Snapshots Do Not Reference and Old Temporary Files, and a Catalog That Cannot Be Used Is Rebuilt Only When Asked | Sources and Storage | Accepted |
| [0081](0081-record-set-tables-land-in-m3a.md) | Record-Set Tables, the `TableStore` Port, and the Catalog's Table Rows Arrive in M3a, by the Catalog's First Migration | Sources and Storage | Accepted |
| [0082](0082-how-writers-build-a-lock.md) | A Snapshot's Lock Reaches the Store Only Through One Writer That Reads It Back Strictly, with no Syntax Guard on How Its Parts Are Built | Lock Semantics | Accepted |
| [0083](0083-mutation-testing-and-guards-of-the-store.md) | Mutation Testing Also Covers the Store's Path Rules and the Selection Rule of `gc`, and the Layering Guard Confines SQLite, File Locks, and the Store Checker | Toolchain | Accepted |
| [0084](0084-adapter-protocol-and-contract-suite.md) | The Adapter Protocol's Value Types Live in the Core, Adapters Declare Their Record Sets, Selection Rule, and Ceilings as Data, and a Contract Suite Returns Every Violation | Licensing and the Network | Accepted |
| [0085](0085-fixture-adapter.md) | A Built-in Fixture Adapter Serves Data Shipped with Provsnap Through a Transport Inside the Process, with an Exact and a Forward Record Set | Sources and Storage | Accepted |
| [0086](0086-record-set-tables.md) | A Record-Set Table Is One Sorted Parquet File Under Its Record-Set Digest, Verified by Its Records Before It Is Trusted, and Read in One Mode | Sources and Storage | Accepted |
| [0087](0087-catalog-version-2-and-referenced-set.md) | The Catalog's Version 2 Adds Record-Set and Snapshot Rows That a Rebuild Restores from the Files, and `gc` Reads Its Referenced Set from the Retrieval Manifests Under the Lock | Sources and Storage | Accepted |
| [0088](0088-retrieval-manifest-repeated-lock-and-verify.md) | Each Run's Retrieval Manifest Is a JSON Lines File Beside Its Snapshot's Lock, a Repeated `lock` Keeps the First Lock, and `verify` Requires What `content` Names | Lock Semantics | Accepted |
| [0089](0089-a-run-of-the-engine.md) | A Run of the Engine Composes One Client, One Journal, and One Store, Takes Its Settings from the Environment, and Checks Every Plan Against Its Ceilings Before the First Planned Request | Architecture | Accepted |
| [0090](0090-command-line-interface-and-python-api.md) | The Command-Line Tool Prints Every String Through One Escaping Printer and Every Member's Code, and the Python API Exports `lock`, `verify`, Their Result Types, and the Root Error, Loaded on First Use | Architecture | Accepted |
| [0091](0091-shipped-license-registry.md) | The Shipped License Registry Holds the PDB's CC0 Rule and the Fixture's Rules, and Every Record Has One License Key Until an Adapter Supplies Keys | Licensing and the Network | Accepted |
| [0092](0092-mutation-testing-and-guards-of-the-engine.md) | Mutation Testing Covers the Engine's New Core Modules, and the Guards Add Layering Rules for the Public Packages and One Mode for Every Parquet Read | Toolchain | Accepted |
| [0093](0093-rcsb-adapter-and-read-only-post.md) | The RCSB PDB Adapter Uses Batched Queries and Versioned Files | Sources and Storage | Accepted |
| [0094](0094-public-verified-table-reading.md) | Public Verified Table Reading Through `provsnap.read_table` | Architecture | Accepted |
| [0095](0095-pubchem-api-adapter.md) | The PubChem API Adapter | Sources and Storage | Accepted |
| [0096](0096-pubchem-record-schemas.md) | PubChem Record Schemas and Value Preservation | Sources and Storage | Accepted |
| [0097](0097-huggingface-hub-adapter.md) | The Hugging Face Hub Adapter | Sources and Storage | Accepted |
| [0098](0098-bundle-format-and-sync.md) | Portable Bundle Container, Export Gate, and Staged Sync | Sources and Storage | Accepted |
| [0099](0099-chembl-adapter.md) | The ChEMBL SQLite Release Adapter and Query Sandbox | Sources and Storage | Accepted |
| [0100](0100-diff-derive-and-export.md) | Snapshot Diffing, Deterministic Derivations, and Licensed Export | Architecture | Accepted |
| [0101](0101-0-1-release-reconciliation-and-positioning.md) | Release 0.1 Reconciliation, Open-Core Positioning, and Provisional Adapter Extensions | Product and Scope | Accepted |
| [0102](0102-pubchem-descriptors-pointers-and-prefetch.md) | Expanded PubChem Compound Descriptors, Pointer Classification, and Prefetch Reuse | Sources and Storage | Accepted |
| [0103](0103-pubchem-json-unpacking-annotation-parsers.md) | JSON-Unpacking, Source-Aware PubChem Annotation Parsers | Sources and Storage | Accepted |
| [0104](0104-pubchem-bioassay-metadata-and-analysis-parquet.md) | Modular PubChem BioAssay Metadata, Bulk Catalog Parsers, Analysis-Ready Parquet Derivations, and Current Limitations | Sources and Storage | Accepted |
| [0105](0105-snapshot-inspection-lineage-and-transformation-audit.md) | CLI Snapshot Inspection, Lineage Tracing, Transformation Audits, and Flow Diagrams | Architecture | Accepted |
| [0106](0106-rcsb-search-queries-csm-and-record-sets.md) | RCSB Search API Queries, Multi-Granularity Scoping, Computed Structure Models, and Opt-in Record Sets | Sources and Storage | Accepted |
| [0107](0107-modular-rcsb-v2-schemas-search-and-files.md) | Modular RCSB Adapter v2, Enriched Structural Schemas, Search API v2 Compilation, and Multi-Kind Files | Sources and Storage | Accepted |
| [0108](0108-rcsb-analysis-parquet-derivations-and-guide.md) | RCSB Analysis-Ready Parquet Derivations, Cross-Source PubChem Joins, and User Guide | Sources and Storage | Accepted |
