# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the in-memory blob store of the tests, `fakes.blob_store`.

The contract suite of `tests/contract/test_blob_store.py` holds the fake to
the port's rules by class and code. These tests pin what is the fake's own:
the whole message of each error it raises, its damage, and the names it
draws. They also pin the accessors through which a test reads its storage.
"""

import contextlib
import random
from datetime import UTC, datetime

import anyio
import pytest
from exact_errors import raises_exactly, untyped

from fakes.blob_store import (
    CREATED,
    Damage,
    MemoryDownload,
    MemoryStorage,
    PartialFile,
)
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import GroupPolicy, Host, HostKind, ResumeRule
from provsnap._net.urls import UrlOrigin, parse_url
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    NotModified,
    PartialRow,
    RevalidationRow,
)
from provsnap._store.errors import (
    BlobMismatchError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.layout import NAME_DRAWS

pytestmark = pytest.mark.anyio

POLICY = GroupPolicy(
    name="files",
    hosts=(
        Host(
            host="files.example.org",
            kind=HostKind.FILE,
            resume=ResumeRule.STRONG_ETAG,
        ),
    ),
    rate=1.0,
    connections=1,
)
A = parse_url("https://files.example.org/a.bin", POLICY.origins)
B = parse_url("https://files.example.org/b.bin", POLICY.origins)
STRONG = '"v1"'
DATA = b"a file of thirty-two bytes, here"
RAW = digest(DATA)
HEXES = RAW.removeprefix("sha256:")
BLOB_PATH = f"blobs/sha256/{HEXES[:2]}/{HEXES[2:4]}/{HEXES}"


def head(data: bytes = DATA, *, etag: str | None = STRONG) -> FileHead:
    """Give the head of a 200 from the URL `A` that serves a whole file.

    Args:
        data: The file.
        etag: Its ETag, or `None`.

    Returns:
        The head.
    """
    return FileHead(url_sha256=url_sha256(A.text), length=len(data), etag=etag)


def result(data: bytes = DATA) -> Downloaded:
    """Give what a download of a whole file from `A` returns.

    Args:
        data: The file.

    Returns:
        The download's result.
    """
    return Downloaded(
        raw_sha256=digest(data),
        head=head(data),
        content_encoding=ContentEncoding.IDENTITY,
        attempts=1,
        restarts=0,
    )


async def write(download: MemoryDownload, data: bytes) -> None:
    """Start a download's partial over with the head of `data`, and write it.

    Args:
        download: The download.
        data: The file.
    """
    sink = download.sink

    def run() -> None:
        sink.start_over(head(data))
        sink.append(data)

    await anyio.to_thread.run_sync(run)


class RunFailedError(Exception):
    """An error that ends a run in a test."""


class _Wall:
    """A clock that tells one wall-clock time."""

    def __init__(self, when: datetime) -> None:
        self.when = when

    def wall(self) -> datetime:
        return self.when


class _SameBits:
    """A random source that always draws the same bits, as a broken one would."""

    def getrandbits(self, k: int, /) -> int:
        return (1 << k) - 1


async def test_a_new_storage_is_empty() -> None:
    """A new storage holds no blob, row, or partial, and has 2**50 bytes free."""
    storage = MemoryStorage()
    assert storage.blob(RAW) is None
    assert storage.rows == ()
    assert storage.encodings(RAW) == frozenset()
    assert storage.revalidations == ()
    assert storage.partials == ()
    assert storage.free_space == 1 << 50


async def test_the_accessors_read_what_a_download_left() -> None:
    """The accessors read a promoted blob's file and rows, sorted."""
    storage = MemoryStorage()
    async with storage.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, DATA)
            await download.promote(result())
        await store.put_body(b"an API body", ContentEncoding.GZIP)
        await store.put_body(DATA, ContentEncoding.GZIP)
    assert storage.blob(RAW) == DATA
    rows = [
        BlobRecord(raw_sha256=RAW, size=len(DATA), content_sha256=RAW),
        BlobRecord(
            raw_sha256=digest(b"an API body"),
            size=11,
            content_sha256=digest(b"an API body"),
        ),
    ]
    assert storage.rows == tuple(sorted(rows, key=lambda row: row.raw_sha256))
    assert storage.encodings(RAW) == {ContentEncoding.IDENTITY, ContentEncoding.GZIP}
    assert storage.revalidations == (
        RevalidationRow(request_key=url_sha256(A.text), raw_sha256=RAW, etag=STRONG),
    )
    assert storage.partials == ()


