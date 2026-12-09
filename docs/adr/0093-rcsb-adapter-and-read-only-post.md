# ADR 0093: The RCSB PDB Adapter Uses Batched Queries and Versioned Files

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add the built-in `rcsb` source adapter (`src/provsnap/sources/rcsb/`) to lock RCSB PDB entries, polymer entities, small-molecule non-polymer components (`rcsb.ligands`), and coordinate files (`mmcif` and `bcif`) under an `as_of` pin and optional half-open `public` date windows.
Both the RCSB Data GraphQL API and the RCSB Search API (and later PubChem PUG-REST) require read-only `POST` requests with JSON or form payloads.
We extend the provisional adapter protocol of [ADR 0031](0031-adapter-protocol-and-plugin-loading.md) so `PlannedRequest` and `AdapterContext.read_api` carry optional request bodies and `Content-Type` headers, deduplicated by canonical URL and body digest.
We also add host policies for `models.rcsb.org`, `files-versioned.wwpdb.org`, and `files.wwpdb.org`, extend core planning and accounting for windowed selections, and allow pinned file requests to name which `listed` record sets they feed.

## Context and Problem Statement

The engine milestone shipped the runnable pipeline and `fixture` adapter ([ADR 0085](0085-fixture-adapter.md), [ADR 0089](0089-a-run-of-the-engine.md)), while the lock specification (`docs/spec/lock-v1.md`) already fixes `rcsb` normalization, extended PDB IDs (`pdb_0000xxxx`), `as_of` pins, half-open `public` date windows, and `rcsb` options (`files` of `mmcif` and `bcif`).
The shipped license registry ([ADR 0091](0091-shipped-license-registry.md)) already contains the cited `CC0-1.0` rules for `rcsb.entries`, `rcsb.polymer_entities`, `rcsb.ligands`, and `rcsb.files`.

