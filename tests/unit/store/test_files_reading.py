# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for reading the store's files: the hashing reader and its checks.

Every read of a blob hashes its bytes, and a blob whose bytes do not hash to
its name fails with an error that names it (ADR 0072). These tests read
blobs planted by hand, on the system's disk in a temporary directory and on
the memory disk of `fakes.disk`, and read finished downloads a second time.
The methods that poll for cancellation run in anyio's worker threads, as the
store calls them, on asyncio and on trio.
"""

import errno
import gzip
import hashlib
import os
import random
from collections.abc import Callable, Generator, Iterator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import anyio
import pytest
from exact_errors import raises_exactly, untyped

from fakes.disk import Fail, Hold, MemoryDisk, ScriptedDisk, Step
from provsnap._core.errors import InternalError, InvalidGzipError, Origin
from provsnap._store.disk import Access, Disk, FileStatus, StoreRoot, SystemDisk
from provsnap._store.errors import (
    BlobMismatchError,
    IoFailedError,
    StoreUnusableError,
)
from provsnap._store.files import Digests, StoreFiles
from provsnap._store.layout import ROOT, TemporaryKind, blob_path

SEED = 20261203
CHUNK = 4
DATA = b"0123456789"
WAIT = 60.0


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class World:
    """A disk, a directory of the user's on it, and what a test plants there."""

    disk: Disk
    base: Path
    user: int
    memory: MemoryDisk | None

    @property
    def root(self) -> Path:
        """The store's root."""
        return self.base / "store"

    def make_directories(self, path: PurePosixPath) -> None:
        """Make the root and each directory down to `path`, each with mode 0700."""
        here = self.root
        made = [here]
        for part in path.parts:
            here /= part
            made.append(here)
        if self.memory is not None:
            self.memory.make_tree(here)
            return
        for directory in made:
            directory.mkdir(exist_ok=True)
            directory.chmod(0o700)

    def plant_file(self, path: PurePosixPath, data: bytes, mode: int) -> None:
        """Put a regular file below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_file(self.root / path, data, mode=mode)
            return
        (self.root / path).write_bytes(data)
        (self.root / path).chmod(mode)

    def plant_blob(self, data: bytes, digest: str | None = None) -> str:
        """Put read-only bytes under a digest's name, their own by default."""
        name = digest or _digest(data)
        self.plant_file(blob_path(name), data, 0o444)
        return name

    def plant_link(self, path: PurePosixPath, target: Path) -> None:
        """Put a symbolic link below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_link(self.root / path, str(target))
            return
        (self.root / path).symlink_to(target)

    def plant_fifo(self, path: PurePosixPath) -> None:
        """Put a FIFO below the root, with its directories."""
        self.make_directories(path.parent)
        if self.memory is not None:
            self.memory.plant_fifo(self.root / path)
            return
        os.mkfifo(self.root / path)

    def plant_outside(self, name: str, data: bytes) -> Path:
        """Put a file beside the root, where a planted link may point."""
        if self.memory is not None:
            self.memory.plant_file(self.base / name, data)
        else:
            (self.base / name).write_bytes(data)
        return self.base / name

    def read(self, path: Path) -> bytes:
        """Read a file's bytes by its absolute path."""
        if self.memory is not None:
            return self.memory.read_file(path)
        return path.read_bytes()

    def lstat(self, path: Path) -> FileStatus | None:
        """Say what an entry is by its absolute path, without following a link."""
        if self.memory is not None:
            return self.memory.lstat(path)
        try:
            return FileStatus.of(path.lstat())
        except FileNotFoundError:
            return None


@pytest.fixture(params=["system", "memory"])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    """A world on the system's disk or in memory, with the umask 022.

    Args:
        request: Which disk.
        tmp_path: The test's directory, for the system's disk.

    Yields:
        The world; a memory disk must have no descriptor left open after it.
    """
    if request.param == "system":
        previous = os.umask(0o022)
        try:
            yield World(SystemDisk(), tmp_path, os.geteuid(), None)
        finally:
            os.umask(previous)
        return
    memory = MemoryDisk()
    memory.make_tree("/home/ada")
    yield World(memory, Path("/home/ada"), memory.user, memory)
    assert memory.open_handles == 0


