# ADR 0098: Portable Bundle Container, Export Gate, and Staged Sync

## Status

Accepted

## Date

2026-12-08

## Decision in Brief

We choose standard `.zip` archives as the canonical portable bundle container, defended by an explicit member-name allowlist, duplicate rejection, regular-file mode checks, and strict member-count and uncompressed-byte caps before extraction.
`provsnap bundle` applies the per-record export gate to every record set and writes the full sorted index alongside complete or filtered Parquet tables.
It records every omission with its license and reason in `bundle.json`, generates `ATTRIBUTION.md` and `LICENSES/`, and exits 3 only when `--require-complete` is set and a gated record was omitted.
`provsnap sync --from` stages bundle payloads into the store's `tmp/` directory, verifies every blob digest, full index, Merkle root, and row hash before admitting anything to the store, rejects tampering with exit 4, and rejects partial record sets with exit 5 unless `--allow-partial` is passed.
We chose this design to close the open container and hostile-archive questions left by [ADR 0038](0038-bundle-verification.md) while keeping `snapshot_id` invariant and preventing unverified or restricted data from leaking.

## Context and Problem Statement

[ADR 0038](0038-bundle-verification.md) established the logical contents and verification rules for portable bundles, leaving three concrete choices open:

1. Which container format carries a bundle: a directory, tar, or zip?
2. Which archive member checks and resource caps protect `sync --from` against Zip Slip, symlink writes, duplicate members, and zip bombs?
3. How do `bundle` and `sync` wire the export gate, partial-table verification, staged admission, public Python API, and command-line interface together?

A tar archive has no central directory and permits duplicate member names, whereas a zip archive carries a central directory that allows reading `snapshot.lock` and `bundle.json` and inspecting every member name, mode, and declared size before extracting a single payload byte.
However, Python's `zipfile` library strips leading slashes and `..` path components during extraction rather than rejecting them, and zip archives can still carry duplicate member names, Unix symlinks, or forged uncompressed sizes.

We need a deterministic, auditable bundle format and a staged verification path that enforces every invariant of [ADR 0026](0026-as-of-tiers.md), [ADR 0030](0030-license-engine.md), and [ADR 0038](0038-bundle-verification.md) with zero unverified files ever entering the store.

## Decision Drivers

- A recipient must inspect and reject hostile archives (Zip Slip, symlinks, duplicate members, excessive member counts, and zip bombs) before writing any byte to disk.
- Every member path in a valid bundle follows a small fixed grammar derived from lock digests or fixed filenames, so an explicit allowlist is simpler and safer than path sanitization.
- No record whose license forbids redistribution, is unknown, or is unverified may ever travel in a bundle, and noncommercial records travel only on explicit opt-in.
- Complete record sets must round-trip into a fresh store and pass `provsnap verify`, `provsnap.read_table`, and the independent store and table checkers with zero violations.
- Partial (`rows_only`) and `by_reference` record sets must verify every bundled row's hash and license against the full Merkle index and reconcile exact per-license omission counts, rejecting any fabricated, altered, or uncounted dropped row with exit 4.
- Importing `provsnap` and `provsnap.aio` must remain free of `pyarrow` and the engine via lazy PEP 562 loading ([ADR 0090](0090-command-line-interface-and-python-api.md)).

## Prior Art and Market

[ADR 0038](0038-bundle-verification.md) surveyed BagIt, OCI image layouts, RO-Crate 1.2, Frictionless Data Packages, Croissant 1.1, tar, and zip.
RO-Crate's electronic lab notebook profile ships crates as `.zip` archives for single-file deposit on repositories such as Zenodo.
Python's [PEP 706](https://peps.python.org/pep-0706/) demonstrated that general-purpose archive filters must still be paired with isolated temporary staging directories and explicit validation of archive metadata.

| Mechanism | Container | Member Path Defense | Partial Subset Tamper Detection | Staged Admission |
| --- | --- | --- | --- | --- |
| BagIt | Directory or zip | Reject `/`, `..`, `~` | None against active attacks | No |
| RO-Crate ELN | `.zip` | Path normalization | Optional BagIt hashes | No |
| Provsnap bundle | Deterministic `.zip` | Strict ASCII allowlist + duplicate/symlink/size caps | Full Merkle index + per-row hash & omission reconciliation | Store `tmp/` staging before atomic promotion |

## Considered Options

1. Deterministic `.zip` archive with a strict ASCII member allowlist, pre-extraction hostile-archive checks, and staged store `tmp/` verification before atomic admission (chosen).
2. Tar archive with Python's `data` extraction filter.
3. Unpacked directory bundles only, leaving archiving to external tools.

## Decision Outcome

We chose Option 1.
A deterministic `.zip` archive travels as a single portable file suitable for Zenodo, S3, or institutional deposit.
Its central directory lets `sync --from` inspect every entry before touching the store, and a short allowlist validates every fixed ASCII member name.

### Rules

