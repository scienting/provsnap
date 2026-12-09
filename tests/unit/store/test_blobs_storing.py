# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for storing a file: an API body, or a download's promotion with its heal.

A file enters the store in four steps: written in `tmp/`, made read-only and
synced, renamed into place, and made durable in each directory on its path
(ADR 0037). A finished download is checked first, its length and then its
second pass (ADR 0072), and a file that already has the digest's name is
read through the hashing reader and healed when it fails (ADR 0072). A
recording disk around the system's own checks the order of the calls and
which file each sync reached, and injects the system's failures; the store
checker, the store's independent witness, checks what the tests leave.
"""

import contextlib
import errno
import gzip
import hashlib
import itertools
import os
import random
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from anyio import from_thread, to_thread
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from fakes.disk import Call, Fail, Run, ScriptedDisk, Step
from provsnap._core.artifacts import content_sha256
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, InvalidGzipError, Origin, UpstreamError
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import GroupPolicy, Host, HostKind, ResumeRule
from provsnap._net.urls import ParsedUrl, parse_url
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    NotModified,
    Promoted,
    RevalidationRow,
)
from provsnap._store.blobs import StoreBlobs, StoreDownloadOfRun
from provsnap._store.disk import Access, Disk, SystemDisk
from provsnap._store.errors import BlobMismatchError, NoSpaceError, StoreUnusableError
from provsnap._store.layout import HOME_VARIABLE, TMP, blob_path
from provsnap._store.store import RunOptions, RunStore, open_run
from storecheck import Temporary, check_store

pytestmark = pytest.mark.anyio

SEED = 20261203
CHUNK = 7
FILES = "files.example.org"
NEVER = "never.example.org"
POLICY = GroupPolicy(
    name="files",
    hosts=(
        Host(host=FILES, kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG),
        Host(host=NEVER, kind=HostKind.FILE, resume=ResumeRule.NEVER),
    ),
    rate=1.0,
    connections=2,
)
STRONG = '"v1"'
WEAK = 'W/"v1"'
PLAIN = b"a file of the store, stored as it was served\n"
CONTENT = b"a table of records\n" * 20
PACKED = gzip.compress(CONTENT, mtime=0)
BROKEN = PACKED[:-4]


def _apart(prefix: bytes) -> bytes:
    # Bytes whose two fan-out directories have names apart from each other,
    # so that a recorded call names one of them alone.
    for count in itertools.count():
        data = prefix + str(count).encode()
        hexes = hashlib.sha256(data).hexdigest()
        if hexes[:2] != hexes[2:4]:
            return data
    raise AssertionError  # pragma: no cover - the count has no end


ORDERED = _apart(b"a file whose directories are named apart: ")


def url(path: str, host: str = FILES) -> ParsedUrl:
    """Parse a URL on one of the policy's hosts.

    Args:
        path: The path.
        host: The host.

    Returns:
        The URL.
    """
    return parse_url(f"https://{host}{path}", POLICY.origins)


A = url("/a.bin")


def head_of(
    target: ParsedUrl,
    data: bytes,
    *,
    etag: str | None = STRONG,
    final: ParsedUrl | None = None,
) -> FileHead:
    """Give the head of a 200 that serves a whole file.

    Args:
        target: The request's URL.
        data: The file.
        etag: Its ETag, or `None`.
        final: The URL that answered after a redirect, or `None` for the
            request's own.

    Returns:
        The head.
    """
    answered = target if final is None else final
    return FileHead(url_sha256=url_sha256(answered.text), length=len(data), etag=etag)


def downloaded(head: FileHead, data: bytes) -> Downloaded:
    """Give what a download returns for a whole file.

    Args:
        head: The head that began it.
        data: The file.

    Returns:
        The download's result.
    """
    return Downloaded(
        raw_sha256=digest(data),
        head=head,
        content_encoding=ContentEncoding.IDENTITY,
        attempts=1,
        restarts=0,
    )


def record(data: bytes, content: bytes | None = None) -> BlobRecord:
    """Give a blob's record.

    Args:
        data: The blob's bytes.
        content: Its content, when it is gzip.

    Returns:
        The record.
    """
    return BlobRecord(
        raw_sha256=digest(data),
        size=len(data),
        content_sha256=digest(data if content is None else content),
    )


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
    disk: Disk = field(default_factory=SystemDisk)
    source: random.Random = field(default_factory=lambda: random.Random(SEED))  # noqa: S311 - names, not secrets

    @property
    def location(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def run(self) -> AbstractAsyncContextManager[RunStore]:
        """Open one run on the store.

        Returns:
            The run's context.
        """
        return open_run(
            {HOME_VARIABLE: str(self.location)},
            platform="linux",
            home=self.base,
            access=Access(user=os.geteuid()),
            clock=FakeClock(),
            source=self.source,
            notice=lambda notice: notice,
            options=RunOptions(disk=self.disk, chunk_size=CHUNK),
        )

    def blob(self, raw_sha256: str) -> Path:
        """Give the path of a blob's file.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            The path.
        """
        return self.location / blob_path(raw_sha256)

    def temporaries(self) -> list[str]:
        """List the names in `tmp/`.

        Returns:
            The names, sorted.
        """
        return sorted(entry.name for entry in (self.location / TMP).iterdir())

    def rewrite(self, path: Path, data: bytes) -> None:
        """Change a file as something outside the store could.

        Args:
            path: The file.
            data: Its new bytes.
        """
        mode = path.stat().st_mode & 0o777
        path.chmod(0o600)
        path.write_bytes(data)
        path.chmod(mode)


class _RunFailedError(UpstreamError):
    """An upstream error that ends a run in a test."""


@asynccontextmanager
async def failing(place: Place) -> AsyncGenerator[RunStore]:
    """Run a run that ends by an error once its block ends.

    Args:
        place: The store's place.

    Yields:
        The run's store.
    """
    with contextlib.suppress(_RunFailedError):
        async with place.run() as run:
            yield run
            msg = "the test's run failed"
            raise _RunFailedError(msg, status=503)


async def write(download: StoreDownloadOfRun, data: bytes, head: FileHead) -> None:
    """Start a download's partial over and write a file into it, as a download does.

    Args:
        download: The store's side of the download.
        data: The bytes.
        head: The head to start over with.
    """
    sink = download.sink

    def run() -> None:
        sink.start_over(head)
        sink.append(data)

    await to_thread.run_sync(run)


async def fetch(
    store: StoreBlobs, target: ParsedUrl, data: bytes, head: FileHead | None = None
) -> Promoted:
    """Download a whole file into the store and promote it.

    Args:
        store: The blob store.
        target: The request's URL.
        data: The file.
        head: The head of its 200; one from the request's own URL with a
            strong ETag by default.

    Returns:
        What the promotion returned.
    """
    served = head_of(target, data) if head is None else head
    async with store.open_download(target, policy=POLICY) as download:
        await write(download, data, served)
        return await download.promote(downloaded(served, data))


async def read(store: StoreBlobs, raw_sha256: str) -> bytes:
    """Read a whole blob.

    Args:
        store: The blob store.
        raw_sha256: The blob's digest string.

    Returns:
        Its bytes.
    """
    async with aclosing(store.read_blob(raw_sha256)) as chunks:
        return b"".join([chunk async for chunk in chunks])


def flipped(data: bytes) -> bytes:
    """Change the middle byte of some bytes, keeping their length.

    Args:
        data: The bytes.

    Returns:
        The changed bytes.
    """
    middle = len(data) // 2
    return data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1 :]


def _inode(path: Path) -> tuple[int, int]:
    status = path.stat()
    return status.st_dev, status.st_ino


def _index(calls: list[Call], step: Step, name: str) -> int:
    (found,) = [
        index
        for index, call in enumerate(calls)
        if call.step is step and call.name == name
    ]
    return found


@pytest.mark.parametrize("kind", ["download", "body"])
async def test_a_file_is_synced_before_its_rename_and_its_directories_after(
    tmp_path: Path, kind: str
) -> None:
    """The file's mode is set and the file synced before the rename, the names after."""
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    raw = digest(ORDERED)
    hexes = raw.removeprefix("sha256:")
    async with place.run() as run:
        store = run.blobs
        if kind == "download":
            head = head_of(A, ORDERED)
            async with store.open_download(A, policy=POLICY) as download:
                await write(download, ORDERED, head)
                start = len(disk.calls)
                await download.promote(downloaded(head, ORDERED))
        else:
            start = len(disk.calls)
            await store.put_body(ORDERED, ContentEncoding.IDENTITY)
        every = disk.calls
        calls = every[start:]
    (temporary,) = {
        call.name for call in calls if call.step is Step.RENAME and call.target == hexes
    }
    assert temporary is not None
    blob = place.blob(raw)
    second, first = blob.parent, blob.parent.parent
    # The file's own calls, from its creation on: its mode is set after its
    # last write and before its sync, and never again before its rename.
    own = [
        call.step
        for call in every
        if call.name == temporary
        and call.step in {Step.WRITE, Step.SET_MODE, Step.SYNC, Step.RENAME}
    ]
    sync_at, rename_at = own.index(Step.SYNC), own.index(Step.RENAME)
    last_write = max(index for index, step in enumerate(own) if step is Step.WRITE)
    assert Step.SET_MODE in own[last_write:sync_at]
    assert own[sync_at + 1 : rename_at] == []
    assert own.count(Step.SYNC) == 1
    sync_file = _index(calls, Step.SYNC, temporary)
    rename = _index(calls, Step.RENAME, temporary)
    sync_second = _index(calls, Step.SYNC, second.name)
    sync_first = _index(calls, Step.SYNC, first.name)
    sync_blobs = _index(calls, Step.SYNC, "sha256")
    assert sync_file < rename < sync_second < sync_first < sync_blobs
    # Each sync reached its own file: the file renamed into place, the blob's
    # directory, and the parent of each directory created on the way.
    assert calls[sync_file].file == _inode(blob)
    assert calls[sync_second].file == _inode(second)
    assert calls[sync_first].file == _inode(first)
    assert calls[sync_blobs].file == _inode(first.parent)
    assert blob.stat().st_mode & 0o777 == 0o444
    assert check_store(place.location, root_created=True) == []