async def test_a_partial_is_read_with_its_row_and_its_holder() -> None:
    """A partial reads back with its row once it has a head, and whether it is held."""
    names = random.Random(5)  # noqa: S311 - names, not secrets
    first = f"partial-{random.Random(5).getrandbits(128):032x}"  # noqa: S311 - the same draw
    storage = MemoryStorage(names=names, clock=_Wall(datetime(2026, 12, 3, tzinfo=UTC)))
    with contextlib.suppress(RunFailedError):
        async with storage.run() as store:
            async with store.open_download(A, policy=POLICY) as download:
                assert storage.partials == (
                    PartialFile(name=first, row=None, data=b"", held=True),
                )
                await write(download, DATA[:5])
            raise RunFailedError
    row = PartialRow(
        name=first,
        request_key=url_sha256(A.text),
        length=len(DATA[:5]),
        etag=STRONG,
        last_modified=None,
        final_url_key=url_sha256(A.text),
        created=datetime(2026, 12, 3, tzinfo=UTC),
    )
    assert storage.partials == (
        PartialFile(name=first, row=row, data=DATA[:5], held=False),
    )


async def test_a_partial_made_without_a_clock_records_the_fixed_time() -> None:
    """A storage without a clock dates every partial `CREATED`."""
    storage = MemoryStorage()
    async with (
        storage.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, DATA[:5])
        (partial,) = storage.partials
        assert partial.row is not None
        assert partial.row.created == CREATED


async def test_the_damage_of_a_blob() -> None:
    """Each damage changes the file as its name says; a link or directory hides it."""
    storage = MemoryStorage()
    async with storage.run() as store:
        await store.put_body(DATA, ContentEncoding.IDENTITY)
    storage.damage(RAW, Damage.FLIP)
    flipped = storage.blob(RAW)
    assert flipped is not None
    assert len(flipped) == len(DATA)
    assert [i for i in range(len(DATA)) if flipped[i] != DATA[i]] == [16]
    storage.damage(RAW, Damage.TRUNCATE)
    assert storage.blob(RAW) == flipped[:-1]
    storage.damage(RAW, Damage.REMOVE)
    assert storage.blob(RAW) is None
    storage.damage(RAW, Damage.LINK)
    assert storage.blob(RAW) is None
    storage.damage(RAW, Damage.DIRECTORY)
    assert storage.blob(RAW) is None
    assert len(storage.rows) == 1


@pytest.mark.parametrize("damage", [Damage.FLIP, Damage.TRUNCATE, Damage.REMOVE])
async def test_damage_needs_a_file_to_change(damage: Damage) -> None:
    """A damage that needs a regular file, or a byte of one, is refused without it."""
    storage = MemoryStorage()
    with pytest.raises(AssertionError) as caught:
        storage.damage(RAW, damage)
    assert str(caught.value) == refused(RAW)
    async with storage.run() as store:
        await store.put_body(b"", ContentEncoding.IDENTITY)
    if damage is not Damage.REMOVE:
        empty = digest(b"")
        with pytest.raises(AssertionError) as caught:
            storage.damage(empty, damage)
        assert str(caught.value) == refused(empty)


def refused(raw: str) -> str:
    """Give the message of a damage that the storage refuses.

    Args:
        raw: The blob's digest string.

    Returns:
        The message.
    """
    return f"the storage holds no file of {raw} that can be changed so"