- **Container determinism:** `bundle` writes a `.zip` file atomically through a temporary file in the output directory and rename.
  Members are written in strictly ascending byte order of member name with fixed DOS timestamp `(2026, 1, 1, 0, 0, 0)` and regular-file mode `0o100644`.
- **Member allowlist:** Every archive member name must match one of these exact ASCII patterns:

    - `snapshot.lock`
    - `bundle.json`
    - `ATTRIBUTION.md`
    - `LICENSES/<license_id>.txt` where `<license_id>` matches the lock specification's license ID grammar
    - `tables/<64-hex>.parquet`
    - `tables/<64-hex>.index.jsonl`
    - `blobs/sha256/<64-hex>`
    - `manifests/<64-hex>.jsonl`

- **Hostile-archive limits:** Before extracting any payload, `sync --from` rejects any archive that is not a valid zip, has more than 50,000 members, or contains duplicate member names.
  It also rejects any member outside the allowlist (including absolute paths, `..`, backslashes, or `NUL` bytes), any directory or non-regular Unix file mode such as a symlink, and any archive whose declared uncompressed size exceeds the cap (default 16 GiB).
  During streaming extraction, actual decompressed bytes are also counted against both each member's declared size and the total cap.
- **Export gate:** For each row's `_license`, `export_decision` checks the shipped license registry:

    - Reserved IDs (`LicenseRef-provsnap-unverified`, `LicenseRef-provsnap-conflict`) and IDs absent from the registry never travel (`unverified`).
    - Licenses with `redistribution = "forbidden"` (`redistribution_forbidden`) or `redistribution = "unknown"` (`redistribution_unknown`) never travel.
    - Licenses with `redistribution = "allowed"` and `commercial_use = "forbidden"` (`non_commercial`) or `commercial_use = "unknown"` (`commercial_use_unknown`) travel only when `allow_noncommercial=True` (`--allow-noncommercial`).
    - Licenses with `redistribution = "allowed"` and `commercial_use = "allowed"` always travel.

- **Record-set modes and omissions:** Every record set includes its full sorted index (`tables/<digest>.index.jsonl`), with canonical JSON lines `[_id, _record_sha256, _license]`.

    - When all rows travel (including zero-row record sets), `mode` is `complete` and the full Parquet table travels.
    - When some rows travel and some are gated, `mode` is `rows_only`, a filtered Parquet table with only allowed rows travels, and `omissions` records exact counts by `(license, reason)`.
    - When zero rows of a nonempty record set travel, `mode` is `by_reference`, no Parquet table travels, and `omissions` records every omitted row by `(license, reason)`.
    - Raw blobs for a source travel (when `include_blobs=True`) only when every record set of that source is `complete`, preventing gated records from leaking inside raw responses.
    - If `require_complete=True` (`--require-complete`) and any row was omitted, `bundle` raises `LicenseBlockedError` (exit 3) without writing the output archive.

- **Staged verification and admission:** `sync --from` stages Parquet payloads into the store's `tmp/` directory through `StoreFiles.create_temporary` (`O_NOFOLLOW | O_EXCL`, mode `0o600`).
  It then verifies `snapshot.lock`, `bundle.json`, every bundled blob digest, every full index's data and license Merkle roots, and every Parquet table through the single safe read mode of `ParquetTableStore` ([ADR 0086](0086-record-set-tables.md)).

    - Complete tables are verified row by row against the lock and promoted atomically into `tables/<digest>/records.parquet` and the catalog only after every check across the whole bundle succeeds.
    - Partial (`rows_only`) tables are verified row by row in staging (schema, page checksums, recomputed `_record_sha256`, `_id` order, exact inclusion in the verified index, and exact per-license omission reconciliation) and then removed from `tmp/` rather than placed under a complete table's content-addressed digest.
    - Any integrity mismatch raises `IntegrityError` (exit 4) and cleans up all staged files, admitting nothing to the store.
    - A valid partial bundle raises `DriftDetectedError` (exit 5, reporting `verified, partial: n of m rows` and attaching the `SyncResult`) unless `allow_partial=True` (`--allow-partial`), in which case verified blobs and complete tables are admitted and exit is 0.

- **Local-store sync:** `sync` without `--from` verifies the local store via `verify_run`, following the exit codes of [ADR 0026](0026-as-of-tiers.md).
- **Public API and CLI:** `provsnap` lazily exports `bundle`, `sync`, `BundleResult`, and `SyncResult`, and `provsnap.aio` lazily exports the coroutine forms `bundle` and `sync`.
  The CLI registers `provsnap bundle LOCK OUTPUT [--allow-noncommercial] [--require-complete] [--json]` and `provsnap sync LOCK [--from BUNDLE] [--expect-id ID] [--allow-partial] [--json]`.

### Consequences

