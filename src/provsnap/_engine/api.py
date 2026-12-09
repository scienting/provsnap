# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The entry points of the engine, which the public API and the CLI call.

Each public operation in `provsnap` and `provsnap.aio` wraps its engine
coroutine here (ADR 0011, ADR 0090, ADR 0094, ADR 0098, ADR 0100). Each reads
settings from `os.environ` at the call, prints nothing, and raises one error,
never a group (ADR 0013):

- The async forms run in the caller's event loop, on asyncio or trio, and
  turn a group into its one error with `one_error`.
- The sync forms run the async ones through `run_blocking`, on a private
  event loop in a thread of its own, which does the same. Called on one of
  provsnap's own event-loop threads, they raise
  `api.sync_call_in_event_loop`, which names `provsnap.aio`; a thread that
  runs some other event loop, such as a notebook's, may call them.

The CLI commands call the engine coroutines (`lock_run`, `verify_run`,
`licenses_run`, `bundle_run`, `sync_run`, `diff_run`, `derive_run`,
`export_run`, `gc_run`, and `rebuild_run`) through `run_blocking`. `gc` and
`store rebuild` stay out of the public Python API.
"""

import os
from collections.abc import Awaitable, Callable, Mapping
from os import PathLike
from pathlib import Path

import pyarrow as pa

from provsnap._core.inspecting import InspectReport
from provsnap._engine.bridge import run_blocking
from provsnap._engine.bundling import BundleResult, bundle_run
from provsnap._engine.deriving import DeriveTransform, derive_run
from provsnap._engine.diffing import DiffReport, RecordSetDiffReport, diff_run
from provsnap._engine.exporting import (
    ExportFormat,
    ExportOmission,
    ExportResult,
    export_run,
)
from provsnap._engine.groups import one_error
from provsnap._engine.inspecting import inspect_run
from provsnap._engine.licenses import (
    LicenseReport,
    RecordSetLicenseSummary,
    licenses_run,
)
from provsnap._engine.locking import HealedBlob, LockResult, lock_run
from provsnap._engine.syncing import (
    SyncedRecordSet,
    SyncResult,
    sync_result_of,
    sync_run,
)
from provsnap._engine.upkeep import gc_run, rebuild_run
from provsnap._engine.verifying import (
    ItemKind,
    ItemStatus,
    VerifiedItem,
    VerifyReport,
    read_table_run,
    report_of,
    verify_run,
)

__all__ = [
    "BundleResult",
    "DeriveTransform",
    "DiffReport",
    "ExportFormat",
    "ExportOmission",
    "ExportResult",
    "HealedBlob",
    "InspectReport",
    "ItemKind",
    "ItemStatus",
    "LicenseReport",
    "LockResult",
    "RecordSetDiffReport",
    "RecordSetLicenseSummary",
    "SyncResult",
    "SyncedRecordSet",
    "VerifiedItem",
    "VerifyReport",
    "bundle",
    "bundle_async",
    "bundle_run",
    "derive",
    "derive_async",
    "derive_run",
    "diff",
    "diff_async",
    "diff_run",
    "export",
    "export_async",
    "export_run",
    "gc_run",
    "inspect_run",
    "licenses",
    "licenses_async",
    "licenses_run",
    "lock",
    "lock_async",
    "lock_run",
    "one_of",
    "read_table",
    "read_table_async",
    "read_table_run",
    "rebuild_run",
    "report_of",
    "sync",
    "sync_async",
    "sync_result_of",
    "sync_run",
    "verify",
    "verify_async",
    "verify_run",
]

type StrPath = str | PathLike[str]
"""A path, as a string or a path-like object."""


async def one_of[T](work: Callable[[], Awaitable[T]]) -> T:
    """Await work, and raise one error in place of a group of errors.

    Args:
        work: A function with no arguments that returns the work to await.

    Returns:
        The work's value.

    Raises:
        BaseException: What the work raised, or the one error that
            `one_error` gives for a group (ADR 0070).
    """
    try:
        return await work()
    except BaseExceptionGroup as group:
        caught = group
    # Raised outside the `except` clause, so that the one error does not take
    # the group, with every member's text, as its context.
    raise one_error(caught)


async def lock_async(
    recipe: StrPath,
    *,
    output: StrPath | None = None,
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
) -> LockResult:
    """Lock a recipe, in the caller's event loop.

    Args:
        recipe: The recipe's path.
        output: The file to write the lock to; `snapshot.lock` in the
            working directory when `None`.
        max_requests: The request ceiling for a host of the run, by the host
            as its adapter declares it, such as
            `{"https://fixtures.provsnap.invalid": 50}`; `None` for none.
        max_bytes: The byte ceiling for every adapter's plan; `None` to keep
            each adapter's own.

    Returns:
        The snapshot ID, the output file, the license verdict with its
        reason codes, the healed blobs, and the notices.

    Raises:
        ProvsnapError: The run's one failure, never a group.
    """
    environ = dict(os.environ)
    return await one_of(
        lambda: lock_run(
            Path(recipe),
            environ=environ,
            output=None if output is None else Path(output),
            max_requests=max_requests,
            max_bytes=max_bytes,
        )
    )


async def verify_async(lock: StrPath, *, expect_id: str | None = None) -> VerifyReport:
    """Verify a lock against the local store, in the caller's event loop.

    Args:
        lock: The lock's path.
        expect_id: The snapshot ID that the lock must have, or `None`.

    Returns:
        The report, when every item that the lock's `content` names is in
        the store and none mismatches.

    Raises:
        ProvsnapError: The one failure, never a group; when an item
            mismatches or is absent, it carries the report as its `report`
            attribute.
    """
    environ = dict(os.environ)
    return await one_of(
        lambda: verify_run(Path(lock), environ=environ, expect_id=expect_id)
    )


async def licenses_async(lock: StrPath | LockResult) -> LicenseReport:
    """Read and summarize a lockfile's licensing section asynchronously.

    Args:
        lock: Path or `LockResult` for the lockfile.

    Returns:
        The `LicenseReport` carrying the verdict, per-record-set license
        counts, registry provenance, and legal disclaimer.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    lock_path = lock.output if isinstance(lock, LockResult) else Path(lock)
    return await one_of(lambda: licenses_run(lock_path))


