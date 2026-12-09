# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `verify` run: a lock's content checked against the local store.

`verify_run` reads the lock that the user gave through the descriptor walk
of `provsnap._engine.inputs` and the strict lock reader. So a lock that is
not a regular file, is too large, or is not a lock fails before anything
else, as the user's input, exit 2. With an expected ID, a lock of another
snapshot fails with `verify.unexpected_id`, exit 4, before the store opens.
It imports no adapter and sends no request: every digest is computed from
the store alone (ADR 0088).

It opens the store for reading, which creates no store, and checks what the
lock's `content` names, as ADR 0088 has it:

- Each pinned artifact: the blobs whose content has its digest are found
  through the catalog. With none, or none whose file lies in the store, it
  is `absent`; otherwise each file is read through the blob store, which
  hashes it, and a wrong size or digest is a `mismatch`,
  `store.blob_mismatch` (ADR 0072).
- Each record set's table, under the record-set digest computed from its
  entry in `content` and its license root in `licensing`: with no file it
  is `absent`, and a table that fails its verification is a `mismatch`
  with that verification's code.

Then the retrieval manifest that `context` names, when the store holds it:
bytes over the bound of a manifest, or whose SHA-256 or row count is not the
lock's, or that the manifest's reader refuses, are a `mismatch`,
`store.manifest_mismatch`. Each blob that a row of the manifest lists and
whose content is no pinned artifact's, which that artifact's item covers,
an observed response or a planning read, is then found by its `raw_sha256`
and checked as a pinned artifact's is. The absence of the manifest, or of a
blob that only the manifest names, is reported and changes no exit, so a
lock written on another machine verifies against a complete store (ADR
0088).

The report lists every item. When any item mismatches, the run raises the
one error that ADR 0070 ranks first among the failures, exit 4; when none
mismatches and an item that `content` names is absent, `verify.absent`,
exit 5. The error carries the report as its `report` attribute, set after
it is made, so that every error class can still be made from its message
alone, and `copy.copy` keeps it. A missing store root leaves every item
absent, and a missing catalog every blob, since only the catalog maps a
content digest to a blob; the report's notice then names the store's
location and `provsnap store rebuild`.
"""

import os
import sys
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final

import pyarrow as pa
from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core.errors import (
    DataError,
    IntegrityError,
    ProvsnapError,
    UnexpectedSnapshotIdError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.lock import Lock, RetrievalManifest
from provsnap._core.manifest import ManifestRow
from provsnap._core.manifest import read_manifest as parse_manifest
from provsnap._core.merkle import record_set_digest
from provsnap._core.reader import read_lock
from provsnap._engine.groups import GROUP_MESSAGE, one_error
from provsnap._engine.inputs import read_lock_file, user_input
from provsnap._engine.settings import read_settings
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.blobs import StoreBlobs
from provsnap._store.disk import Access
from provsnap._store.errors import BlobMismatchError, ManifestMismatchError
from provsnap._store.files import StoreFiles
from provsnap._store.snapshots import manifest_agrees, read_manifest
from provsnap._store.store import ReadStore, RunOptions, open_read
from provsnap._store.tables import ParquetTableStore

__all__ = [
    "REPORT_ATTRIBUTE",
    "ItemKind",
    "ItemStatus",
    "VerifiedItem",
    "VerifyReport",
    "read_table_run",
    "report_of",
    "verify_run",
]

REPORT_ATTRIBUTE: Final = "report"
"""The attribute that holds the report on the error that `verify` raises."""

REBUILD_COMMAND: Final = "provsnap store rebuild"
"""The command that restores a store's catalog from its files."""

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""


class ItemKind(StrEnum):
    """What one item of a report is."""

    ARTIFACT = "artifact"
    """A pinned artifact that `content` names, by its name."""

    TABLE = "table"
    """A record set's table, by the record set's name."""

    MANIFEST = "manifest"
    """The retrieval manifest that `context` names, by its filename."""

    BLOB = "blob"
    """A blob that only the manifest lists, by its redacted URL."""


