# ADR 0094: Public Verified Table Reading Through `provsnap.read_table`

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We add `provsnap.read_table(lock, record_set, *, store=None, verify=True)` and its coroutine form `provsnap.aio.read_table` to load any record set named in a lockfile directly from the local store as a `pyarrow.Table`.
By default (`verify=True`), the table file is opened once and checked in the same pass before the `pyarrow.Table` is returned.
That single pass verifies every page checksum, schema description, row hash, `_id` sort order, count, and both Merkle roots, eliminating any time-of-check to time-of-use gap.
Both functions load lazily through PEP 562 `__getattr__`, keeping `import provsnap` free of `pyarrow` and the engine.

## Context and Problem Statement

In [ADR 0090](0090-command-line-interface-and-python-api.md), the public Python API exported only `lock` and `verify`.
Researchers building benchmark pipelines in Python with PyArrow, Polars, or DuckDB had no public, verified way to read a locked record set back from the local store.
Digging into private `tables/<digest>/records.parquet` paths would bypass the checksum-verifying reader and row-hash verification of [ADR 0086](0086-record-set-tables.md).
Reading raw Parquet files directly from the store also couples user code to internal storage layout details and skips verification of the lockfile itself.

How should Python callers load a locked record set into an in-memory tabular object without exposing private store paths, loading `pyarrow` at package import time, or creating a verification gap?

## Decision Drivers

- Callers must be able to go from a lockfile path or `LockResult` to a verified `pyarrow.Table` (zero-copy convertible to Polars, Pandas, or DuckDB) in one call.
- Verification must happen on the exact open file descriptor whose bytes are returned, using the store's single safe Parquet read mode ([ADR 0086](0086-record-set-tables.md)).
- Importing `provsnap` or `provsnap.aio` must remain free of `pyarrow` and `_engine` ([ADR 0090](0090-command-line-interface-and-python-api.md)).
- Callers on shared HPC filesystems must be able to pass an explicit `store` path without mutating process-wide environment variables.
- Record sets with zero rows must return an empty `pyarrow.Table` carrying the exact stored Arrow schema.

## Prior Art and Market

Data libraries commonly return Apache Arrow tables as the interchange boundary across Python data frames.