async def read_table_async(
    lock: StrPath | LockResult,
    record_set: str,
    *,
    store: StrPath | None = None,
    verify: bool = True,
) -> pa.Table:
    """Read a verified record-set table from the local store asynchronously.

    Args:
        lock: The lock's path, or a `LockResult` returned by `lock`.
        record_set: The full record-set name (for example `"rcsb.entries"`).
        store: Optional path to a store directory, overriding `PROVSNAP_HOME`.
        verify: Whether to verify every row hash, sort order, count, and both
            Merkle roots against the lock before returning the table.

    Returns:
        The record set as a `pyarrow.Table`.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    lock_path = lock.output if isinstance(lock, LockResult) else Path(lock)
    store_path = None if store is None else Path(store)
    environ = dict(os.environ)
    return await one_of(
        lambda: read_table_run(
            lock_path,
            record_set,
            environ=environ,
            store=store_path,
            verify=verify,
        )
    )


async def bundle_async(
    lock: StrPath | LockResult,
    output: StrPath,
    *,
    allow_noncommercial: bool = False,
    require_complete: bool = False,
    include_blobs: bool = True,
) -> BundleResult:
    """Pack a verified snapshot into a portable `.zip` bundle asynchronously.

    Args:
        lock: The lock's path, or a `LockResult` returned by `lock`.
        output: Destination path for the `.zip` bundle archive.
        allow_noncommercial: Whether noncommercial records may travel.
        require_complete: If `True`, raise `LicenseBlockedError` (exit 3)
            when any record is omitted by the export gate.
        include_blobs: Whether to bundle raw blobs for complete sources.

    Returns:
        The `BundleResult`.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    lock_path = lock.output if isinstance(lock, LockResult) else Path(lock)
    environ = dict(os.environ)
    return await one_of(
        lambda: bundle_run(
            lock_path,
            Path(output),
            environ=environ,
            allow_noncommercial=allow_noncommercial,
            require_complete=require_complete,
            include_blobs=include_blobs,
        )
    )