class ItemStatus(StrEnum):
    """What the store holds of one item."""

    OK = "ok"
    """The store holds it, and it is what the lock names."""

    ABSENT = "absent"
    """The store does not hold it."""

    MISMATCH = "mismatch"
    """The store holds something under its name that is not what the lock names."""


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedItem:
    """One item of a report.

    Attributes:
        kind: What the item is.
        name: The artifact's name, the record set's name, the manifest's
            filename, or the blob's URL in redacted form.
        digest: The artifact's `content_sha256`, the record-set digest, the
            manifest's SHA-256, or the blob's `raw_sha256`.
        status: What the store holds of it.
        code: The code of the error that a mismatch raised, or `None`.
    """

    kind: ItemKind
    name: str
    digest: str
    status: ItemStatus
    code: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifyReport:
    """What `verify` found, item by item.

    Attributes:
        snapshot_id: The lock's snapshot ID.
        store: The store's location.
        items: Every item: the pinned artifacts, the tables, the manifest,
            and the blobs that only the manifest names, in that order.
        notices: Each notice of the run, in order.
    """

    snapshot_id: str
    store: Path
    items: tuple[VerifiedItem, ...]
    notices: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """Whether no item mismatches and no item that `content` names is absent."""
        return not any(
            item.status is ItemStatus.MISMATCH
            or (item.status is ItemStatus.ABSENT and item.kind in _CONTENT)
            for item in self.items
        )


_CONTENT: Final = frozenset({ItemKind.ARTIFACT, ItemKind.TABLE})


def report_of(error: BaseException) -> VerifyReport | None:
    """Return the report that a `verify` error carries.

    Args:
        error: What `verify` raised.

    Returns:
        Its report, or `None` when it carries none.
    """
    report = getattr(error, REPORT_ATTRIBUTE, None)
    return report if isinstance(report, VerifyReport) else None


async def verify_run(
    lock: Path,
    *,
    environ: Mapping[str, str],
    expect_id: str | None = None,
    run_options: RunOptions | None = None,
    notice: Notice | None = None,
) -> VerifyReport:
    """Verify a lock against the local store: the coroutine of `provsnap verify`.

    Args:
        lock: The lock's path, as the user gave it.
        environ: The environment, from which the settings and the store's
            location are read.
        expect_id: The snapshot ID that the lock must have, or `None`.
        run_options: How the store is opened, or `None` for the defaults.
        notice: What each notice is handed to as it happens; `None` for
            nothing.

    Returns:
        The report, when every item that `content` names is in the store and
        none mismatches.

    Raises:
        InputFileRefusedError: If the lock is refused, or does not exist.
        ProvsnapError: A data error of the lock with the origin `user_input`,
            such as `lock.too_large`.
        UnexpectedSnapshotIdError: If the lock's snapshot ID is not
            `expect_id`, before the store opens.
        IntegrityError: The error that ranks first when an item mismatches,
            carrying the report.
        VerifyAbsentError: When nothing mismatches and an item that
            `content` names is absent, carrying the report.
        StoreError: If the store cannot be read.
    """
    with user_input():
        data = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(data))
    if expect_id is not None and parsed.snapshot_id != expect_id:
        msg = f"the lock's snapshot ID is {parsed.snapshot_id}, not the one expected"
        raise UnexpectedSnapshotIdError(msg)
    settings = read_settings(environ)
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    async with open_read(
        environ,
        platform=sys.platform,
        home=resolve_home_if_needed(environ, platform=sys.platform),
        access=Access(user=os.geteuid(), shared=settings.store_shared),
        clock=SystemClock(),
        notice=hand_on,
        options=run_options,
    ) as store:
        checks = _Checks(parsed, store)
        if store.files is None:
            hand_on(
                f"no store lies at {store.location}, so every item is absent;"
                f" {REBUILD_COMMAND} restores a store's catalog from its files"
            )
        elif store.catalog is None:
            hand_on(
                f"the store at {store.location} has no catalog, so no blob can be"
                f" found; {REBUILD_COMMAND} restores it from the store's files"
            )
        await checks.run()
    report = VerifyReport(
        snapshot_id=parsed.snapshot_id,
        store=store.location,
        items=tuple(checks.items),
        notices=tuple(notices),
    )
    failure = _failure(checks, report)
    if failure is not None:
        vars(failure)[REPORT_ATTRIBUTE] = report
        raise failure
    return report