async def test_the_messages_of_misused_lookups() -> None:
    """A malformed digest names the argument that broke the grammar."""
    async with MemoryStorage().run() as store:
        with raises_exactly(
            InternalError, "a blob's raw_sha256 must be a digest string"
        ):
            await store.has_blob("sha256:0")
        with raises_exactly(
            InternalError, "a blob's content_sha256 must be a digest string"
        ):
            await store.find_blob(untyped(None))
        with raises_exactly(
            InternalError, "a blob's raw_sha256 must be a digest string"
        ):
            await anext(store.read_blob("md5:0"))


@pytest.mark.parametrize(
    ("damage", "entry"),
    [(Damage.LINK, "a symbolic link"), (Damage.DIRECTORY, "a directory")],
)
async def test_the_message_of_an_entry_that_is_no_regular_file(
    damage: Damage, entry: str
) -> None:
    """An entry other than a regular file is named by its path below the root."""
    storage = MemoryStorage()
    message = f"{BLOB_PATH} is {entry}, not a regular file"
    async with storage.run() as store:
        await store.put_body(DATA, ContentEncoding.IDENTITY)
        storage.damage(RAW, damage)
        with raises_exactly(StoreUnusableError, message):
            await store.has_blob(RAW)
        with raises_exactly(StoreUnusableError, message):
            await anext(store.read_blob(RAW))
        with raises_exactly(StoreUnusableError, message):
            await store.put_body(DATA, ContentEncoding.IDENTITY)


async def test_the_messages_of_a_read_that_fails() -> None:
    """A missing, resized, or changed blob is named with what failed."""
    storage = MemoryStorage()
    async with storage.run() as store:
        await store.put_body(DATA, ContentEncoding.IDENTITY)
        storage.damage(RAW, Damage.FLIP)
        changed = storage.blob(RAW)
        assert changed is not None
        with raises_exactly(
            BlobMismatchError,
            f"the blob {RAW} does not hash to its name: its bytes hash to"
            f" {digest(changed)}",
        ):
            async for _ in store.read_blob(RAW):
                pass
        storage.damage(RAW, Damage.TRUNCATE)
        with raises_exactly(
            BlobMismatchError,
            f"the blob {RAW} holds {len(DATA) - 1} bytes, not the {len(DATA)} of"
            " its row",
        ):
            await anext(store.read_blob(RAW))
        storage.damage(RAW, Damage.REMOVE)
        with raises_exactly(
            BlobMismatchError, f"the blob {RAW} is missing from the store"
        ):
            await anext(store.read_blob(RAW))


async def test_the_messages_of_misused_bodies_and_totals() -> None:
    """A body, an encoding, or a total of the wrong kind is named."""
    async with MemoryStorage().run() as store:
        with raises_exactly(InternalError, "expected an API body as bytes, not str"):
            await store.put_body(untyped("text"), ContentEncoding.IDENTITY)
        with raises_exactly(InternalError, "expected a ContentEncoding, not str"):
            await store.put_body(DATA, untyped("gzip"))
        with raises_exactly(
            InternalError,
            "a preflight's total is a whole number of bytes, zero or more",
        ):
            await store.preflight(-1)


async def test_the_message_of_a_full_disk() -> None:
    """A check of free space names the need and the free bytes."""
    storage = MemoryStorage(free_space=10)
    async with storage.run() as store:
        with raises_exactly(
            NoSpaceError, "the store needs 11 bytes, and the disk has 10 free"
        ):
            await store.preflight(11)
        with raises_exactly(
            NoSpaceError, f"the store needs {len(DATA)} bytes, and the disk has 10 free"
        ):
            await store.put_body(DATA, ContentEncoding.IDENTITY)


async def test_the_messages_of_misused_downloads() -> None:
    """A URL, a policy, or a size of the wrong kind, or a foreign origin, is named."""
    elsewhere = UrlOrigin("elsewhere.example.org")
    foreign = parse_url("https://elsewhere.example.org/a.bin", [elsewhere])
    async with MemoryStorage().run() as store:
        with raises_exactly(InternalError, "expected a ParsedUrl, not str"):
            async with store.open_download(untyped(A.text), policy=POLICY):
                pass
        with raises_exactly(InternalError, "expected a GroupPolicy, not NoneType"):
            async with store.open_download(A, policy=untyped(None)):
                pass
        with raises_exactly(
            InternalError,
            "a download's unpacked size is a whole number of bytes, zero or more",
        ):
            async with store.open_download(A, policy=POLICY, unpacked=-1):
                pass
        with raises_exactly(
            InternalError,
            "the download's origin, https://elsewhere.example.org, is not a host of"
            " the group files",
        ):
            async with store.open_download(foreign, policy=POLICY):
                pass


