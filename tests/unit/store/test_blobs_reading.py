# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the blob store's lookups and its hashing read.

A blob is present only as a regular file of its row's size, and a link or a
directory under a digest's name is refused, never followed (ADR 0072,
ADR 0073). Every read hashes what it yields. A blob that is missing or
resized fails before its first chunk, and one that does not hash to its
name after its last. Each failure names the blob, once the blob's
revalidation rows are deleted. The tests run on the system's disk, in a fresh
directory of the test's own, through the run's store, and pin each whole
message.
"""

import os
import random
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from anyio import to_thread
from exact_errors import raises_exactly, untyped

from fakes.clock import FakeClock
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import GroupPolicy, Host, HostKind, ResumeRule
from provsnap._net.urls import parse_url
from provsnap._ports import (
    BlobRecord,
    Catalog,
    ContentEncoding,
    PartialRow,
    RevalidationRow,
)
from provsnap._store.blobs import StoreBlobs
from provsnap._store.catalog import SqliteCatalog
from provsnap._store.disk import Access, StoreRoot, SystemDisk
from provsnap._store.errors import (
    BlobMismatchError,
    StoreLockedError,
    StoreUnusableError,
)
from provsnap._store.files import StoreFiles
from provsnap._store.layout import BLOBS, HOME_VARIABLE, blob_path
from provsnap._store.store import RunOptions, RunStore, open_run
from storecheck import check_store

pytestmark = pytest.mark.anyio

SEED = 20261203
CHUNK = 7
"""A chunk smaller than every blob of these tests, so each read takes several."""

PLAIN = b"a file of the store, read in chunks of seven bytes\n"
OTHER = b"another file of the store\n"
FILES = "files.example.org"
POLICY = GroupPolicy(
    name="files",
    hosts=(Host(host=FILES, kind=HostKind.FILE, resume=ResumeRule.STRONG_ETAG),),
    rate=1.0,
    connections=2,
)
URL = parse_url(f"https://{FILES}/a.bin", POLICY.origins)
STRONG = '"v1"'


@dataclass
class Place:
    """A store's place in the test's own directory, and what its runs share."""

    base: Path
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
            options=RunOptions(chunk_size=CHUNK),
        )

    def path(self, raw_sha256: str) -> Path:
        """Give the path of a blob's file.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            The path.
        """
        return self.location / blob_path(raw_sha256)

    def rewrite(self, raw_sha256: str, data: bytes) -> None:
        """Change a blob's file as something outside the store could.

        Args:
            raw_sha256: The blob's digest string.
            data: Its new bytes.
        """
        path = self.path(raw_sha256)
        path.chmod(0o600)
        path.write_bytes(data)
        path.chmod(0o444)


def flipped(data: bytes) -> bytes:
    """Change the middle byte of some bytes, keeping their length.

    Args:
        data: The bytes.

    Returns:
        The changed bytes.
    """
    middle = len(data) // 2
    return data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1 :]


async def read(store: StoreBlobs, raw_sha256: str) -> list[bytes]:
    """Read a whole blob's chunks.

    Args:
        store: The blob store.
        raw_sha256: The blob's digest string.

    Returns:
        The chunks, in order.
    """
    async with aclosing(store.read_blob(raw_sha256)) as chunks:
        return [chunk async for chunk in chunks]


async def fetch(store: StoreBlobs, data: bytes) -> None:
    """Download a file of `URL` into the store, with a strong ETag, and promote it.

    Args:
        store: The blob store.
        data: The file.
    """
    head = FileHead(url_sha256=url_sha256(URL.text), length=len(data), etag=STRONG)
    async with store.open_download(URL, policy=POLICY) as download:
        sink = download.sink

        def write() -> None:
            sink.start_over(head)
            sink.append(data)

        await to_thread.run_sync(write)
        await download.promote(
            Downloaded(
                raw_sha256=digest(data),
                head=head,
                content_encoding=ContentEncoding.IDENTITY,
                attempts=1,
                restarts=0,
            )
        )


def link_message(raw_sha256: str) -> str:
    """Give the message that refuses a link under a blob's name.

    Args:
        raw_sha256: The blob's digest string.

    Returns:
        The message.
    """
    return (
        f"the store's {blob_path(raw_sha256).as_posix()} is a link, which the store"
        " never follows"
    )


async def test_a_blob_is_found_by_either_digest_and_read_whole(tmp_path: Path) -> None:
    """A stored body is present, found by its content, and read in chunks."""
    place = Place(tmp_path)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert await store.has_blob(digest(PLAIN))
        assert await store.find_blob(digest(PLAIN)) == BlobRecord(
            raw_sha256=digest(PLAIN), size=len(PLAIN), content_sha256=digest(PLAIN)
        )
        chunks = await read(store, digest(PLAIN))
    assert b"".join(chunks) == PLAIN
    assert [len(chunk) for chunk in chunks[:-1]] == [CHUNK] * (len(chunks) - 1)
    assert check_store(place.location, root_created=True) == []


async def test_a_file_is_trusted_only_at_its_rows_size(tmp_path: Path) -> None:
    """A file of another size than its row's is absent; a file with no row is not."""
    place = Place(tmp_path)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.rewrite(digest(PLAIN), PLAIN[:-1])
        assert not await store.has_blob(digest(PLAIN))
        assert await store.find_blob(digest(PLAIN)) is None
        # A file that the catalog has no row for, as a crash between a file
        # and its row leaves one, is present at any size, but has no content
        # digest to be found by.
        path = place.path(digest(OTHER))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(OTHER)
        assert await store.has_blob(digest(OTHER))
        assert await store.find_blob(digest(OTHER)) is None
        assert b"".join(await read(store, digest(OTHER))) == OTHER