- Good: Every open container and hostile-archive question from [ADR 0038](0038-bundle-verification.md) is settled with concrete allowlist rules, caps, and tests.
- Good: Staging Parquet files as `TemporaryFile` instances in store `tmp/` lets `ParquetTableStore` verify and atomically promote complete tables from the exact verified descriptor with no time-of-check to time-of-use gap.
- Good: Keeping partial (`rows_only`) Parquet files out of `tables/<full_digest>/records.parquet` preserves the store's content-addressed invariants so `verify`, `gc`, `storecheck`, and `tablecheck` remain sound.
- Bad: Partial (`rows_only`) rows verified during `sync --from --allow-partial` are not stored as a separate partial table path in store layout version 1; a future store layout extension can add a dedicated partial-table area if offline querying of partial bundles is needed.
- Neutral: `snapshot_id` and `licensing_id` are unchanged by bundling, and `ATTRIBUTION.md` and `LICENSES/` always state that counsel has not reviewed the license reading and that provsnap gives no legal advice.

### Confirmation

- `tests/unit/core/test_bundles.py` checks 100% of branches in `src/provsnap/_core/bundles.py`, including Zip Slip vectors, member allowlist rejections, every export-gate permission state, index serialization and verification, `verify_partial_rows` tamper detection, and deterministic `ATTRIBUTION.md` generation.
- `tests/unit/engine/test_bundle_sync.py` checks full round-trip bundling and syncing into a fresh store (verified by `provsnap.verify`, `provsnap.read_table`, `storecheck`, and `tablecheck`), mixed-license partial bundles (`rows_only` and `by_reference`), `--allow-noncommercial`, `--require-complete` (exit 3), and `--allow-partial` (exit 5 vs exit 0).
  It also checks hostile and tampered bundles (fabricated, dropped, or altered rows, tampered blobs, Zip Slip members, duplicate zip members, symlink entries, and zip bomb caps) for exit 4 with zero files admitted.
- `tests/contract/test_public_api.py`, `tests/unit/test_package.py`, and `tests/contract/test_cli_contract.py` cover the public exports, lazy imports, and CLI JSON/text contracts.

## Pros and Cons of the Options

### Deterministic Zip Archive with Strict Allowlist and Staged Verification

Single `.zip` file with sorted members, fixed timestamps, ASCII allowlist, and store `tmp/` staging.

- Good, because Python's standard `zipfile` requires no extra runtime dependency and gives random access via the central directory.
- Good, because the member allowlist eliminates path-sanitization edge cases.
- Good, because every check completes before any verified file is promoted into the store.
- Bad, because very large bundles require temporary staging space in `tmp/` proportional to the largest table being verified.

### Tar Archive with Python's `data` Extraction Filter

Streamed `.tar.zst` or `.tar.gz` archive unpacked with `tarfile.extractall(filter="data")`.

- Good, because tar streams sequentially without a central directory.
- Bad, because tar permits duplicate member names and requires scanning the whole archive to inspect metadata.
- Bad, because Python's own `tarfile` documentation warns that no built-in filter blocks every dangerous archive feature.

### Unpacked Directory Bundles Only

Write bundle files into a directory and leave archiving to users.

- Good, because there is no archive parsing attack surface.
- Bad, because a single-file deposit artifact is expected by Zenodo and research workflows, and users would wrap directories in ad-hoc tar or zip files anyway.

## Open Questions and Further Research

- Should a future store layout version store verified `rows_only` partial tables under a distinct namespace (separate from content-addressed complete tables) so `read_table(..., allow_partial=True)` can query them after `sync --from --allow-partial`?
  (research priority: medium)
- Should bundles optionally emit BagIt or RO-Crate compatibility metadata alongside `bundle.json` for institutional repositories?
  (research priority: low)

## Related Decisions

- [ADR 0013](0013-exit-codes-and-error-model.md): exit codes 3, 4, and 5 used by `bundle` and `sync`.
- [ADR 0026](0026-as-of-tiers.md): outcome table for `sync` on local and bundled bytes.
- [ADR 0030](0030-license-engine.md): license facts, export gate, and legal disclaimer.
- [ADR 0037](0037-store-and-catalog-consistency.md): store layout, `tmp/` staging, and durable four-step promotion.
- [ADR 0038](0038-bundle-verification.md): logical bundle contents and index-based partial verification.
- [ADR 0086](0086-record-set-tables.md): Parquet table format and single checksum-verifying read mode.
- [ADR 0090](0090-command-line-interface-and-python-api.md): lazy PEP 562 exports and escaping CLI printer.

## References

1. [PEP 706: Filter for tarfile.extractall](https://peps.python.org/pep-0706/).
   Petr Viktorin, Python Software Foundation, 2023.
   Accessed 2026-12-08.
2. [APPNOTE.TXT: .ZIP File Format Specification](https://pkware.cachefly.net/webdocs/casestudies/APPNOTE.TXT).
   PKWARE, version 6.3.10, November 1, 2022.
   Accessed 2026-12-08.
3. [Zip Slip Vulnerability](https://security.snyk.io/research/zip-slip-vulnerability).
   Snyk, disclosed June 5, 2018.
   Accessed 2026-12-08.