@pytest.fixture
def memory() -> Iterator[MemoryDisk]:
    """A memory disk with `/home/ada` made, for faults that only a fake can script.

    Yields:
        The disk; it must have no descriptor left open after the test.
    """
    disk = MemoryDisk()
    disk.make_tree("/home/ada")
    yield disk
    assert disk.open_handles == 0


def _in_memory(memory: MemoryDisk) -> World:
    return World(memory, Path("/home/ada"), memory.user, memory)


@contextmanager
def _opened(world: World, disk: Disk | None = None) -> Generator[StoreFiles]:
    root = StoreRoot.open(disk or world.disk, world.root, Access(user=world.user))
    try:
        yield StoreFiles(root, _seeded(), chunk_size=CHUNK)
    finally:
        root.close()


def _seeded() -> random.Random:
    return random.Random(SEED)  # noqa: S311 - a seeded source for a test, not a secret


async def _in_thread[T](function: Callable[[], T]) -> T:
    return await anyio.to_thread.run_sync(function)


async def _collect(
    files: StoreFiles, digest: str, size: int | None, seen: list[bytes]
) -> None:
    # Keeps each chunk as it comes, so a test sees those read before an error.
    async with aclosing(files.read_blob(digest, size=size)) as chunks:
        async for chunk in chunks:
            seen.append(chunk)  # noqa: PERF401 - each is kept as the read fails


async def _chunks(files: StoreFiles, digest: str, size: int | None) -> list[bytes]:
    async with aclosing(files.read_blob(digest, size=size)) as chunks:
        return [chunk async for chunk in chunks]


@contextmanager
def _kept(errors: list[InvalidGzipError]) -> Generator[None]:
    # Keeps the gzip error that the block raises, which goes on.
    try:
        yield
    except InvalidGzipError as error:
        errors.append(error)
        raise


def _flipped(data: bytes) -> bytes:
    return data[:3] + bytes([data[3] ^ 1]) + data[4:]


def _blob(digest: str) -> str:
    return f"the store's {blob_path(digest).as_posix()}"


def _hex(digest: str) -> str:
    return digest.removeprefix("sha256:")


def _mismatch(digest: str, data: bytes) -> str:
    return (
        f"the blob {digest} does not hash to its name: its bytes hash to"
        f" {_digest(data)}"
    )


# The hashing reader.


@pytest.mark.anyio
async def test_a_blob_is_read_in_chunks_as_it_lies(world: World) -> None:
    """Each chunk holds the next bytes, and a read of the whole ends without error."""
    digest = world.plant_blob(DATA)
    with _opened(world) as files:
        assert await _chunks(files, digest, len(DATA)) == [b"0123", b"4567", b"89"]
        assert await _chunks(files, digest, None) == [b"0123", b"4567", b"89"]


@pytest.mark.anyio
async def test_an_empty_blob_is_read_as_no_chunk(world: World) -> None:
    """A blob of no bytes hashes to the digest of nothing."""
    digest = world.plant_blob(b"")
    with _opened(world) as files:
        assert await _chunks(files, digest, 0) == []


@pytest.mark.anyio
async def test_a_flipped_byte_fails_the_read_at_its_end(world: World) -> None:
    """The chunks come first; the error names the blob once the last is read."""
    digest = world.plant_blob(_flipped(DATA), _digest(DATA))
    seen: list[bytes] = []
    with (
        _opened(world) as files,
        raises_exactly(BlobMismatchError, _mismatch(digest, _flipped(DATA))),
    ):
        await _collect(files, digest, len(DATA), seen)
    assert seen == [b"0122", b"4567", b"89"]
    assert world.read(world.root / blob_path(digest)) == _flipped(DATA)