Real structural biology workflows need to pin both curated PDB structures and post-cutoff hold-out date windows.
They fetch batched metadata through the [RCSB PDB Data API](https://data.rcsb.org/docs/programmatic-access/web-apis-overview) and [RCSB PDB Search API](https://search.rcsb.org/index.html), and download immutable versioned coordinate files from the [wwPDB Versioned FTP Archive](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site) or BinaryCIF files from the [RCSB ModelServer](https://models.rcsb.org/).
Two seams in the engine milestone prevented this.
First, `AdapterContext.read_api` sent only `GET`, and `_core/planning.py` deduplicated planned requests strictly by canonical URL, which blocked sending multiple GraphQL batches or Search API pages to one endpoint.
Second, `account_requested` and `Scenario` rejected sources with a `public` date window.

How should the built-in `rcsb` adapter fetch metadata and coordinate files, define its four record sets, and extend the provisional adapter protocol without weakening host confinement, ceiling checks, or strict response validation?

## Decision Drivers

- Every `rcsb` snapshot must be deterministic across fresh stores and conform strictly to `docs/spec/lock-v1.md`, including half-open `public` date windows and `closed` flags.
- Read-only `POST` queries must pass through the same polite client, host confinement, ceiling checks, blob storage, and retrieval manifest as `GET` reads.
- Every upstream response must be validated against a strict schema ([ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md)) so upstream schema drift fails loudly instead of writing nulls.
- Coordinate file hashes must remain stable across upstream gzip recompression by hashing decompressed coordinates (`content_sha256`) and leaving container-dependent fields unhashed.
- Both `rcsb` and the upcoming `pubchem` adapter should reuse the same provisional read-only `POST` and date-window accounting machinery.

## Prior Art and Market

Structural biology pipelines typically query RCSB PDB through thin wrappers or ad hoc scripts without cryptographic pinning or license tracking.

- **RCSB Python packages (`rcsb-api`):** The official [`rcsb-api`](https://github.com/rcsb/py-rcsb-api) library wraps the Search API and Data GraphQL API via `POST` requests with JSON payloads and paginates search results.
  It does not pin weekly releases, hash coordinate files, or write lockfiles.
- **Biopython (`Bio.PDB.PDBList`):** [`biopython`](https://biopython.org/docs/latest/api/Bio.PDB.PDBList.html) downloads current mmCIF files from RCSB or wwPDB mirrors without recording release state, checksums, or license metadata.
- **wwPDB Versioned Archive:** The [wwPDB Versioned FTP Site](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site) publishes immutable major-minor coordinate revisions (`<extended_id>_xyz_v<major>-<minor>.cif.gz`) over HTTPS with strong ETags and byte-range support, whereas [RCSB ModelServer](https://models.rcsb.org/) serves `.bcif.gz` without `Range` or `ETag`.

| Tool or Source | Query Protocol | Coordinate Versioning | Cryptographic Pinning |
| --- | --- | --- | --- |
| `rcsb-api` | `POST` JSON (Search and GraphQL) | Latest by default | None |
| `Bio.PDB.PDBList` | `GET` current files | Latest by default | None |
| Provsnap `rcsb` adapter | Read-only `POST` JSON + `GET` files | Versioned `.cif.gz` and `.bcif.gz` | Lockfile + Merkle roots + blob SHA-256 |

## Considered Options

1. Extend `PlannedRequest` and `AdapterContext.read_api` for read-only POST, add wwPDB and ModelServer host policies, and build `src/provsnap/sources/rcsb/` over Search, GraphQL, and versioned files (chosen).
2. Force all RCSB metadata fetches through per-entry REST `GET` endpoints to avoid adding `POST` to the adapter protocol.
3. Have `rcsb` call `context.transport.send` directly for `POST` requests without extending `read_api` or `PlannedRequest`.

## Decision Outcome

We chose Option 1 because batching 300 entries per GraphQL `POST` cuts request volume by two orders of magnitude over per-entry REST `GET`.
Keeping every `POST` response inside `read_api` ensures every response lands in the blob store, counts toward host ceilings, and enters the retrieval manifest automatically.

### Rules

- `PlannedRequest` accepts optional `body: bytes | None`, `content_type: str | None` (only with `body` and `ResponseClass.API`), and `record_sets: tuple[str, ...] | None` (only with a pinned `artifact`).
- `AdapterContext.read_api`, `RunContext.read_api`, and `FakeContext.read_api` send `Method.POST` with `reads_only=True` when a body is given and `Method.GET` otherwise.
- `check_plans` in `src/provsnap/_core/planning.py` deduplicates planned requests by `(canonical_url, sha256(body))` for `POST` requests and `(canonical_url, None)` for `GET` requests.
- `Plan` accepts optional `excluded: Excluded | None`, and `account_requested` supports windowed selections by computing `closed` via `dates.closed_value` from the resolved pin and `_public_on` accession metadata.
- `src/provsnap/_net/policy.py` adds `models.rcsb.org` (`HostKind.FILE`, `ResumeRule.NEVER`) to `rcsb-api` and adds `wwpdb-versioned` (`files-versioned.wwpdb.org`) and `wwpdb-files` (`files.wwpdb.org`), both `HostKind.FILE` with `ResumeRule.STRONG_ETAG`.
- `RcsbAdapter` declares `id = "rcsb"`, `normalize_version = 1`, `selection = None`, hosts `search.rcsb.org`, `data.rcsb.org`, `files-versioned.wwpdb.org`, and `models.rcsb.org`, and four `membership`-tier record sets: `rcsb.entries` (`pdb:<extended_id>`), `rcsb.polymer_entities` (`pdb.entity:<extended_id>_<entity_id>`), `rcsb.ligands` (`pdb.ligand:<extended_id>_<entity_id>_<comp_id>`), and `rcsb.files` (`pdb.file:<extended_id>:<file_kind>`).
- All four `rcsb` record sets have `inputs = "observed"` (`rcsb.files` describes its coordinate files in its own rows per `docs/spec/lock-v1.md`); `rcsb.files` hashes `content_sha256` (`role = "structure.file"`), and leaves `raw_sha256` and `raw_size` unhashed (`hashed = False`).
- `RcsbAdapter` refuses selections with neither `ids` nor `window` with `PlanOverCeilingError` to prevent unintended whole-archive crawls.
- Every RCSB JSON payload is validated by strict Pydantic models (`extra = "forbid"`) per [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md), raising `record.column_mismatch` on unexpected structure.

### Consequences

- Good: Researchers can lock curated PDB structures and leakage-free post-cutoff date windows with one command and verify them offline.
- Good: The upcoming `pubchem` adapter reuses the exact same read-only `POST` and windowed-accounting seams.
- Bad: `FakeContext` and `Scenario` accept `(url, body)` keys in addition to string URL keys, slightly widening the test helper surface.
- Neutral: `rcsb.files` leaves `raw_sha256` and `raw_size` unhashed so upstream gzip recompression never changes a snapshot ID, while still recording them in the Parquet table.
- Risk: RCSB GraphQL or Search API responses could add new fields that strict schemas reject.
  We would notice immediately in live tests (`tests/live/test_rcsb_live.py`) and update the strict schema models intentionally with a `normalize_version` bump if record output changes.

### Confirmation

- `tests/unit/core/test_adapters.py` and `tests/unit/core/test_planning.py` check `PlannedRequest` bodies, `(url, body)` deduplication, and windowed accounting.
- `tests/unit/net/test_policy.py` checks `models.rcsb.org`, `files-versioned.wwpdb.org`, and `files.wwpdb.org`.
- `tests/unit/sources/test_rcsb.py` and `tests/contract/test_rcsb_contract.py` check `RcsbAdapter` against recorded payloads and `provsnap.testing.check_adapter`.
- `tests/live/test_rcsb_live.py` locks and verifies real RCSB recipes against the live APIs, blind `tablecheck`, and `storecheck`.

## Pros and Cons of the Options

### Extend `PlannedRequest` and `AdapterContext.read_api` for Read-Only POST

Add optional body and content-type fields to `PlannedRequest` and `read_api`, add wwPDB host policies, and build `RcsbAdapter` over GraphQL, Search, and versioned files.

- Good, because batching 300 entries per GraphQL request stays well inside RCSB rate limits and host ceilings.
- Good, because every response still lands in the blob store and retrieval manifest automatically.
- Bad, because it extends the provisional adapter protocol and `FakeContext`.

### Per-Entry REST GET Endpoints Only

Fetch every entry, polymer entity, and non-polymer entity through individual REST `GET` calls without extending the protocol.

- Good, because `PlannedRequest` and `read_api` remain unchanged.
- Bad, because locking 500 entries requires thousands of HTTP requests and cannot perform date-window discovery without the Search API.
- Bad, because `pubchem` still needs read-only `POST` in the next milestone.

### Bypass `read_api` with Direct `transport.send` Calls

Let `RcsbAdapter` call `context.transport.send` directly for `POST` requests while leaving `read_api` `GET`-only.

- Good, because `PlannedRequest` does not gain new fields.
- Bad, because responses read directly through `transport.send` bypass `BlobStore.put_body` and the retrieval manifest, breaking provenance guarantees.

## Open Questions and Further Research

- Whether `rcsb.files` should later support versioned BinaryCIF files if wwPDB adds `.bcif.gz` to `files-versioned.wwpdb.org` (research priority: low).
- Whether `RcsbAdapter` should expose optional `files.wwpdb.org` fallback for obsolete entries when explicitly requested in a recipe (research priority: low).

## Related Decisions

- [ADR 0025](0025-date-window-semantics.md): defines half-open `public` date windows and `closed` flags used by `rcsb`.
- [ADR 0031](0031-adapter-protocol-and-plugin-loading.md): defines the provisional adapter protocol extended here for read-only `POST`.
- [ADR 0033](0033-network-politeness.md): defines the host policy table extended with ModelServer and wwPDB file hosts.
- [ADR 0068](0068-strict-response-schemas-for-every-built-in-adapter.md): requires strict validation of every upstream RCSB response.
- [ADR 0091](0091-shipped-license-registry.md): ships the `CC0-1.0` rules for the four `rcsb` record sets.

## References

1. [RCSB PDB Web APIs Overview](https://www.rcsb.org/docs/programmatic-access/web-apis-overview).
   RCSB PDB.
   Accessed 2026-12-08.
2. [RCSB PDB Search API](https://search.rcsb.org/index.html).
   RCSB PDB.
   Accessed 2026-12-08.
3. [RCSB PDB ModelServer](https://models.rcsb.org/).
   RCSB PDB.
   Accessed 2026-12-08.
4. [wwPDB Versioned FTP Site](https://www.wwpdb.org/ftp/pdb-versioned-ftp-site).
   Worldwide Protein Data Bank.
   Accessed 2026-12-08.
5. [`rcsb-api` Repository](https://github.com/rcsb/py-rcsb-api).
   RCSB PDB.
   Accessed 2026-12-08.
6. [BioPython `Bio.PDB.PDBList` Documentation](https://biopython.org/docs/latest/api/Bio.PDB.PDBList.html).
   BioPython Project.
   Accessed 2026-12-08.