async def test_a_blob_truncated_after_its_rename_is_absent_and_then_replaced(
    tmp_path: Path,
) -> None:
    """A blob cut short is absent, and the next promotion of its digest replaces it."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    async with place.run() as run:
        await fetch(run.blobs, A, PLAIN)
    place.rewrite(place.blob(raw), PLAIN[: len(PLAIN) // 2])
    async with place.run() as run:
        store = run.blobs
        assert not await store.has_blob(raw)
        assert await fetch(store, A, PLAIN) == Promoted(blob=record(PLAIN), healed=True)
        assert await read(store, raw) == PLAIN
    assert check_store(place.location, root_created=True) == []


async def test_a_changed_byte_is_healed_by_a_fresh_download(tmp_path: Path) -> None:
    """A blob that fails its read is replaced by the next download of its file."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    async with place.run() as run:
        store = run.blobs
        await fetch(store, A, PLAIN)
        place.rewrite(place.blob(raw), flipped(PLAIN))
        message = (
            f"the blob {raw} does not hash to its name: its bytes hash to"
            f" {digest(flipped(PLAIN))}"
        )
        with raises_exactly(BlobMismatchError, message):
            await read(store, raw)
    assert check_store(place.location, root_created=True) != []
    async with place.run() as run:
        store = run.blobs
        assert await fetch(store, A, PLAIN) == Promoted(blob=record(PLAIN), healed=True)
        assert await read(store, raw) == PLAIN
    assert check_store(place.location, root_created=True) == []