@pytest.mark.anyio
async def test_a_blob_of_another_size_fails_before_any_chunk(world: World) -> None:
    """A file shorter or longer than its row is no longer whole."""
    digest = world.plant_blob(DATA)
    seen: list[bytes] = []
    with (
        _opened(world) as files,
        raises_exactly(
            BlobMismatchError,
            f"the blob {digest} holds 10 bytes, not the 11 bytes recorded for it",
        ),
    ):
        await _collect(files, digest, 11, seen)
    assert seen == []


@pytest.mark.anyio
@pytest.mark.parametrize("planted", ["nothing", "its directories"])
async def test_a_missing_blob_fails_before_any_chunk(
    world: World, planted: str
) -> None:
    """A blob whose file, or a directory on the way, is missing is no blob."""
    digest = _digest(DATA)
    world.make_directories(
        blob_path(digest).parent if planted == "its directories" else ROOT
    )
    message = f"the blob {digest} is missing from the store"
    with _opened(world) as files:
        with raises_exactly(BlobMismatchError, message):
            await _chunks(files, digest, len(DATA))
        with raises_exactly(BlobMismatchError, message):
            await _in_thread(lambda: files.check_blob(digest))
        with raises_exactly(BlobMismatchError, message):
            await _in_thread(lambda: files.blob_digests(digest))


@pytest.mark.anyio
async def test_a_link_under_a_blob_s_name_is_never_followed(world: World) -> None:
    """A link to the very bytes of the blob is refused, and its target unchanged."""
    digest = _digest(DATA)
    target = world.plant_outside("victim", DATA)
    world.plant_link(blob_path(digest), target)
    message = f"{_blob(digest)} is a link, which the store never follows"
    with _opened(world) as files:
        with raises_exactly(StoreUnusableError, message):
            await _chunks(files, digest, len(DATA))
        with raises_exactly(StoreUnusableError, message):
            await _in_thread(lambda: files.check_blob(digest))
        with raises_exactly(StoreUnusableError, message):
            files.blob_size(digest)
    assert world.read(target) == DATA


@pytest.mark.anyio
@pytest.mark.parametrize("plant", ["directory", "fifo"])
async def test_what_is_no_regular_file_under_a_blob_s_name_is_refused(
    world: World, plant: str
) -> None:
    """A directory or a FIFO under a digest's name is never read as a blob."""
    digest = _digest(DATA)
    if plant == "directory":
        world.make_directories(blob_path(digest))
    else:
        world.plant_fifo(blob_path(digest))
    message = f"{_blob(digest)} is not a regular file"
    with _opened(world) as files:
        with raises_exactly(StoreUnusableError, message):
            await _chunks(files, digest, None)
        with raises_exactly(StoreUnusableError, message):
            files.blob_size(digest)


@pytest.mark.anyio
@pytest.mark.parametrize("level", ["blobs", "blobs/sha256", "fan-out"])
async def test_a_link_in_place_of_a_directory_on_the_way_is_refused(
    world: World, level: str
) -> None:
    """A link at `blobs/`, at `blobs/sha256/`, or at a fan-out directory is refused."""
    digest = _digest(DATA)
    path = blob_path(digest).parent if level == "fan-out" else PurePosixPath(level)
    elsewhere = world.base / "elsewhere"
    if world.memory is not None:
        world.memory.make_tree(elsewhere)
    else:
        elsewhere.mkdir()
    world.plant_link(path, elsewhere)
    message = f"the store's {path.as_posix()} is a link, which the store never follows"
    with _opened(world) as files:
        with raises_exactly(StoreUnusableError, message):
            await _chunks(files, digest, None)
        with raises_exactly(StoreUnusableError, message):
            files.blob_size(digest)