async def sync_async(
    lock: StrPath,
    *,
    from_bundle: StrPath | None = None,
    expect_id: str | None = None,
    allow_partial: bool = False,
) -> SyncResult:
    """Verify and admit a snapshot from a bundle, store, or upstream asynchronously.

    Args:
        lock: The target lock's path.
        from_bundle: Path to a `.zip` bundle archive, or `None` to verify the
            local store and rebuild missing source record sets from upstream.
        expect_id: Expected `snapshot_id`, or `None`.
        allow_partial: Whether to accept a verified partial bundle rather than
            raising `DriftDetectedError`.

    Returns:
        The `SyncResult`.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    environ = dict(os.environ)
    bundle_path = None if from_bundle is None else Path(from_bundle)
    return await one_of(
        lambda: sync_run(
            Path(lock),
            from_bundle=bundle_path,
            expect_id=expect_id,
            allow_partial=allow_partial,
            environ=environ,
        )
    )


async def diff_async(
    lock_a: StrPath | LockResult,
    lock_b: StrPath | LockResult,
    *,
    records: bool = False,
) -> DiffReport:
    """Compare two snapshot locks asynchronously.

    Args:
        lock_a: Path or `LockResult` for the baseline lockfile.
        lock_b: Path or `LockResult` for the target lockfile.
        records: Whether to verify stored tables and compute per-record diffs.

    Returns:
        The `DiffReport`.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    path_a = lock_a.output if isinstance(lock_a, LockResult) else Path(lock_a)
    path_b = lock_b.output if isinstance(lock_b, LockResult) else Path(lock_b)
    environ = dict(os.environ)
    return await one_of(
        lambda: diff_run(path_a, path_b, records=records, environ=environ)
    )