async def test_a_changed_byte_fails_after_the_last_chunk_and_names_the_blob(
    tmp_path: Path,
) -> None:
    """A read hashes what it yields, and fails at its end on a changed byte."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.rewrite(raw, flipped(PLAIN))
        received = bytearray()
        message = (
            f"the blob {raw} does not hash to its name: its bytes hash to"
            f" {digest(flipped(PLAIN))}"
        )
        with raises_exactly(BlobMismatchError, message):
            async with aclosing(store.read_blob(raw)) as chunks:
                async for chunk in chunks:
                    received += chunk
        assert bytes(received) == flipped(PLAIN)
        # The blob stays in place for a promotion to heal (ADR 0072).
        assert await store.has_blob(raw)


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "resized"])
async def test_a_blob_that_is_no_longer_whole_fails_before_any_chunk(
    tmp_path: Path, *, missing: bool
) -> None:
    """A read of a blob that is missing or resized fails before it yields a byte."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        if missing:
            place.path(raw).unlink()
            message = f"the blob {raw} is missing from the store"
        else:
            place.rewrite(raw, PLAIN + b"!")
            message = (
                f"the blob {raw} holds {len(PLAIN) + 1} bytes, not the {len(PLAIN)}"
                " bytes recorded for it"
            )
        received: list[bytes] = []
        with raises_exactly(BlobMismatchError, message):
            async with aclosing(store.read_blob(raw)) as chunks:
                async for chunk in chunks:
                    received.append(chunk)  # noqa: PERF401 - each chunk is seen as it comes
        assert received == []