async def test_a_promotion_keeps_a_whole_blob_and_drops_its_partial(
    tmp_path: Path,
) -> None:
    """A blob that passes its read stays, and the new partial goes from `tmp/`.

    The blob's directory is synced all the same, before the row is written,
    since a run killed after its rename may not have synced the name.
    """
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    blob = place.blob(digest(PLAIN))
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        before = _inode(blob)
        start = len(disk.calls)
        assert await fetch(store, A, PLAIN) == Promoted(
            blob=record(PLAIN), healed=False
        )
        calls = disk.calls[start:]
        assert _inode(blob) == before
        assert place.temporaries() == []
    (removal,) = [
        index
        for index, call in enumerate(calls)
        if call.step is Step.REMOVE and (call.name or "").startswith("partial-")
    ]
    synced = [
        call.file
        for call in calls[removal:]
        if call.step is Step.SYNC and call.name == blob.parent.name
    ]
    assert synced == [_inode(blob.parent)]


async def test_a_partial_changed_after_its_download_fails_its_second_pass(
    tmp_path: Path,
) -> None:
    """The second pass reads the partial again, and refuses bytes that changed."""
    place = Place(tmp_path)
    head = head_of(A, PLAIN)
    changed = flipped(PLAIN)
    async with failing(place) as run:
        store = run.blobs
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, PLAIN, head)
            (name,) = place.temporaries()
            place.rewrite(place.location / TMP / name, changed)
            message = (
                f"the file downloaded as {digest(PLAIN)} hashes to {digest(changed)}"
                " when it is read again before its promotion"
            )
            with raises_exactly(BlobMismatchError, message):
                await download.promote(downloaded(head, PLAIN))
        # Whole and wrong, the partial goes with its row, though the run
        # fails and its head could resume.
        assert place.temporaries() == []
        assert await store.catalog.partials(url_sha256(A.text)) == ()
        assert not await store.has_blob(digest(PLAIN))
        assert not await store.has_blob(digest(changed))
    assert check_store(place.location, root_created=True) == []