async def derive_async(
    parent_lock: StrPath | LockResult,
    *,
    transform: DeriveTransform,
    output: StrPath,
    record_set: str | None = None,
    params: Mapping[str, object] | None = None,
) -> LockResult:
    """Derive a new deterministic snapshot lockfile asynchronously.

    Args:
        parent_lock: Path or `LockResult` for the parent snapshot lockfile.
        transform: Built-in transform, `"license_filter"` or `"date_window"`.
        output: Destination path for the derived lockfile.
        record_set: Optional single record-set name; `None` derives every
            record set of `parent_lock`.
        params: Transform parameters.

    Returns:
        The `LockResult` for the derived snapshot.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    parent_path = (
        parent_lock.output if isinstance(parent_lock, LockResult) else Path(parent_lock)
    )
    environ = dict(os.environ)
    return await one_of(
        lambda: derive_run(
            parent_path,
            transform=transform,
            output=Path(output),
            record_set=record_set,
            params=params,
            environ=environ,
        )
    )


async def export_async(  # noqa: PLR0913 - explicit export options
    lock: StrPath | LockResult,
    output_dir: StrPath,
    *,
    fmt: ExportFormat = "parquet",
    allow_noncommercial: bool = False,
    croissant: bool = True,
    paper_kit: bool = False,
    include_files: bool = False,
) -> ExportResult:
    """Export a verified, license-gated snapshot into a directory asynchronously.

    Args:
        lock: Path or `LockResult` for the snapshot lockfile.
        output_dir: Destination directory for exported files.
        fmt: File format, `"parquet"` or `"csv"`.
        allow_noncommercial: Whether noncommercial rows may be exported.
        croissant: Whether to emit Croissant 1.1 `croissant.json`.
        paper_kit: Whether to emit `references.bib` and `data_availability.md`.
        include_files: Whether to materialize verified structure and artifact
            files (such as `.cif.gz` for `rcsb.files`) under `files/`.

    Returns:
        The `ExportResult`.

    Raises:
        ProvsnapError: The one failure, never a group.
    """
    lock_path = lock.output if isinstance(lock, LockResult) else Path(lock)
    environ = dict(os.environ)
    return await one_of(
        lambda: export_run(
            lock_path,
            Path(output_dir),
            fmt=fmt,
            allow_noncommercial=allow_noncommercial,
            croissant=croissant,
            paper_kit=paper_kit,
            include_files=include_files,
            environ=environ,
        )
    )


def lock(
    recipe: StrPath,
    *,
    output: StrPath | None = None,
    max_requests: Mapping[str, int] | None = None,
    max_bytes: int | None = None,
) -> LockResult:
    """Lock a recipe, and wait for the result.

    Args:
        recipe: The recipe's path.
        output: The file to write the lock to; `snapshot.lock` in the
            working directory when `None`.
        max_requests: The request ceiling for a host of the run, by the host
            as its adapter declares it; `None` for none.
        max_bytes: The byte ceiling for every adapter's plan; `None` to keep
            each adapter's own.

    Returns:
        The snapshot ID, the output file, the license verdict with its
        reason codes, the healed blobs, and the notices.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.lock` there instead.
        ProvsnapError: The run's one failure, never a group.
    """
    return run_blocking(
        lambda: lock_async(
            recipe, output=output, max_requests=max_requests, max_bytes=max_bytes
        )
    )


def verify(lock: StrPath, *, expect_id: str | None = None) -> VerifyReport:
    """Verify a lock against the local store, and wait for the report.

    Args:
        lock: The lock's path.
        expect_id: The snapshot ID that the lock must have, or `None`.

    Returns:
        The report, when every item that the lock's `content` names is in
        the store and none mismatches.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.verify` there instead.
        ProvsnapError: The one failure, never a group; when an item
            mismatches or is absent, it carries the report as its `report`
            attribute.
    """
    return run_blocking(lambda: verify_async(lock, expect_id=expect_id))


def licenses(lock: StrPath | LockResult) -> LicenseReport:
    """Read and summarize a lockfile's licensing section, and wait for the report.

    Args:
        lock: Path or `LockResult` for the lockfile.

    Returns:
        The `LicenseReport` carrying the verdict, per-record-set license
        counts, registry provenance, and legal disclaimer.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.licenses` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(lambda: licenses_async(lock))


def read_table(
    lock: StrPath | LockResult,
    record_set: str,
    *,
    store: StrPath | None = None,
    verify: bool = True,
) -> pa.Table:
    """Read a verified record-set table from the local store, and wait for it.

    Args:
        lock: The lock's path, or a `LockResult` returned by `lock`.
        record_set: The full record-set name (for example `"rcsb.entries"`).
        store: Optional path to a store directory, overriding `PROVSNAP_HOME`.
        verify: Whether to verify every row hash, sort order, count, and both
            Merkle roots against the lock before returning the table.

    Returns:
        The record set as a `pyarrow.Table`.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.read_table` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(
        lambda: read_table_async(lock, record_set, store=store, verify=verify)
    )