async def test_the_messages_of_a_download_ended_wrongly() -> None:
    """A wrong answer, a second end, and an end with nothing to take are named."""
    async with MemoryStorage().run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            with raises_exactly(
                InternalError,
                "expected the Downloaded that a download returned, not str",
            ):
                await download.promote(untyped("done"))
            with raises_exactly(
                InternalError,
                "expected the NotModified that a download returned, not str",
            ):
                await download.take_stored(untyped("304"))
            with raises_exactly(
                InternalError,
                "the download revalidated no stored blob, so it has none to take",
            ):
                await download.take_stored(NotModified(etag=STRONG, attempts=1))
            with raises_exactly(
                InternalError,
                "a download is ended once, by a promotion or by taking its stored blob",
            ):
                await download.promote(result())
        with raises_exactly(
            InternalError,
            "a download is ended only while its context and its run are open",
        ):
            await download.promote(result())


async def test_the_messages_of_the_second_pass() -> None:
    """A partial of another length or digest than the download's is named."""
    other = b"a file of thirty-two bytes, HERE"
    async with MemoryStorage().run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, DATA[:-1])
            with raises_exactly(
                BlobMismatchError,
                f"the partial file of the download of {RAW} holds {len(DATA) - 1}"
                f" bytes, not the {len(DATA)} that the download declared",
            ):
                await download.promote(result())
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, other)
            with raises_exactly(
                BlobMismatchError,
                f"the second pass over the download of {RAW} gave {digest(other)}",
            ):
                await download.promote(result())


async def test_the_messages_of_a_misused_sink() -> None:
    """A sink given the wrong kind, or used after its download closed, says so."""
    async with MemoryStorage().run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            sink = download.sink
            with raises_exactly(
                InternalError, "expected bytes for a partial file, not str"
            ):
                await anyio.to_thread.run_sync(lambda: sink.append(untyped("text")))
            with raises_exactly(InternalError, "expected a FileHead, not NoneType"):
                await anyio.to_thread.run_sync(lambda: sink.start_over(untyped(None)))
        with raises_exactly(
            InternalError,
            "the partial file was promoted or removed, or its download closed",
        ):
            sink.held()


async def test_the_message_of_a_closed_store() -> None:
    """A store whose run has closed refuses every operation."""
    async with MemoryStorage().run() as store:
        pass
    with raises_exactly(InternalError, "the store's run has closed"):
        await store.has_blob(RAW)
    with raises_exactly(InternalError, "the store's run has closed"):
        await store.preflight(0)


async def test_the_names_of_partials_are_drawn_at_most_8_times() -> None:
    """A source that keeps drawing a name in use fails the store after 8 draws."""
    storage = MemoryStorage(names=_SameBits())
    async with storage.run() as store, store.open_download(A, policy=POLICY):
        assert [partial.name for partial in storage.partials] == ["partial-" + "f" * 32]
        with raises_exactly(
            StoreUnusableError,
            f"no name for a temporary file was free after {NAME_DRAWS} draws",
        ):
            async with store.open_download(B, policy=POLICY):
                pass


async def test_a_read_yields_chunks_of_the_storage_size() -> None:
    """A read and a sink's read-back hand bytes back in chunks of the given size."""
    storage = MemoryStorage(chunk=10)
    async with storage.run() as store:
        await store.put_body(DATA, ContentEncoding.IDENTITY)
        assert [len(chunk) async for chunk in store.read_blob(RAW)] == [10, 10, 10, 2]
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, DATA)
            sink = download.sink
            pieces = await anyio.to_thread.run_sync(lambda: list(sink.read_back()))
            assert [len(piece) for piece in pieces] == [10, 10, 10, 2]