async def test_a_partial_of_another_length_fails_and_names_the_download(
    tmp_path: Path,
) -> None:
    """A partial that does not hold its head's length is refused and removed."""
    place = Place(tmp_path)
    head = head_of(A, PLAIN)
    async with failing(place) as run:
        store = run.blobs
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, PLAIN[:-1], head)
            message = (
                f"the partial file of the download of {digest(PLAIN)} holds"
                f" {len(PLAIN) - 1} bytes, not the {len(PLAIN)} bytes that its head"
                " declared"
            )
            with raises_exactly(BlobMismatchError, message):
                await download.promote(downloaded(head, PLAIN))
        assert place.temporaries() == []
        assert await store.catalog.partials(url_sha256(A.text)) == ()


def _gzip_message(data: bytes) -> str:
    with pytest.raises(InvalidGzipError) as caught:
        content_sha256([data])
    return str(caught.value)


async def test_a_gzip_body_is_stored_as_served_and_recorded_as_gzip(
    tmp_path: Path,
) -> None:
    """A gzip body keeps its bytes as served, and the catalog records `gzip`."""
    place = Place(tmp_path)
    async with place.run() as run:
        store = run.blobs
        promoted = await store.put_body(PACKED, ContentEncoding.GZIP)
        assert promoted == Promoted(blob=record(PACKED, CONTENT), healed=False)
        assert await store.catalog.encodings(digest(PACKED)) == {ContentEncoding.GZIP}
        await store.put_body(PACKED, ContentEncoding.IDENTITY)
        assert await store.catalog.encodings(digest(PACKED)) == {
            ContentEncoding.GZIP,
            ContentEncoding.IDENTITY,
        }
    assert place.blob(digest(PACKED)).read_bytes() == PACKED
    assert check_store(place.location, root_created=True) == []


async def test_a_gzip_body_that_the_decoder_rejects_is_upstream_data(
    tmp_path: Path,
) -> None:
    """A gzip body that the decoder rejects is upstream data; nothing is written."""
    place = Place(tmp_path)
    async with place.run() as run:
        caught: list[InvalidGzipError] = []
        with raises_exactly(InvalidGzipError, _gzip_message(BROKEN)):
            try:
                await run.blobs.put_body(BROKEN, ContentEncoding.GZIP)
            except InvalidGzipError as error:
                caught.append(error)
                raise
        assert caught[0].origin is Origin.UPSTREAM
        assert place.temporaries() == []
        assert not place.blob(digest(BROKEN)).exists()


async def test_a_gzip_download_that_the_decoder_rejects_is_upstream_data(
    tmp_path: Path,
) -> None:
    """A gzip file that the second pass rejects is upstream data, and goes whole."""
    place = Place(tmp_path)
    head = head_of(A, BROKEN)
    async with failing(place) as run:
        store = run.blobs
        caught: list[InvalidGzipError] = []
        with raises_exactly(InvalidGzipError, _gzip_message(BROKEN)):
            try:
                await fetch(store, A, BROKEN, head)
            except InvalidGzipError as error:
                caught.append(error)
                raise
        assert caught[0].origin is Origin.UPSTREAM
        assert place.temporaries() == []
        assert await store.catalog.partials(url_sha256(A.text)) == ()


def _partial_named(name: str | None) -> bool:
    return name is not None and name.startswith("partial-")