@pytest.mark.anyio
async def test_a_read_stopped_early_closes_its_blob(memory: MemoryDisk) -> None:
    """A caller that closes the generator after one chunk leaves no descriptor open."""
    world = _in_memory(memory)
    digest = world.plant_blob(DATA)
    with _opened(world) as files:
        async with aclosing(files.read_blob(digest)) as chunks:
            assert await anext(chunks) == b"0123"
            assert memory.open_handles == 2
        assert memory.open_handles == 1


@pytest.mark.anyio
async def test_a_canceled_read_closes_its_blob_and_reads_no_further(
    memory: MemoryDisk,
) -> None:
    """Each chunk is one short call, and the cancellation lands between two of them."""
    world = _in_memory(memory)
    digest = world.plant_blob(DATA)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    disk.on(Step.READ, hold, nth=2)
    with _opened(world, disk) as files:

        async def read() -> None:
            await _chunks(files, digest, None)

        async with anyio.create_task_group() as group:
            group.start_soon(read)
            assert await _in_thread(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
        assert memory.open_handles == 1
    assert [call.step for call in disk.calls].count(Step.READ) == 2


@pytest.mark.anyio
async def test_a_close_that_fails_after_a_mismatch_keeps_the_mismatch(
    memory: MemoryDisk,
) -> None:
    """The integrity error goes on, whatever the close of the blob meets."""
    world = _in_memory(memory)
    digest = world.plant_blob(_flipped(DATA), _digest(DATA))
    disk = ScriptedDisk(memory)
    disk.on(Step.CLOSE, Fail(errno.EIO), match=_hex(digest), after=True)
    with _opened(world, disk) as files:
        with raises_exactly(BlobMismatchError, _mismatch(digest, _flipped(DATA))):
            await _chunks(files, digest, None)
        disk.on(Step.CLOSE, Fail(errno.EIO), match=_hex(digest), after=True)
        with raises_exactly(BlobMismatchError, _mismatch(digest, _flipped(DATA))):
            await _in_thread(lambda: files.check_blob(digest))


@pytest.mark.anyio
async def test_a_close_that_fails_after_a_whole_read_is_reported(
    memory: MemoryDisk,
) -> None:
    """A read that ends well reports a failure to close its blob."""
    world = _in_memory(memory)
    digest = world.plant_blob(DATA)
    disk = ScriptedDisk(memory)
    disk.on(Step.CLOSE, Fail(errno.EIO), match=_hex(digest), after=True)
    with (
        _opened(world, disk) as files,
        raises_exactly(IoFailedError, f"{_blob(digest)} cannot be closed (EIO)"),
    ):
        await _chunks(files, digest, None)


@pytest.mark.anyio
async def test_a_read_that_fails_is_store_io_failed(memory: MemoryDisk) -> None:
    """An error of the system at a read is named by its symbolic name."""
    world = _in_memory(memory)
    digest = world.plant_blob(DATA)
    disk = ScriptedDisk(memory)
    disk.on(Step.READ, Fail(errno.EIO), nth=2)
    with (
        _opened(world, disk) as files,
        raises_exactly(IoFailedError, f"{_blob(digest)} cannot be read (EIO)"),
    ):
        await _chunks(files, digest, None)


@pytest.mark.anyio
async def test_a_blob_is_named_by_a_digest_string(world: World) -> None:
    """Misuse by provsnap's own code is a defect, before any disk is touched."""
    world.make_directories(ROOT)
    with _opened(world) as files:
        for bad in ("sha256:" + "A" * 64, untyped(None), "../catalog.sqlite"):
            with raises_exactly(
                InternalError, "a blob's raw_sha256 must be a digest string"
            ):
                await _chunks(files, bad, None)
            with raises_exactly(
                InternalError, "a blob's raw_sha256 must be a digest string"
            ):
                files.blob_size(bad)
        for size in (-1, untyped(1.0), untyped(value=True)):
            with raises_exactly(
                InternalError, "a blob's size is a whole number of bytes, zero or more"
            ):
                await _chunks(files, _digest(DATA), size)


# The whole read of a check, which polls for cancellation.


@pytest.mark.anyio
async def test_a_check_reads_the_blob_whole(world: World) -> None:
    """A whole blob passes; one with a flipped byte or another size fails."""
    good = world.plant_blob(DATA)
    flipped = world.plant_blob(_flipped(b"abcdefgh"), _digest(b"abcdefgh"))
    with _opened(world) as files:
        await _in_thread(lambda: files.check_blob(good, size=len(DATA)))
        await _in_thread(lambda: files.check_blob(good))
        with raises_exactly(
            BlobMismatchError, _mismatch(flipped, _flipped(b"abcdefgh"))
        ):
            await _in_thread(lambda: files.check_blob(flipped, size=8))
        with raises_exactly(
            BlobMismatchError,
            f"the blob {good} holds 10 bytes, not the 9 bytes recorded for it",
        ):
            await _in_thread(lambda: files.check_blob(good, size=9))


@pytest.mark.anyio
async def test_a_check_polls_for_cancellation_between_chunks(
    memory: MemoryDisk,
) -> None:
    """A canceled check reads no chunk after the one in progress."""
    world = _in_memory(memory)
    digest = world.plant_blob(DATA)
    disk = ScriptedDisk(memory)
    hold = Hold(timeout=WAIT)
    disk.on(Step.READ, hold, nth=2)
    with _opened(world, disk) as files:

        async def check() -> None:
            await _in_thread(lambda: files.check_blob(digest))

        async with anyio.create_task_group() as group:
            group.start_soon(check)
            assert await _in_thread(lambda: hold.reached.wait(WAIT))
            group.cancel_scope.cancel()
            hold.release()
    assert [call.step for call in disk.calls].count(Step.READ) == 2


# A blob's two digests, as a rebuild reads them.


@pytest.mark.anyio
async def test_a_blob_s_digests_hold_its_content(world: World) -> None:
    """A plain blob is its own content; a gzip blob's content is what it decodes to."""
    plain = world.plant_blob(DATA)
    packed = gzip.compress(DATA * 3, mtime=0)
    gzipped = world.plant_blob(packed)
    with _opened(world) as files:
        assert await _in_thread(lambda: files.blob_digests(plain)) == Digests(
            raw_sha256=plain, content_sha256=plain, size=10
        )
        assert await _in_thread(
            lambda: files.blob_digests(gzipped, size=len(packed))
        ) == Digests(
            raw_sha256=gzipped, content_sha256=_digest(DATA * 3), size=len(packed)
        )


@pytest.mark.anyio
async def test_a_blob_that_fails_its_hash_gets_no_digests(world: World) -> None:
    """A flipped byte fails, even when the bytes still decode."""
    packed = gzip.compress(DATA * 3, mtime=0)
    flipped = world.plant_blob(_flipped(packed), _digest(packed))
    plain = world.plant_blob(_flipped(DATA), _digest(DATA))
    with _opened(world) as files:
        with raises_exactly(BlobMismatchError, _mismatch(flipped, _flipped(packed))):
            await _in_thread(lambda: files.blob_digests(flipped))
        with raises_exactly(BlobMismatchError, _mismatch(plain, _flipped(DATA))):
            await _in_thread(lambda: files.blob_digests(plain))


@pytest.mark.anyio
async def test_a_stored_gzip_that_fails_to_decode_is_a_stored_data_error(
    world: World,
) -> None:
    """A blob that hashes to its name but does not decode carries the origin stored."""
    cut = gzip.compress(DATA * 3, mtime=0)[:-9]
    digest = world.plant_blob(cut)
    caught: list[InvalidGzipError] = []
    with (
        _opened(world) as files,
        raises_exactly(
            InvalidGzipError, "the file ends inside a gzip member's deflate stream"
        ),
        _kept(caught),
    ):
        await _in_thread(lambda: files.blob_digests(digest))
    assert [error.origin for error in caught] == [Origin.STORED]


# The second pass over a finished download.


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [TemporaryKind.PARTIAL, TemporaryKind.PUT])
async def test_the_second_pass_reads_the_file_again(
    world: World, kind: TemporaryKind
) -> None:
    """The file's two digests, from the bytes on the disk."""
    packed = gzip.compress(DATA * 5, mtime=0)
    world.make_directories(ROOT)
    with _opened(world) as files, files.create_temporary(kind) as file:
        await _in_thread(lambda: file.append(packed))
        assert await _in_thread(lambda: file.second_pass(_digest(packed))) == Digests(
            raw_sha256=_digest(packed),
            content_sha256=_digest(DATA * 5),
            size=len(packed),
        )
        await _in_thread(file.empty)
        await _in_thread(lambda: file.append(DATA))
        assert await _in_thread(lambda: file.second_pass(_digest(DATA))) == Digests(
            raw_sha256=_digest(DATA), content_sha256=_digest(DATA), size=10
        )