- **Apache Arrow (`pyarrow.Table`):** [PyArrow](https://arrow.apache.org/docs/python/generated/pyarrow.Table.html) is the standard zero-copy columnar interchange format consumed directly by Polars (`pl.from_arrow`), DuckDB, and Pandas (`table.to_pandas()`).
- **Delta Lake and Lance:** Both [`delta-rs`](https://delta-io.github.io/delta-rs/usage/loading-table/) and [Lance](https://lancedb.github.io/lance/) expose `to_pyarrow_table()` methods so downstream tools never parse internal storage directories directly.

| Tool | Interchange Return Type | Cryptographic Verification on Read | Lazy Import |
| --- | --- | --- | --- |
| `delta-rs` | `pyarrow.Table` | Transaction log metadata | No |
| `Lance` | `pyarrow.Table` | Format checksums | No |
| Provsnap `read_table` | `pyarrow.Table` | Lockfile + page checksums + row SHA-256 + Merkle roots | Yes (PEP 562) |

## Considered Options

1. Add lazy `provsnap.read_table` and `provsnap.aio.read_table` backed by single-pass `ParquetTableStore.load_table` returning `pyarrow.Table` (chosen).
2. Return the table file path and let users call `pyarrow.parquet.read_table`.
3. Wait until `provsnap export` in milestone M8 and expose no Python table reader in M3b.

## Decision Outcome

We chose Option 1 because returning a verified `pyarrow.Table` directly from one open file descriptor satisfies every downstream Python consumer (PyArrow, Polars, DuckDB, Pandas) without leaking private store paths or allowing unchecked Parquet reads.

### Rules

- `provsnap` exports `read_table` and `provsnap.aio` exports its coroutine form `read_table` via PEP 562 `__getattr__`, matching signatures identically (`lock: StrPath | LockResult, record_set: str, *, store: StrPath | None = None, verify: bool = True`).
- `read_table` reads and validates `lock` through `read_lock_file` and `read_lock` before opening the store, raising `UsageError` when `record_set` is not present in the lock.
- `ParquetTableStore.load_table` opens `tables/<digest>/records.parquet` once through the store's safe Parquet mode (`pre_buffer=False`, `page_checksum_verification=True`, `use_threads=False`) and verifies every row hash, `_id` order, count, and both Merkle roots when `verify=True` before returning `pa.Table.from_batches(batches, schema=table_schema(description))`.
- Missing stores or missing table files raise `VerifyAbsentError`; tampered tables raise the table store's integrity error (`TableUnreadableError`, `IndexLockMismatchError`, `UnsortedIndexError`, or `DuplicateRecordIdError`).
- `store` overrides `PROVSNAP_HOME` for the call without mutating `os.environ`.

### Consequences

- Good: Users load verified data in one line (`pa_table = provsnap.read_table(result, "rcsb.entries")`) and pass it zero-copy to Polars or DuckDB.
- Good: Single-descriptor verification eliminates both time-of-check to time-of-use races and redundant double reads of the Parquet file.
- Bad: Materializing a whole `pyarrow.Table` holds the record set in memory; future streaming APIs can wrap `ParquetTableStore.read_table` when needed.
- Neutral: `pyarrow` is already a required runtime dependency of `provsnap`, so no new dependency is added.
- Risk: Callers passing `verify=False` skip row-hash and Merkle-root checks.
  `verify=True` is the default, and even with `verify=False`, Parquet page checksums, UTF-8 validation, schema checks, and `_id` sort-order checks still run.

### Confirmation

- `tests/contract/test_public_api.py` checks `provsnap.__all__`, `provsnap.aio.__all__`, and signature parity between sync and async `read_table`.
- `tests/unit/test_entry_imports.py` checks that `import provsnap` and `import provsnap.aio` remain free of `pyarrow` and `_engine`.
- `tests/unit/engine/test_read_table.py` checks verified reads from paths and `LockResult`, 0-row tables, `store=` overrides, missing record sets, missing tables, tampered Parquet bytes, `verify=False`, and `provsnap.aio.read_table`.
- `tests/_guards/parquet.py` enforces that `load_table` uses the single safe Parquet reader mode.

## Pros and Cons of the Options

### Lazy `provsnap.read_table` Returning `pyarrow.Table`

Add `provsnap.read_table` and `provsnap.aio.read_table` backed by single-pass verified loading in `ParquetTableStore.load_table`.

- Good, because callers get verified data with zero knowledge of internal store paths and zero-copy interop with Polars and DuckDB.
- Good, because `import provsnap` stays fast and free of `pyarrow`.
- Bad, because very large tables are materialized in memory until a future streaming batch API is added.

### Return the Table File Path

Expose a function returning the path to the stored Parquet file so callers read it with their own library.

- Good, because callers can stream with any Parquet engine.
- Bad, because it couples user code to internal store layout and bypasses row-hash, Merkle-root, and safe-mode page-checksum verification.

### Defer Table Access Until M8 Export

Provide no Python table reader until `provsnap export` lands in milestone M8.

- Good, because the M3b surface stays smaller.
- Bad, because researchers using the M3b `rcsb` adapter in Python pipelines cannot load locked tables without inspecting private store internals.

## Open Questions and Further Research

- Whether a streaming `iter_table_batches` API should be added in M4b or M8 for multi-million-row PubChem record sets (research priority: medium).

## Related Decisions

- [ADR 0011](0011-public-api-shape.md): sets the sync and `provsnap.aio` public API shape.
- [ADR 0086](0086-record-set-tables.md): defines the Parquet table layout and single checksum-verifying reader mode.
- [ADR 0090](0090-command-line-interface-and-python-api.md): establishes lazy PEP 562 public exports.

## References

1. [PyArrow `Table` Documentation](https://arrow.apache.org/docs/python/generated/pyarrow.Table.html).
   Apache Arrow Project.
   Accessed 2026-12-08.
2. [Delta-rs Loading a Table](https://delta-io.github.io/delta-rs/usage/loading-table/).
   Delta Lake Project.
   Accessed 2026-12-08.
3. [Lance Format Documentation](https://lancedb.github.io/lance/).
   LanceDB.
   Accessed 2026-12-08.