@pytest.mark.parametrize(
    ("host", "kept"), [(NEVER, False), (FILES, True)], ids=["never", "resumes"]
)
async def test_a_full_disk_at_a_partials_write_fails_with_no_space(
    tmp_path: Path, host: str, *, kept: bool
) -> None:
    """`ENOSPC` at the third write of a partial is `store.no_space`, and stores no blob.

    A partial that a later run could resume is kept by the failed run; any
    other leaves `tmp/` empty (ADR 0075).
    """
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    target = url("/a.bin", host)
    head = head_of(target, PLAIN)
    disk.on(Step.WRITE, Fail(errno.ENOSPC), nth=3, match=_partial_named)
    async with failing(place) as run:
        store = run.blobs
        async with store.open_download(target, policy=POLICY) as download:
            (name,) = place.temporaries()
            message = (
                f"the store's tmp/{name} cannot be written: the disk has no room"
                " (ENOSPC)"
            )
            with raises_exactly(NoSpaceError, message):
                await write(download, PLAIN, head)
    assert not place.blob(digest(PLAIN)).exists()
    assert place.temporaries() == ([name] if kept else [])
    temporaries = (Temporary.PARTIAL,) if kept else ()
    assert check_store(place.location, temporaries=temporaries, root_created=True) == []


async def test_a_full_disk_at_a_bodys_write_fails_with_no_space(tmp_path: Path) -> None:
    """`ENOSPC` at the write of an API body is `store.no_space`, and empties `tmp/`."""
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    disk.on(
        Step.WRITE,
        Fail(errno.ENOSPC),
        match=lambda name: name is not None and name.startswith("put-"),
    )
    async with failing(place) as run:
        # The body's file takes the next name that the seeded source draws.
        probe = random.Random()  # noqa: S311 - names, not secrets
        probe.setstate(place.source.getstate())
        name = f"put-{probe.getrandbits(128):032x}"
        message = (
            f"the store's tmp/{name} cannot be written: the disk has no room (ENOSPC)"
        )
        with raises_exactly(NoSpaceError, message):
            await run.blobs.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert place.temporaries() == []
    assert not place.blob(digest(PLAIN)).exists()
    assert check_store(place.location, root_created=True) == []


async def test_a_body_needs_its_length_free(tmp_path: Path) -> None:
    """A body is refused, before a byte is written, when the disk lacks its length."""
    disk = ScriptedDisk(SystemDisk(), free_space=len(PLAIN) - 1)
    place = Place(tmp_path, disk=disk)
    message = (
        f"the store's tmp has {len(PLAIN) - 1} bytes free, fewer than the"
        f" {len(PLAIN)} bytes needed"
    )
    async with place.run() as run:
        with raises_exactly(NoSpaceError, message):
            await run.blobs.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert place.temporaries() == []