@pytest.mark.anyio
async def test_a_file_changed_after_its_download_fails_the_second_pass(
    world: World,
) -> None:
    """Bytes that no longer hash to the download's digest are a mismatch."""
    world.make_directories(ROOT)
    packed = gzip.compress(DATA, mtime=0)
    with _opened(world) as files, files.create_temporary(TemporaryKind.PARTIAL) as file:
        await _in_thread(lambda: file.append(_flipped(DATA)))
        with raises_exactly(
            BlobMismatchError,
            f"the file downloaded as {_digest(DATA)} hashes to"
            f" {_digest(_flipped(DATA))} when it is read again before its promotion",
        ):
            await _in_thread(lambda: file.second_pass(_digest(DATA)))
        await _in_thread(file.empty)
        await _in_thread(lambda: file.append(_flipped(packed)))
        with raises_exactly(
            BlobMismatchError,
            f"the file downloaded as {_digest(packed)} hashes to"
            f" {_digest(_flipped(packed))} when it is read again before its promotion",
        ):
            await _in_thread(lambda: file.second_pass(_digest(packed)))


@pytest.mark.anyio
async def test_a_download_that_fails_to_decode_is_an_upstream_data_error(
    world: World,
) -> None:
    """A gzip file fetched in this run that fails to decode is upstream data."""
    world.make_directories(ROOT)
    packed = gzip.compress(DATA, mtime=0) + b"trailing"
    caught: list[InvalidGzipError] = []
    with _opened(world) as files, files.create_temporary(TemporaryKind.PARTIAL) as file:
        await _in_thread(lambda: file.append(packed))
        with (
            raises_exactly(
                InvalidGzipError,
                "data that is not a gzip member follows the last member",
            ),
            _kept(caught),
        ):
            await _in_thread(lambda: file.second_pass(_digest(packed)))
    assert [error.origin for error in caught] == [Origin.UPSTREAM]


@pytest.mark.anyio
async def test_the_second_pass_takes_a_digest_string(world: World) -> None:
    """Misuse by provsnap's own code is a defect."""
    world.make_directories(ROOT)
    with (
        _opened(world) as files,
        files.create_temporary(TemporaryKind.PUT) as file,
        raises_exactly(
            InternalError, "a downloaded file's raw_sha256 must be a digest string"
        ),
    ):
        await _in_thread(lambda: file.second_pass("sha256:"))


# Finding a blob's file.


def test_a_blob_s_size_is_found_without_reading_it(world: World) -> None:
    """A lookup says the size of the regular file under the name, or nothing."""
    digest = _digest(DATA)
    world.make_directories(ROOT)
    with _opened(world) as files:
        assert files.blob_size(digest) is None
    world.make_directories(blob_path(digest).parent)
    with _opened(world) as files:
        assert files.blob_size(digest) is None
    world.plant_blob(b"short", digest)
    with _opened(world) as files:
        assert files.blob_size(digest) == 5