def bundle(
    lock: StrPath | LockResult,
    output: StrPath,
    *,
    allow_noncommercial: bool = False,
    require_complete: bool = False,
    include_blobs: bool = True,
) -> BundleResult:
    """Pack a verified snapshot into a portable `.zip` bundle, and wait for it.

    Args:
        lock: The lock's path, or a `LockResult` returned by `lock`.
        output: Destination path for the `.zip` bundle archive.
        allow_noncommercial: Whether noncommercial records may travel.
        require_complete: If `True`, raise `LicenseBlockedError` (exit 3)
            when any record is omitted by the export gate.
        include_blobs: Whether to bundle raw blobs for complete sources.

    Returns:
        The `BundleResult`.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.bundle` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(
        lambda: bundle_async(
            lock,
            output,
            allow_noncommercial=allow_noncommercial,
            require_complete=require_complete,
            include_blobs=include_blobs,
        )
    )


def sync(
    lock: StrPath,
    *,
    from_bundle: StrPath | None = None,
    expect_id: str | None = None,
    allow_partial: bool = False,
) -> SyncResult:
    """Verify and admit a snapshot from a bundle, local store, or upstream, and wait.

    Args:
        lock: The target lock's path.
        from_bundle: Path to a `.zip` bundle archive, or `None` to verify the
            local store and rebuild missing source record sets from upstream.
        expect_id: Expected `snapshot_id`, or `None`.
        allow_partial: Whether to accept a verified partial bundle rather than
            raising `DriftDetectedError`.

    Returns:
        The `SyncResult`.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.sync` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(
        lambda: sync_async(
            lock,
            from_bundle=from_bundle,
            expect_id=expect_id,
            allow_partial=allow_partial,
        )
    )


def diff(
    lock_a: StrPath | LockResult,
    lock_b: StrPath | LockResult,
    *,
    records: bool = False,
) -> DiffReport:
    """Compare two snapshot locks, and wait for the report.

    Args:
        lock_a: Path or `LockResult` for the baseline lockfile.
        lock_b: Path or `LockResult` for the target lockfile.
        records: Whether to verify stored tables and compute per-record diffs.

    Returns:
        The `DiffReport`.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.diff` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(lambda: diff_async(lock_a, lock_b, records=records))


def derive(
    parent_lock: StrPath | LockResult,
    *,
    transform: DeriveTransform,
    output: StrPath,
    record_set: str | None = None,
    params: Mapping[str, object] | None = None,
) -> LockResult:
    """Derive a new deterministic snapshot lockfile, and wait for the result.

    Args:
        parent_lock: Path or `LockResult` for the parent snapshot lockfile.
        transform: Built-in transform, `"license_filter"` or `"date_window"`.
        output: Destination path for the derived lockfile.
        record_set: Optional single record-set name; `None` derives every
            record set of `parent_lock`.
        params: Transform parameters.

    Returns:
        The `LockResult` for the derived snapshot.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.derive` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(
        lambda: derive_async(
            parent_lock,
            transform=transform,
            output=output,
            record_set=record_set,
            params=params,
        )
    )


def export(  # noqa: PLR0913 - explicit export options
    lock: StrPath | LockResult,
    output_dir: StrPath,
    *,
    fmt: ExportFormat = "parquet",
    allow_noncommercial: bool = False,
    croissant: bool = True,
    paper_kit: bool = False,
    include_files: bool = False,
) -> ExportResult:
    """Export a verified, license-gated snapshot into a directory, and wait for it.

    Args:
        lock: Path or `LockResult` for the snapshot lockfile.
        output_dir: Destination directory for exported files.
        fmt: File format, `"parquet"` or `"csv"`.
        allow_noncommercial: Whether noncommercial rows may be exported.
        croissant: Whether to emit Croissant 1.1 `croissant.json`.
        paper_kit: Whether to emit `references.bib` and `data_availability.md`.
        include_files: Whether to materialize verified structure and artifact
            files (such as `.cif.gz` for `rcsb.files`) under `files/`.

    Returns:
        The `ExportResult`.

    Raises:
        SyncCallInEventLoopError: If called on one of provsnap's own
            event-loop threads; await `provsnap.aio.export` there instead.
        ProvsnapError: The one failure, never a group.
    """
    return run_blocking(
        lambda: export_async(
            lock,
            output_dir,
            fmt=fmt,
            allow_noncommercial=allow_noncommercial,
            croissant=croissant,
            paper_kit=paper_kit,
            include_files=include_files,
        )
    )