async def test_a_link_under_the_digests_name_is_refused_by_a_promotion(
    tmp_path: Path,
) -> None:
    """A promotion never renames over a link, and leaves its target as it was."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"the link's target")
    message = (
        f"the store's {blob_path(raw).as_posix()} is a link, which the store never"
        " follows"
    )
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.blob(raw).unlink()
        place.blob(raw).symlink_to(target)
        with raises_exactly(StoreUnusableError, message):
            await fetch(store, A, PLAIN)
        with raises_exactly(StoreUnusableError, message):
            await store.put_body(PLAIN, ContentEncoding.IDENTITY)
    assert target.read_bytes() == b"the link's target"
    assert place.blob(raw).is_symlink()
    # The partial that was not promoted went at the run's close.
    assert place.temporaries() == []


async def test_a_verified_partial_that_was_not_placed_goes_though_the_run_failed(
    tmp_path: Path,
) -> None:
    """A partial that passed its checks holds its whole file, which nothing resumes.

    So a failed run's close removes it with its row, as it removes any
    partial that a later run could not resume.
    """
    place = Place(tmp_path)
    raw = digest(PLAIN)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"the link's target")
    message = (
        f"the store's {blob_path(raw).as_posix()} is a link, which the store never"
        " follows"
    )
    async with failing(place) as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.blob(raw).unlink()
        place.blob(raw).symlink_to(target)
        with raises_exactly(StoreUnusableError, message):
            await fetch(store, A, PLAIN)
        assert len(place.temporaries()) == 1
    assert place.temporaries() == []
    async with place.run() as run:
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == ()


async def test_a_partial_whose_promotion_is_canceled_goes_with_its_run(
    tmp_path: Path,
) -> None:
    """A run canceled during a promotion's second pass keeps no partial.

    The partial holds its whole file, which no download resumes, so the
    canceled run's close removes it with its row.
    """
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    head = head_of(A, PLAIN)
    with anyio.CancelScope() as scope:
        # The partial's first read is the second pass's: the sink only writes.
        disk.on(
            Step.READ,
            Run(lambda: from_thread.run_sync(scope.cancel)),
            match=lambda name: name is not None and name.startswith("partial-"),
        )
        async with (
            place.run() as run,
            run.blobs.open_download(A, policy=POLICY) as download,
        ):
            await write(download, PLAIN, head)
            assert len(place.temporaries()) == 1
            await download.promote(downloaded(head, PLAIN))
    assert scope.cancelled_caught
    assert place.temporaries() == []
    assert not place.blob(digest(PLAIN)).exists()
    async with place.run() as run:
        assert await run.blobs.catalog.partials(url_sha256(A.text)) == ()


@pytest.mark.parametrize("kind", ["body", "partial"])
async def test_a_file_whose_removal_failed_is_removed_by_the_runs_close(
    tmp_path: Path, kind: str
) -> None:
    """A file that could not be removed stays open, and the run's close removes it.

    It is removed through its own descriptor, which stayed open, so the
    close of a run that returned succeeds and leaves `tmp/` empty.
    """
    disk = ScriptedDisk(SystemDisk())
    place = Place(tmp_path, disk=disk)
    prefix = "put-" if kind == "body" else "partial-"

    def named(name: str | None) -> bool:
        return name is not None and name.startswith(prefix)

    disk.on(Step.REMOVE, Fail(errno.EIO), match=named)
    async with place.run() as run:
        store = run.blobs
        if kind == "body":
            disk.on(Step.WRITE, Fail(errno.ENOSPC), match=named)
            # The body's file takes the next name that the seeded source draws.
            probe = random.Random()  # noqa: S311 - names, not secrets
            probe.setstate(place.source.getstate())
            name = f"put-{probe.getrandbits(128):032x}"
            message = (
                f"the store's tmp/{name} cannot be written: the disk has no room"
                " (ENOSPC)"
            )
            with raises_exactly(NoSpaceError, message):
                await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        else:
            head = head_of(A, PLAIN)
            message = (
                f"the partial file of the download of {digest(PLAIN)} holds"
                f" {len(PLAIN) - 1} bytes, not the {len(PLAIN)} bytes that its head"
                " declared"
            )
            async with store.open_download(A, policy=POLICY) as download:
                await write(download, PLAIN[:-1], head)
                with raises_exactly(BlobMismatchError, message):
                    await download.promote(downloaded(head, PLAIN))
        assert len(place.temporaries()) == 1
    assert place.temporaries() == []
    removals = [call for call in disk.calls if call.step is Step.REMOVE]
    assert len([call for call in removals if named(call.name)]) == 2
    assert check_store(place.location, root_created=True) == []


@pytest.mark.parametrize(
    ("head", "revalidated"),
    [
        (head_of(A, PLAIN), True),
        (head_of(A, PLAIN, etag=WEAK), False),
        (head_of(A, PLAIN, etag=None), False),
        (head_of(A, PLAIN, final=url("/moved/a.bin")), False),
    ],
    ids=["strong", "weak", "none", "redirected"],
)
async def test_only_a_strong_etag_from_the_requests_own_url_is_kept(
    tmp_path: Path, head: FileHead, *, revalidated: bool
) -> None:
    """A promotion keeps a revalidation row only for a strong ETag from its own URL."""
    key = url_sha256(A.text)
    expected = (
        RevalidationRow(request_key=key, raw_sha256=digest(PLAIN), etag=STRONG)
        if revalidated
        else None
    )
    async with Place(tmp_path).run() as run:
        store = run.blobs
        await fetch(store, A, PLAIN, head)
        assert await store.catalog.revalidation(key) == expected


async def test_a_promotion_corrects_a_row_that_disagrees_with_its_file(
    tmp_path: Path,
) -> None:
    """The facts of the bytes just verified replace a row that disagrees with them."""
    place = Place(tmp_path)
    wrong = BlobRecord(
        raw_sha256=digest(PLAIN), size=len(PLAIN), content_sha256=digest(b"other")
    )
    async with place.run() as run:
        store = run.blobs
        await store.catalog.add_blob(wrong, ContentEncoding.IDENTITY)
        assert await fetch(store, A, PLAIN) == Promoted(
            blob=record(PLAIN), healed=False
        )
        assert await store.catalog.blob(digest(PLAIN)) == record(PLAIN)


async def test_a_download_takes_its_stored_blob_and_drops_its_partial(
    tmp_path: Path,
) -> None:
    """A 304 takes the blob that the request fetched before; its empty partial goes."""
    place = Place(tmp_path)
    async with place.run() as run:
        await fetch(run.blobs, A, PLAIN)
    async with (
        place.run() as run,
        run.blobs.open_download(A, policy=POLICY) as download,
    ):
        assert download.etag == STRONG
        assert len(place.temporaries()) == 1
        answer = NotModified(etag=STRONG, attempts=1)
        assert await download.take_stored(answer) == record(PLAIN)
        assert place.temporaries() == []


async def test_misused_downloads_and_bodies(tmp_path: Path) -> None:
    """Every misuse of a download or a body is an internal error, worded apart."""
    head = head_of(A, PLAIN)
    async with Place(tmp_path).run() as run:
        store = run.blobs
        with raises_exactly(InternalError, "expected an API body as bytes, not str"):
            await store.put_body(untyped("text"), ContentEncoding.IDENTITY)
        with raises_exactly(InternalError, "expected a ContentEncoding, not str"):
            await store.put_body(PLAIN, untyped("gzip"))
        message = "a preflight's total is a whole number of bytes, zero or more"
        with raises_exactly(InternalError, message):
            await store.preflight(-1)
        with raises_exactly(InternalError, "expected a ParsedUrl, not str"):
            async with store.open_download(untyped(A.text), policy=POLICY):
                pass
        with raises_exactly(InternalError, "expected a GroupPolicy, not NoneType"):
            async with store.open_download(A, policy=untyped(None)):
                pass
        message = "a download's unpacked size is a whole number of bytes, zero or more"
        with raises_exactly(InternalError, message):
            async with store.open_download(A, policy=POLICY, unpacked=-1):
                pass
        async with store.open_download(A, policy=POLICY) as download:
            with raises_exactly(
                InternalError,
                "expected the Downloaded that a download returned, not str",
            ):
                await download.promote(untyped("a result"))
            with raises_exactly(
                InternalError,
                "expected the NotModified that a download returned, not str",
            ):
                await download.take_stored(untyped("a result"))
            with raises_exactly(
                InternalError,
                "the download revalidated no stored blob, so it has none to take",
            ):
                await download.take_stored(NotModified(etag=STRONG, attempts=1))
            with raises_exactly(
                InternalError,
                "a download is ended once, by a promotion or by taking its stored blob",
            ):
                await download.promote(downloaded(head, PLAIN))
        with raises_exactly(
            InternalError,
            "a download is ended only while its context and its run are open",
        ):
            await download.promote(downloaded(head, PLAIN))
        message = "the partial file was promoted or removed, or its download closed"
        with raises_exactly(InternalError, message):
            await to_thread.run_sync(download.sink.held)


async def test_a_304_that_states_another_etag_is_misuse(tmp_path: Path) -> None:
    """The download takes a 304 only with the ETag it sent, so another is a defect."""
    place = Place(tmp_path)
    async with place.run() as run:
        await fetch(run.blobs, A, PLAIN)
    async with (
        place.run() as run,
        run.blobs.open_download(A, policy=POLICY) as download,
    ):
        with raises_exactly(
            InternalError,
            "a 304 to the download states another ETag than the one it sent",
        ):
            await download.take_stored(NotModified(etag='"v2"', attempts=1))


async def test_two_bodies_of_one_digest_at_once_leave_one_blob(tmp_path: Path) -> None:
    """Two stores of one body at once leave one blob, one row, and an empty `tmp/`."""
    place = Place(tmp_path)
    results: list[Promoted] = []
    async with place.run() as run:
        store = run.blobs

        async def one() -> None:
            results.append(await store.put_body(PLAIN, ContentEncoding.IDENTITY))

        async with anyio.create_task_group() as group:
            group.start_soon(one)
            group.start_soon(one)
        assert results == [Promoted(blob=record(PLAIN), healed=False)] * 2
        assert await store.catalog.blob(digest(PLAIN)) == record(PLAIN)
    assert place.temporaries() == []
    assert check_store(place.location, root_created=True) == []