@pytest.mark.parametrize("damage", ["flip", "missing", "resized"])
async def test_a_failed_read_deletes_the_blobs_revalidation_rows(
    tmp_path: Path, damage: str
) -> None:
    """Every failed read drops the blob's rows, so the next run downloads it whole."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    key = url_sha256(URL.text)
    async with place.run() as run:
        store = run.blobs
        await fetch(store, PLAIN)
        assert await store.catalog.revalidation(key) == RevalidationRow(
            request_key=key, raw_sha256=raw, etag=STRONG
        )
        if damage == "flip":
            place.rewrite(raw, flipped(PLAIN))
            message = (
                f"the blob {raw} does not hash to its name: its bytes hash to"
                f" {digest(flipped(PLAIN))}"
            )
        elif damage == "missing":
            place.path(raw).unlink()
            message = f"the blob {raw} is missing from the store"
        else:
            place.rewrite(raw, PLAIN[:-1])
            message = (
                f"the blob {raw} holds {len(PLAIN) - 1} bytes, not the {len(PLAIN)}"
                " bytes recorded for it"
            )
        with raises_exactly(BlobMismatchError, message):
            await read(store, raw)
        assert await store.catalog.revalidation(key) is None


class _Failing:
    """A catalog whose deletion of revalidation rows fails, and that hands on the rest.

    It stands for a catalog that stays busy past its bound at that one call.
    """

    def __init__(self, inner: Catalog, error: ProvsnapError) -> None:
        self._inner = inner
        self._error = error
        self.drops = 0

    async def blob(self, raw_sha256: str) -> BlobRecord | None:
        return await self._inner.blob(raw_sha256)

    async def blobs_with_content(self, content_sha256: str) -> tuple[BlobRecord, ...]:
        return await self._inner.blobs_with_content(content_sha256)

    async def encodings(self, raw_sha256: str) -> frozenset[ContentEncoding]:
        return await self._inner.encodings(raw_sha256)

    async def add_blob(
        self,
        blob: BlobRecord,
        encoding: ContentEncoding,
        *,
        revalidation: RevalidationRow | None = None,
        partial: str | None = None,
    ) -> None:
        await self._inner.add_blob(
            blob, encoding, revalidation=revalidation, partial=partial
        )

    async def remove_blob(self, raw_sha256: str) -> None:
        await self._inner.remove_blob(raw_sha256)

    async def partials(self, request_key: str) -> tuple[PartialRow, ...]:
        return await self._inner.partials(request_key)

    async def put_partial(self, row: PartialRow) -> None:
        await self._inner.put_partial(row)

    async def remove_partial(self, name: str) -> None:
        await self._inner.remove_partial(name)

    async def revalidation(self, request_key: str) -> RevalidationRow | None:
        return await self._inner.revalidation(request_key)

    async def drop_revalidations(self, raw_sha256: str) -> None:
        del raw_sha256
        self.drops += 1
        raise self._error

    async def add_rebuilt_blobs(self, blobs: Sequence[BlobRecord]) -> None:
        await self._inner.add_rebuilt_blobs(blobs)


@asynccontextmanager
async def failing_store(
    place: Place, error: ProvsnapError
) -> AsyncGenerator[tuple[StoreBlobs, _Failing]]:
    """Open a blob store over a catalog whose deletion of revalidation rows fails.

    Args:
        place: The store's place.
        error: What the deletion raises.

    Yields:
        The blob store, and its catalog.
    """
    root = StoreRoot.open(SystemDisk(), place.location, Access(user=os.geteuid()))
    try:
        files = StoreFiles(root, place.source, chunk_size=CHUNK)
        files.check_directories(create=True)
        clock = FakeClock()
        async with await SqliteCatalog.open(root, place.location, clock=clock) as real:
            catalog = _Failing(real, error)
            store = StoreBlobs(files, catalog, clock=clock)
            try:
                yield store, catalog
            finally:
                await store.close(returned=True)
    finally:
        root.close()


async def test_a_failed_read_raises_its_integrity_error_when_the_rows_stay(
    tmp_path: Path,
) -> None:
    """A deletion that fails never replaces the integrity error; it is its cause."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    busy = StoreLockedError("the catalog stayed busy, as the test says")
    async with failing_store(place, busy) as (store, catalog):
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.rewrite(raw, flipped(PLAIN))
        message = (
            f"the blob {raw} does not hash to its name: its bytes hash to"
            f" {digest(flipped(PLAIN))}"
        )
        caught: list[BlobMismatchError] = []
        with raises_exactly(BlobMismatchError, message):
            try:
                await read(store, raw)
            except BlobMismatchError as error:
                caught.append(error)
                raise
        assert caught[0].__cause__ is busy
        # The next failed read tries the deletion again.
        with raises_exactly(BlobMismatchError, message):
            await read(store, raw)
        assert catalog.drops == 2