async def read_table_run(  # noqa: PLR0913 - mirrors `verify_run` with table options
    lock: Path,
    record_set: str,
    *,
    environ: Mapping[str, str],
    store: Path | None = None,
    verify: bool = True,
    run_options: RunOptions | None = None,
) -> pa.Table:
    """Read one verified record-set table named in a lock from the local store.

    Validates the lock through `read_lock`, resolves `record_set` to its
    content-addressed `TableRecord`, and loads the Parquet table in a single
    open pass (ADR 0086, ADR 0094).

    Args:
        lock: The lock's path.
        record_set: The full record-set name (for example `"rcsb.entries"`).
        environ: The environment from which settings and store location are
            read.
        store: Optional path to a store directory, overriding `PROVSNAP_HOME`.
        verify: Whether to verify every row hash, sort order, count, and both
            Merkle roots against the lock before returning the table.
        run_options: How the store is opened, or `None` for the defaults.

    Returns:
        The record set as a `pyarrow.Table`.

    Raises:
        UsageError: If `record_set` is not a nonempty string, `verify` is not
            a `bool`, or the lock holds no record set of that name.
        InputFileRefusedError: If the lockfile is refused or missing.
        VerifyAbsentError: If the store or the table file is absent.
        IntegrityError: If `verify` is true and the stored table disagrees
            with the lock or fails its checksums.
        StoreError: If the store cannot be read.
    """
    if type(record_set) is not str or not record_set:
        msg = "a record-set name must be a non-empty string"
        raise UsageError(msg)
    if type(verify) is not bool:
        msg = "verify must be a bool"
        raise UsageError(msg)
    with user_input():
        data = await read_lock_file(lock)
        parsed = await to_thread.run_sync(lambda: read_lock(data))
    expected: TableRecord | None = None
    for entry, licensed in zip(
        parsed.content.record_sets,
        parsed.licensing.record_sets,
        strict=True,
    ):
        if entry.name == record_set:
            digest = record_set_digest(
                entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
            )
            expected = TableRecord(
                digest=digest,
                name=entry.name,
                records=entry.records,
                schema_sha256=entry.schema_sha256,
                root_sha256=entry.root_sha256,
                license_root_sha256=licensed.license_root_sha256,
            )
            break
    if expected is None:
        available = ", ".join(entry.name for entry in parsed.content.record_sets)
        msg = (
            f"the lock {parsed.snapshot_id} holds no such record set"
            f" (available: {available or 'none'})"
        )
        raise UsageError(msg)
    effective_env = dict(environ)
    if store is not None:
        resolved_store = await to_thread.run_sync(store.resolve)
        effective_env["PROVSNAP_HOME"] = str(resolved_store)
    settings = read_settings(effective_env)
    async with open_read(
        effective_env,
        platform=sys.platform,
        home=resolve_home_if_needed(effective_env, platform=sys.platform),
        access=Access(user=os.geteuid(), shared=settings.store_shared),
        clock=SystemClock(),
        notice=lambda _: None,
        options=run_options,
    ) as opened:
        if opened.files is None:
            msg = (
                f"no store lies at {opened.location}, so the table of"
                f" {expected.name} is absent"
            )
            raise VerifyAbsentError(msg)
        tables = ParquetTableStore(opened.files)
        table = await tables.load_table(
            expected.digest, expected=expected, verify=verify
        )
    if table is None:
        msg = f"the store at {opened.location} lacks the table of {expected.name}"
        raise VerifyAbsentError(msg)
    return table