async def test_a_link_under_a_blobs_name_is_refused_and_never_followed(
    tmp_path: Path,
) -> None:
    """Each lookup and the read refuse a link under a digest's name."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    target = tmp_path / "elsewhere"
    target.write_bytes(PLAIN)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.path(raw).unlink()
        place.path(raw).symlink_to(target)
        with raises_exactly(StoreUnusableError, link_message(raw)):
            await store.has_blob(raw)
        with raises_exactly(StoreUnusableError, link_message(raw)):
            await store.find_blob(raw)
        with raises_exactly(StoreUnusableError, link_message(raw)):
            await read(store, raw)
    assert target.read_bytes() == PLAIN


async def test_a_directory_under_a_blobs_name_is_refused(tmp_path: Path) -> None:
    """A directory under a digest's name is no blob, and is refused."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    message = f"the store's {blob_path(raw).as_posix()} is not a regular file"
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        place.path(raw).unlink()
        place.path(raw).mkdir()
        with raises_exactly(StoreUnusableError, message):
            await store.has_blob(raw)
        with raises_exactly(StoreUnusableError, message):
            await read(store, raw)


async def test_a_link_in_place_of_the_blobs_directory_is_refused(
    tmp_path: Path,
) -> None:
    """A link in place of `blobs/` is refused, whatever it leads to."""
    place = Place(tmp_path)
    raw = digest(PLAIN)
    async with place.run() as run:
        await run.blobs.put_body(PLAIN, ContentEncoding.IDENTITY)
    blobs = place.location / BLOBS.parent
    moved = tmp_path / "moved"
    blobs.rename(moved)
    blobs.symlink_to(moved)
    message = "the store's blobs is a link, which the store never follows"
    with raises_exactly(StoreUnusableError, message):
        async with place.run():
            pass
    assert (moved / blob_path(raw).relative_to(BLOBS.parent)).read_bytes() == PLAIN


@pytest.mark.parametrize(
    "value",
    ["sha256:" + "A" * 64, "sha256:../" + "0" * 61, "md5:" + "0" * 64, untyped(None)],
    ids=["uppercase", "parent", "algorithm", "none"],
)
async def test_a_malformed_digest_is_misuse(tmp_path: Path, value: str) -> None:
    """A digest that breaks the grammar is misuse, named without its value."""
    async with Place(tmp_path).run() as run:
        store = run.blobs
        with raises_exactly(
            InternalError, "a blob's raw_sha256 must be a digest string"
        ):
            await store.has_blob(value)
        with raises_exactly(
            InternalError, "a blob's content_sha256 must be a digest string"
        ):
            await store.find_blob(value)
        with raises_exactly(
            InternalError, "a blob's raw_sha256 must be a digest string"
        ):
            await read(store, value)


async def test_a_closed_run_refuses_its_blob_store(tmp_path: Path) -> None:
    """Once its run has closed, the blob store refuses every operation."""
    message = "the store's run has closed, so its blob store cannot be used"
    async with Place(tmp_path).run() as run:
        store = run.blobs
    with raises_exactly(InternalError, message):
        await store.has_blob(digest(PLAIN))
    with raises_exactly(InternalError, message):
        await store.find_blob(digest(PLAIN))
    with raises_exactly(InternalError, message):
        await read(store, digest(PLAIN))
    with raises_exactly(InternalError, message):
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
    with raises_exactly(InternalError, message):
        await store.preflight(0)
    with raises_exactly(InternalError, message):
        async with store.open_download(URL, policy=POLICY):
            pass


def _open_descriptors() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


async def test_a_read_closed_early_closes_its_file(tmp_path: Path) -> None:
    """A caller that stops after one chunk and closes the read leaves no file open."""
    place = Place(tmp_path)
    async with place.run() as run:
        store = run.blobs
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        before = _open_descriptors()
        async with aclosing(store.read_blob(digest(PLAIN))) as chunks:
            assert await anext(chunks) == PLAIN[:CHUNK]
        assert _open_descriptors() == before
        # The blob's revalidation is not touched by a read that stopped early.
        assert await store.has_blob(digest(PLAIN))