@dataclass(slots=True)
class _Checks:
    """The checks of one lock against one open store, and what they found."""

    lock: Lock
    store: ReadStore
    items: list[VerifiedItem] = field(default_factory=list)
    mismatches: list[ProvsnapError] = field(default_factory=list)

    async def run(self) -> None:
        """Check every item, in the report's order."""
        files = self.store.files
        tables = None if files is None else ParquetTableStore(files)
        for artifact in self.lock.content.artifacts:
            await self._artifact(artifact.name, artifact.content_sha256)
        entries = zip(
            self.lock.content.record_sets,
            self.lock.licensing.record_sets,
            strict=True,
        )
        for entry, licensed in entries:
            digest = record_set_digest(
                entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
            )
            expected = TableRecord(
                digest=digest,
                name=entry.name,
                records=entry.records,
                schema_sha256=entry.schema_sha256,
                root_sha256=entry.root_sha256,
                license_root_sha256=licensed.license_root_sha256,
            )
            await self._table(tables, expected)
        named = self.lock.context.retrieval_manifest
        if named is not None:
            await self._manifest(named)

    async def _artifact(self, name: str, content_sha256: str) -> None:
        files, blobs = self.store.files, self.store.blobs
        catalog = self.store.catalog
        if files is None or blobs is None or catalog is None:
            self._add(ItemKind.ARTIFACT, name, content_sha256, None)
            return
        rows = await catalog.blobs_with_content(content_sha256)
        present = [
            row.raw_sha256 for row in rows if await _present(files, row.raw_sha256)
        ]
        if not present:
            self._add(ItemKind.ARTIFACT, name, content_sha256, None)
            return
        failure: ProvsnapError | None = None
        for raw in present:
            found = await _blob_failure(blobs, raw)
            failure = failure or found
        self._add(ItemKind.ARTIFACT, name, content_sha256, failure, present=True)

    async def _table(
        self, tables: ParquetTableStore | None, expected: TableRecord
    ) -> None:
        if tables is None:
            self._add(ItemKind.TABLE, expected.name, expected.digest, None)
            return
        try:
            record = await tables.verify_table(expected.digest, expected=expected)
        except (IntegrityError, DataError) as error:
            self._add(
                ItemKind.TABLE, expected.name, expected.digest, error, present=True
            )
            return
        self._add(
            ItemKind.TABLE,
            expected.name,
            expected.digest,
            None,
            present=record is not None,
        )

    async def _manifest(self, named: RetrievalManifest) -> None:
        files = self.store.files
        if files is None:
            self._add(ItemKind.MANIFEST, named.name, named.sha256, None)
            return
        try:
            data = await read_manifest(files.root, self.lock.snapshot_id, named.name)
        except ManifestMismatchError as error:
            self._add(ItemKind.MANIFEST, named.name, named.sha256, error, present=True)
            return
        if data is None:
            self._add(ItemKind.MANIFEST, named.name, named.sha256, None)
            return
        refused: ManifestMismatchError | None = None
        rows: tuple[ManifestRow, ...] = ()
        if not manifest_agrees(data, named):
            msg = "the snapshot's retrieval manifest is not the one that its lock names"
            refused = ManifestMismatchError(msg)
        else:
            try:
                rows = await to_thread.run_sync(lambda: parse_manifest(data, named))
            except IntegrityError as error:
                msg = (
                    "the snapshot's retrieval manifest is refused by its reader:"
                    f" {error}"
                )
                refused = ManifestMismatchError(msg)
        if refused is not None:
            self._add(
                ItemKind.MANIFEST, named.name, named.sha256, refused, present=True
            )
            return
        self._add(ItemKind.MANIFEST, named.name, named.sha256, None, present=True)
        # A blob whose content is a pinned artifact's is that artifact's item,
        # present or not.
        pinned = {artifact.content_sha256 for artifact in self.lock.content.artifacts}
        listed: dict[str, str] = {}
        for row in rows:
            if row.content_sha256 not in pinned:
                listed.setdefault(row.raw_sha256, row.url)
        for raw, url in sorted(listed.items()):
            await self._listed_blob(url, raw)

    async def _listed_blob(self, url: str, raw: str) -> None:
        files, blobs = self.store.files, self.store.blobs
        if files is None or blobs is None or not await _present(files, raw):
            self._add(ItemKind.BLOB, url, raw, None)
            return
        failure = await _blob_failure(blobs, raw)
        self._add(ItemKind.BLOB, url, raw, failure, present=True)

    def _add(
        self,
        kind: ItemKind,
        name: str,
        digest: str,
        failure: ProvsnapError | None,
        *,
        present: bool = False,
    ) -> None:
        if failure is not None:
            status = ItemStatus.MISMATCH
            self.mismatches.append(failure)
        else:
            status = ItemStatus.OK if present else ItemStatus.ABSENT
        self.items.append(
            VerifiedItem(
                kind=kind,
                name=name,
                digest=digest,
                status=status,
                code=None if failure is None else failure.code,
            )
        )


async def _present(files: StoreFiles, raw: str) -> bool:
    return await to_thread.run_sync(lambda: files.blob_size(raw)) is not None


async def _blob_failure(blobs: StoreBlobs, raw: str) -> ProvsnapError | None:
    # Reads the blob whole, hashing it; its mismatch is the item's failure.
    try:
        chunks: AsyncGenerator[bytes] = blobs.read_blob(raw)
        async with aclosing(chunks) as reading:
            async for _ in reading:
                pass
    except BlobMismatchError as error:
        return error
    return None


def _failure(checks: _Checks, report: VerifyReport) -> BaseException | None:
    # The one error to raise: the first in the order of ADR 0070 among the
    # mismatches and, when an item of `content` is absent, `verify.absent`.
    absent = [
        item
        for item in report.items
        if item.status is ItemStatus.ABSENT and item.kind in _CONTENT
    ]
    failures: list[ProvsnapError] = list(checks.mismatches)
    if absent:
        count = len(absent)
        msg = (
            f"the store lacks {count} {'item' if count == 1 else 'items'} that the"
            " lock's content names"
        )
        failures.append(VerifyAbsentError(msg))
    if not failures:
        return None
    if len(failures) == 1:
        return failures[0]
    return one_error(BaseExceptionGroup(GROUP_MESSAGE, failures))
