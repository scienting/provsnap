# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The contract of the `BlobStore` port, run against every implementation.

Every test runs once for each implementation that `HARNESSES` lists, on
asyncio and on trio (ADR 0008, ADR 0009). A harness opens the runs of one
store, one after another or at once. It also changes a blob's file as
something outside the store could, and sets the disk's free space. The
tests reach the store only through the port and the harness. The in-memory
store of `tests/fakes/blob_store.py` is listed, and the real store's opener
joins it, on a store in the test's own temporary directory.

The suite checks every rule of the port that a caller can see, as the
store's design and its decision records state them:

- A lookup trusts a blob only as a regular file of its row's size, and
  refuses any other entry under a digest's name (ADR 0072, ADR 0073).
- A read hashes what it yields, and fails on a blob that is missing,
  resized, or changed, dropping the blob's revalidation (ADR 0072).
- A body or a download is stored as served, with both digests, and heals a
  blob that fails its check, dropping that blob's revalidation (ADR 0072).
- A partial file that starts over holds nothing and keeps its new head. A
  later run resumes it only when it could resume and the run before ended
  in any way but its own normal return: by an error, an interrupt, or a
  cancellation (ADR 0075). Free space is checked before each write
  (ADR 0076).
- A file download from its request's own URL with a strong ETag is
  revalidated while its blob is whole, and an answer is applied to its own
  download only (ADR 0077).

The two implementations word their messages apart, so a negative test here
names the exact class and code, and checks that the message names the blob
where the design says it does; each implementation's own tests pin its
whole messages.
"""

import contextlib
import gzip
import os
import random
import sys
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    aclosing,
    asynccontextmanager,
    contextmanager,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, override

import anyio
import anyio.lowlevel
import pytest
from exact_errors import untyped

from fakes.blob_store import Damage, MemoryStorage
from provsnap._clock import SystemClock
from provsnap._core.canonical import digest
from provsnap._core.errors import (
    InternalError,
    InvalidGzipError,
    Origin,
    ProvsnapError,
    UpstreamError,
)
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import GroupPolicy, Host, HostKind, ResumeRule
from provsnap._net.urls import ParsedUrl, UrlOrigin, parse_url
from provsnap._ports import (
    BlobRecord,
    BlobStore,
    ContentEncoding,
    NotModified,
    Promoted,
    StoreDownload,
)
from provsnap._store.disk import Access, SystemDisk
from provsnap._store.errors import (
    BlobMismatchError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.layout import HOME_VARIABLE, blob_path
from provsnap._store.store import RunOptions, open_run
from storecheck import Temporary, check_store

pytestmark = pytest.mark.anyio


class StoreHarness(Protocol):
    """One store that a contract test runs its runs on, and its disk."""

    def run(self) -> AbstractAsyncContextManager[BlobStore]:
        """Open one run's store, and close it as the run ends.

        The close keeps a partial file that a later run could resume only
        when the run ends by an error or an interrupt (ADR 0075).

        Returns:
            A context that yields the run's store.
        """
        ...

    def damage(self, raw_sha256: str, damage: Damage) -> None:
        """Change a blob's file as something outside the store could.

        Args:
            raw_sha256: The blob's digest string.
            damage: What happens to its file.
        """
        ...

    def set_free_space(self, free: int) -> None:
        """Set the bytes that the store's disk reports free.

        Args:
            free: The bytes.
        """
        ...


@dataclass(frozen=True, slots=True)
class _MemoryHarness:
    """The harness of the in-memory store."""

    storage: MemoryStorage

    def run(self) -> AbstractAsyncContextManager[BlobStore]:
        return self.storage.run()

    def damage(self, raw_sha256: str, damage: Damage) -> None:
        self.storage.damage(raw_sha256, damage)

    def set_free_space(self, free: int) -> None:
        self.storage.free_space = free


@contextmanager
def open_memory(directory: Path) -> Generator[StoreHarness]:
    """Open the in-memory store, which needs no directory.

    Args:
        directory: The test's own temporary directory, which it ignores.

    Yields:
        The harness.
    """
    del directory
    yield _MemoryHarness(MemoryStorage())


NAMES_SEED = 20261203
"""The seed of the source of random bits that a store on disk draws names from."""


class _SettableDisk(SystemDisk):
    """The system's disk, whose free space a test may set at any time."""

    def __init__(self) -> None:
        super().__init__()
        self.free: int | None = None

    @override
    def free_space(self, handle: int) -> int:
        measured = super().free_space(handle)
        return measured if self.free is None else self.free


@dataclass
class _RealHarness:
    """The harness of the store on disk, in the test's own directory.

    Attributes:
        location: The store's root.
        outside: A directory outside the store, which a planted link names.
        disk: The disk, whose free space the test sets.
        source: The source of the run IDs' and the names' random bits.
        damaged: Whether the test changed a blob's file, after which the store
            is not one at rest.
    """

    location: Path
    outside: Path
    disk: _SettableDisk = field(default_factory=_SettableDisk)
    source: random.Random = field(default_factory=lambda: random.Random(NAMES_SEED))  # noqa: S311 - names, not secrets
    damaged: bool = False

    def run(self) -> AbstractAsyncContextManager[BlobStore]:
        return self._run()

    @asynccontextmanager
    async def _run(self) -> AsyncGenerator[BlobStore]:
        async with open_run(
            {HOME_VARIABLE: str(self.location)},
            platform=sys.platform,
            home=self.outside,
            access=Access(user=os.geteuid()),
            clock=SystemClock(),
            source=self.source,
            notice=lambda notice: notice,
            options=RunOptions(disk=self.disk),
        ) as run:
            yield run.blobs

    def damage(self, raw_sha256: str, damage: Damage) -> None:
        self.damaged = True
        path = self.location / blob_path(raw_sha256)
        if damage is Damage.REMOVE:
            path.unlink()
        elif damage is Damage.LINK:
            path.unlink()
            path.symlink_to(self.outside / "elsewhere")
        elif damage is Damage.DIRECTORY:
            path.unlink()
            path.mkdir()
        else:
            data = path.read_bytes()
            if damage is Damage.TRUNCATE:
                changed = data[:-1]
            else:
                middle = len(data) // 2
                changed = data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1 :]
            path.chmod(0o600)
            path.write_bytes(changed)
            path.chmod(0o444)

    def set_free_space(self, free: int) -> None:
        self.disk.free = free


@contextmanager
def open_real(directory: Path) -> Generator[StoreHarness]:
    """Open the store on disk, in a fresh directory of the test's own.

    Once the test ends, the store checker, the store's independent witness,
    checks the store at rest, unless the test changed a blob's file; partial
    files that a failed run kept may remain.

    Args:
        directory: The test's own temporary directory.

    Yields:
        The harness.
    """
    outside = directory / "outside"
    outside.mkdir()
    (outside / "elsewhere").write_bytes(b"a file outside the store\n")
    harness = _RealHarness(directory / "store", outside)
    yield harness
    if not harness.damaged and harness.location.exists():
        violations = check_store(
            harness.location, temporaries=(Temporary.PARTIAL,), root_created=True
        )
        assert violations == []


HARNESSES: dict[str, Callable[[Path], AbstractContextManager[StoreHarness]]] = {
    "memory": open_memory,
    "real": open_real,
}
"""Every implementation of the port that the contract suite runs, by name.

Each opener takes the test's own temporary directory, where a store on disk
makes its root, and yields the harness, which it closes after the test.
"""


@pytest.fixture(params=sorted(HARNESSES))
def harness(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[StoreHarness]:
    """Give each contract test one implementation of the port in turn.

    Args:
        request: The requesting test's context, which names the
            implementation.
        tmp_path: The test's own temporary directory.

    Yields:
        The implementation's harness.
    """
    with HARNESSES[str(request.param)](tmp_path) as opened:
        yield opened


FILES = "files.example.org"
"""A file host that resumes with a strong ETag."""

NEVER = "never.example.org"
"""A file host that never resumes."""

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
OTHER_STRONG = '"v2"'
WEAK = 'W/"v1"'
PLAIN = b"a file, stored as it was served\n"
OTHER = b"another file, of PLAIN's length\n"
CONTENT = b"a table of records\n" * 40
PACKED = gzip.compress(CONTENT, mtime=0)
REPACKED = gzip.compress(CONTENT, mtime=1)
BROKEN = PACKED[:-4]
LARGE = random.Random(7).randbytes((1 << 16) * 3 + 5)  # noqa: S311 - test data, not secrets


def url(path: str, host: str = FILES) -> ParsedUrl:
    """Parse a URL on one of the policy's hosts.

    Args:
        path: The path.
        host: The host.

    Returns:
        The parsed URL.
    """
    return parse_url(f"https://{host}{path}", POLICY.origins)


A = url("/a.bin")
B = url("/b.bin")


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
        final: The URL that answered after a redirect, or `None` when the
            request's own did.

    Returns:
        The head.
    """
    answered = target if final is None else final
    return FileHead(url_sha256=url_sha256(answered.text), length=len(data), etag=etag)


def downloaded(
    head: FileHead, data: bytes, encoding: ContentEncoding = ContentEncoding.IDENTITY
) -> Downloaded:
    """Give what a download returns for a whole file.

    Args:
        head: The head that began the file.
        data: The file.
        encoding: Its content encoding as served.

    Returns:
        The download's result.
    """
    return Downloaded(
        raw_sha256=digest(data),
        head=head,
        content_encoding=encoding,
        attempts=1,
        restarts=0,
    )


def record(data: bytes, content: bytes | None = None) -> BlobRecord:
    """Give a blob's record.

    Args:
        data: The blob's bytes as served.
        content: Its content, when it is gzip.

    Returns:
        The record.
    """
    return BlobRecord(
        raw_sha256=digest(data),
        size=len(data),
        content_sha256=digest(data if content is None else content),
    )


async def write(
    download: StoreDownload, *chunks: bytes, head: FileHead | None = None
) -> None:
    """Write into a download's partial file in a worker thread, as a download does.

    Args:
        download: The store's side of the download.
        *chunks: The bytes to append.
        head: The head to start the partial file over with first, or `None`
            to append to what it holds.
    """
    sink = download.sink

    def run() -> None:
        if head is not None:
            sink.start_over(head)
        for chunk in chunks:
            sink.append(chunk)

    await anyio.to_thread.run_sync(run)


async def held(download: StoreDownload) -> bytes:
    """Read back what a download's partial file holds, in a worker thread.

    Args:
        download: The store's side of the download.

    Returns:
        The bytes, which are as many as the sink says it holds.
    """
    sink = download.sink

    def run() -> bytes:
        data = b"".join(sink.read_back())
        assert len(data) == sink.held()
        return data

    return await anyio.to_thread.run_sync(run)


async def fetch(
    store: BlobStore,
    target: ParsedUrl,
    data: bytes,
    *,
    head: FileHead | None = None,
    encoding: ContentEncoding = ContentEncoding.IDENTITY,
) -> Promoted:
    """Download a whole file into the store and promote it.

    Args:
        store: The store.
        target: The request's URL.
        data: The file.
        head: The head of the 200 that served it; by default one from the
            request's own URL with a strong ETag.
        encoding: Its content encoding as served.

    Returns:
        What the promotion returned.
    """
    served = head_of(target, data) if head is None else head
    async with store.open_download(target, policy=POLICY) as download:
        await write(download, data, head=served)
        return await download.promote(downloaded(served, data, encoding))


async def read(store: BlobStore, raw_sha256: str) -> bytes:
    """Read a whole blob.

    Args:
        store: The store.
        raw_sha256: The blob's digest string.

    Returns:
        Its bytes.
    """
    async with aclosing(store.read_blob(raw_sha256)) as chunks:
        return b"".join([chunk async for chunk in chunks])


async def offered(
    store: BlobStore, target: ParsedUrl
) -> tuple[FileHead | None, str | None]:
    """Open a download and close it at once, to see what the store offers it.

    Args:
        store: The store.
        target: The request's URL.

    Returns:
        The head of a partial file to resume, and the ETag to revalidate with.
    """
    async with store.open_download(target, policy=POLICY) as download:
        return download.partial, download.etag


@contextmanager
def refused(
    error: type[ProvsnapError], code: str, *, names: str | None = None
) -> Generator[None]:
    """Expect a block to raise one exact class with its code.

    Args:
        error: The class; a subclass does not count.
        code: Its string code.
        names: Text that the message must hold, as a blob's digest, or `None`.

    Yields:
        Nothing; the block runs inside.
    """
    with pytest.raises(error) as caught:
        yield
    assert type(caught.value) is error
    assert caught.value.code == code
    if names is not None:
        assert names in str(caught.value)


def mismatch(raw_sha256: str) -> AbstractContextManager[None]:
    """Expect `store.blob_mismatch`, whose message names the blob by its digest.

    Args:
        raw_sha256: The blob's digest string.

    Returns:
        The expectation.
    """
    return refused(BlobMismatchError, "store.blob_mismatch", names=raw_sha256)


def unusable(raw_sha256: str) -> AbstractContextManager[None]:
    """Expect `store.unusable`, whose message names the blob's path.

    The path holds the digest's 64 hexadecimal digits.

    Args:
        raw_sha256: The blob's digest string.

    Returns:
        The expectation.
    """
    hexes = raw_sha256.removeprefix("sha256:")
    return refused(StoreUnusableError, "store.unusable", names=hexes)


def no_space() -> AbstractContextManager[None]:
    """Expect `store.no_space`.

    Returns:
        The expectation.
    """
    return refused(NoSpaceError, "store.no_space")


def misuse() -> AbstractContextManager[None]:
    """Expect the internal error of misuse by provsnap's own code.

    Returns:
        The expectation.
    """
    return refused(InternalError, "internal")


@contextmanager
def gzip_refused() -> Generator[None]:
    """Expect `artifact.gzip_invalid`, with the origin of bytes fetched in this run.

    Yields:
        Nothing; the block runs inside.
    """
    with pytest.raises(InvalidGzipError) as caught:
        yield
    assert type(caught.value) is InvalidGzipError
    assert caught.value.code == "artifact.gzip_invalid"
    assert caught.value.origin is Origin.UPSTREAM


class _RunFailedError(UpstreamError):
    """An upstream error that ends a run in a test, as a failed download does."""


def failed() -> _RunFailedError:
    """Give the error that ends a run in a test.

    Returns:
        The error.
    """
    msg = "the test's upstream failed"
    return _RunFailedError(msg, status=503)


@asynccontextmanager
async def failing_run(harness: StoreHarness) -> AsyncGenerator[BlobStore]:
    """Run a run that ends by an error once its block ends.

    Args:
        harness: The store's harness.

    Yields:
        The run's store.
    """
    with contextlib.suppress(_RunFailedError):
        async with harness.run() as store:
            yield store
            raise failed()


async def stop(scope: anyio.CancelScope, ending: str) -> None:
    """End a run in one of the ways that is not its own normal return.

    Args:
        scope: A cancel scope around the run, for a cancellation.
        ending: `error`, `errors` for an error inside an exception group,
            `interrupt`, `interrupts` for one inside a group, or
            `cancellation`.

    Raises:
        KeyboardInterrupt: For an interrupt.
        BaseExceptionGroup: For an error or an interrupt inside a group.
    """
    if ending == "cancellation":
        scope.cancel()
        await anyio.lowlevel.checkpoint()
    elif ending == "interrupt":
        raise KeyboardInterrupt
    elif ending == "interrupts":
        msg = "the run's tasks were interrupted"
        raise BaseExceptionGroup(msg, [KeyboardInterrupt()])
    elif ending == "errors":
        msg = "the run's tasks failed"
        raise ExceptionGroup(msg, [failed()])
    else:
        raise failed()


async def test_an_empty_store_holds_no_blob(harness: StoreHarness) -> None:
    """An empty store finds no blob by either digest."""
    async with harness.run() as store:
        assert not await store.has_blob(digest(PLAIN))
        assert await store.find_blob(digest(PLAIN)) is None


async def test_a_body_is_found_by_either_digest(harness: StoreHarness) -> None:
    """A stored body is found by either digest, in later runs too."""
    async with harness.run() as store:
        assert await store.put_body(PLAIN, ContentEncoding.IDENTITY) == Promoted(
            blob=record(PLAIN), healed=False
        )
        assert await store.has_blob(digest(PLAIN))
        assert await store.find_blob(digest(PLAIN)) == record(PLAIN)
    async with harness.run() as store:
        assert await store.has_blob(digest(PLAIN))
        assert await read(store, digest(PLAIN)) == PLAIN


async def test_a_gzip_body_is_stored_as_served(harness: StoreHarness) -> None:
    """A gzip body is kept as served, and found by the digest of its decoded data."""
    async with harness.run() as store:
        promoted = await store.put_body(PACKED, ContentEncoding.GZIP)
        assert promoted == Promoted(blob=record(PACKED, CONTENT), healed=False)
        assert await read(store, digest(PACKED)) == PACKED
        assert await store.find_blob(digest(CONTENT)) == record(PACKED, CONTENT)
        assert await store.find_blob(digest(PACKED)) is None


async def test_a_body_stored_twice_is_one_blob(harness: StoreHarness) -> None:
    """Storing a body that the store holds keeps the one blob, whatever its encoding."""
    async with harness.run() as store:
        first = await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        second = await store.put_body(PLAIN, ContentEncoding.GZIP)
        assert first == second == Promoted(blob=record(PLAIN), healed=False)


async def test_a_lookup_by_content_returns_the_first_raw_digest_present(
    harness: StoreHarness,
) -> None:
    """Of the blobs of one content that are present, the first raw digest is found."""
    # One content, served three ways: as it is, and packed under two headers.
    blobs = sorted(
        [record(CONTENT), record(PACKED, CONTENT), record(REPACKED, CONTENT)],
        key=lambda blob: blob.raw_sha256,
    )
    async with harness.run() as store:
        for data in (REPACKED, CONTENT, PACKED):
            await store.put_body(data, ContentEncoding.IDENTITY)
        assert await store.find_blob(digest(CONTENT)) == blobs[0]
        harness.damage(blobs[0].raw_sha256, Damage.TRUNCATE)
        assert await store.find_blob(digest(CONTENT)) == blobs[1]
        harness.damage(blobs[1].raw_sha256, Damage.REMOVE)
        assert await store.find_blob(digest(CONTENT)) == blobs[2]
        harness.damage(blobs[2].raw_sha256, Damage.TRUNCATE)
        assert await store.find_blob(digest(CONTENT)) is None


@pytest.mark.parametrize("damage", [Damage.TRUNCATE, Damage.REMOVE])
async def test_a_blob_that_is_resized_or_missing_is_absent(
    harness: StoreHarness, damage: Damage
) -> None:
    """A blob whose file is missing or of another size than its row's is absent."""
    async with harness.run() as store:
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        harness.damage(digest(PLAIN), damage)
        assert not await store.has_blob(digest(PLAIN))
        assert await store.find_blob(digest(PLAIN)) is None


@pytest.mark.parametrize("damage", [Damage.LINK, Damage.DIRECTORY])
async def test_an_entry_that_is_no_regular_file_is_refused(
    harness: StoreHarness, damage: Damage
) -> None:
    """A link or a directory under a digest's name is refused by every lookup."""
    raw = digest(PLAIN)
    async with harness.run() as store:
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        harness.damage(raw, damage)
        with unusable(raw):
            await store.has_blob(raw)
        with unusable(raw):
            await store.find_blob(raw)
        with unusable(raw):
            await read(store, raw)


@pytest.mark.parametrize(
    "value",
    [
        "sha256:" + "A" * 64,
        "sha256:" + "0" * 63,
        "md5:" + "0" * 64,
        "sha256:../" + "0" * 61,
        untyped(None),
    ],
    ids=["uppercase", "short", "algorithm", "parent", "none"],
)
async def test_a_malformed_digest_is_misuse(harness: StoreHarness, value: str) -> None:
    """A digest that breaks the grammar is misuse by provsnap's own code."""
    async with harness.run() as store:
        with misuse():
            await store.has_blob(value)
        with misuse():
            await store.find_blob(value)
        with misuse():
            await read(store, value)


async def test_a_read_yields_the_bytes_in_order(harness: StoreHarness) -> None:
    """A read yields a blob's bytes in order, an empty blob's included."""
    async with harness.run() as store:
        await store.put_body(LARGE, ContentEncoding.IDENTITY)
        assert await read(store, digest(LARGE)) == LARGE
        await store.put_body(b"", ContentEncoding.IDENTITY)
        assert await read(store, digest(b"")) == b""


async def test_a_changed_byte_fails_once_every_chunk_is_read(
    harness: StoreHarness,
) -> None:
    """A blob changed in one byte, its size kept, fails after its last chunk."""
    raw = digest(LARGE)
    async with harness.run() as store:
        await store.put_body(LARGE, ContentEncoding.IDENTITY)
        harness.damage(raw, Damage.FLIP)
        assert await store.has_blob(raw)
        received = bytearray()
        with mismatch(raw):
            async with aclosing(store.read_blob(raw)) as chunks:
                async for chunk in chunks:
                    received += chunk
        assert len(received) == len(LARGE)
        assert bytes(received) != LARGE


@pytest.mark.parametrize("damage", [Damage.TRUNCATE, Damage.REMOVE])
async def test_a_blob_that_is_resized_or_missing_fails_before_any_chunk(
    harness: StoreHarness, damage: Damage
) -> None:
    """A read of a blob that is no longer whole fails before it yields a byte."""
    raw = digest(LARGE)
    async with harness.run() as store:
        await store.put_body(LARGE, ContentEncoding.IDENTITY)
        harness.damage(raw, damage)
        received: list[bytes] = []
        with mismatch(raw):
            async with aclosing(store.read_blob(raw)) as chunks:
                async for chunk in chunks:
                    received.append(chunk)  # noqa: PERF401 - each chunk is seen as it comes
        assert received == []


async def test_a_failed_read_drops_the_revalidation(harness: StoreHarness) -> None:
    """After a failed read, the file is downloaded whole, healed, and revalidated."""
    raw = digest(PLAIN)
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
        harness.damage(raw, Damage.FLIP)
        assert await offered(store, A) == (None, STRONG)
        with mismatch(raw):
            await read(store, raw)
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)
        assert await fetch(store, A, PLAIN) == Promoted(blob=record(PLAIN), healed=True)
        assert await read(store, raw) == PLAIN
        assert await offered(store, A) == (None, STRONG)


@pytest.mark.parametrize("damage", [Damage.FLIP, Damage.TRUNCATE, Damage.REMOVE])
async def test_a_body_heals_a_blob_that_fails_its_check(
    harness: StoreHarness, damage: Damage
) -> None:
    """Storing a body replaces a file under its name that fails its check."""
    async with harness.run() as store:
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        harness.damage(digest(PLAIN), damage)
        promoted = await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        healed = damage is not Damage.REMOVE
        assert promoted == Promoted(blob=record(PLAIN), healed=healed)
        assert await read(store, digest(PLAIN)) == PLAIN


@pytest.mark.parametrize("damage", [Damage.FLIP, Damage.TRUNCATE])
async def test_a_download_heals_a_blob_that_fails_its_check(
    harness: StoreHarness, damage: Damage
) -> None:
    """A promotion replaces a file under its name that fails its check, and says so."""
    async with harness.run() as store:
        await fetch(store, A, PACKED)
        harness.damage(digest(PACKED), damage)
        assert await fetch(store, A, PACKED) == Promoted(
            blob=record(PACKED, CONTENT), healed=True
        )
        assert await read(store, digest(PACKED)) == PACKED


async def test_a_download_keeps_a_blob_that_passes_its_check(
    harness: StoreHarness,
) -> None:
    """A promotion keeps a whole blob under its name, and heals nothing."""
    async with harness.run() as store:
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert await fetch(store, A, PLAIN) == Promoted(
            blob=record(PLAIN), healed=False
        )


@pytest.mark.parametrize("damage", [Damage.LINK, Damage.DIRECTORY])
async def test_storing_refuses_an_entry_that_is_no_regular_file(
    harness: StoreHarness, damage: Damage
) -> None:
    """A body or a download never replaces a link or a directory under its name."""
    raw = digest(PLAIN)
    async with harness.run() as store:
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        harness.damage(raw, damage)
        with unusable(raw):
            await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        with unusable(raw):
            await fetch(store, A, PLAIN)
        with unusable(raw):
            await store.has_blob(raw)


async def test_a_gzip_body_that_the_decoder_rejects(harness: StoreHarness) -> None:
    """A gzip body that the decoder rejects is upstream data, and is not stored."""
    async with harness.run() as store:
        with gzip_refused():
            await store.put_body(BROKEN, ContentEncoding.GZIP)
        assert not await store.has_blob(digest(BROKEN))


async def test_a_body_needs_its_length_free(harness: StoreHarness) -> None:
    """A body is stored only when the disk has its length free."""
    async with harness.run() as store:
        harness.set_free_space(len(PLAIN) - 1)
        with no_space():
            await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert not await store.has_blob(digest(PLAIN))
        harness.set_free_space(len(PLAIN))
        await store.put_body(PLAIN, ContentEncoding.IDENTITY)
        assert await store.has_blob(digest(PLAIN))


async def test_the_preflight_compares_free_space_with_the_total(
    harness: StoreHarness,
) -> None:
    """The preflight passes a total up to the free space, and refuses one above."""
    harness.set_free_space(100)
    async with harness.run() as store:
        await store.preflight(0)
        await store.preflight(100)
        with no_space():
            await store.preflight(101)


async def test_misused_bodies_and_totals(harness: StoreHarness) -> None:
    """A body, an encoding, or a total of the wrong kind is misuse."""
    async with harness.run() as store:
        with misuse():
            await store.put_body(untyped("text"), ContentEncoding.IDENTITY)
        with misuse():
            await store.put_body(PLAIN, untyped("gzip"))
        with misuse():
            await store.preflight(-1)
        with misuse():
            await store.preflight(untyped(1.5))


async def test_a_url_outside_the_policy_is_misuse(harness: StoreHarness) -> None:
    """A download of a URL whose origin is not a host of the policy is misuse."""
    elsewhere = UrlOrigin("elsewhere.example.org")
    target = parse_url("https://elsewhere.example.org/a.bin", [elsewhere])
    async with harness.run() as store:
        with misuse():
            async with store.open_download(target, policy=POLICY):
                pass


async def test_a_new_download_has_its_key_and_an_empty_partial(
    harness: StoreHarness,
) -> None:
    """A new download is keyed by its URL, and resumes and revalidates nothing."""
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        assert download.request_key == url_sha256(A.text)
        assert download.partial is None
        assert download.etag is None
        assert await held(download) == b""


async def test_a_download_is_promoted_from_its_partial(harness: StoreHarness) -> None:
    """The bytes written into the partial file become the blob."""
    head = head_of(A, LARGE)
    async with harness.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, LARGE[:100], head=head)
            await write(download, LARGE[100:])
            assert await held(download) == LARGE
            promoted = await download.promote(downloaded(head, LARGE))
        assert promoted == Promoted(blob=record(LARGE), healed=False)
        assert await read(store, digest(LARGE)) == LARGE


async def test_a_gzip_file_is_promoted_as_served(harness: StoreHarness) -> None:
    """A gzip file is kept as served, and found by the digest of its decoded data."""
    async with harness.run() as store:
        assert await fetch(store, A, PACKED) == Promoted(
            blob=record(PACKED, CONTENT), healed=False
        )
        assert await store.find_blob(digest(CONTENT)) == record(PACKED, CONTENT)


async def test_starting_over_needs_the_length_and_the_unpacked_size_free(
    harness: StoreHarness,
) -> None:
    """A partial starts over only when the disk has its length and unpacked size."""
    head = head_of(A, PLAIN)
    async with harness.run() as store:
        harness.set_free_space(len(PLAIN) + 10 - 1)
        async with store.open_download(A, policy=POLICY, unpacked=10) as download:
            with no_space():
                await write(download, head=head)
        harness.set_free_space(len(PLAIN) + 10)
        async with store.open_download(A, policy=POLICY, unpacked=10) as download:
            await write(download, PLAIN, head=head)
            await download.promote(downloaded(head, PLAIN))
        assert await store.has_blob(digest(PLAIN))


async def test_the_second_pass_refuses_a_partial_that_is_not_the_download(
    harness: StoreHarness,
) -> None:
    """A partial whose bytes are not the download's is refused, and never kept."""
    head = head_of(A, PLAIN)
    async with failing_run(harness) as store:
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, PLAIN, head=head)
            with mismatch(digest(OTHER)):
                await download.promote(downloaded(head, OTHER))
        assert not await store.has_blob(digest(PLAIN))
        assert not await store.has_blob(digest(OTHER))
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)


async def test_a_partial_of_another_length_than_the_download_is_refused(
    harness: StoreHarness,
) -> None:
    """A partial that does not hold the download's length is refused, and never kept."""
    head = head_of(A, PLAIN)
    async with failing_run(harness) as store:
        async with store.open_download(A, policy=POLICY) as download:
            await write(download, PLAIN[:-1], head=head)
            with mismatch(digest(PLAIN)):
                await download.promote(downloaded(head, PLAIN))
        assert not await store.has_blob(digest(PLAIN))
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)


async def test_the_second_pass_refuses_gzip_that_the_decoder_rejects(
    harness: StoreHarness,
) -> None:
    """A gzip file that the decoder rejects is upstream data, and is never kept."""
    async with failing_run(harness) as store:
        with gzip_refused():
            await fetch(store, A, BROKEN)
        assert not await store.has_blob(digest(BROKEN))
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)


async def test_a_download_is_ended_once(harness: StoreHarness) -> None:
    """A download is promoted or takes its stored blob once, and then neither."""
    head = head_of(A, PLAIN)
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, PLAIN, head=head)
        await download.promote(downloaded(head, PLAIN))
        with misuse():
            await download.promote(downloaded(head, PLAIN))
        with misuse():
            await download.take_stored(NotModified(etag=STRONG, attempts=1))


async def test_a_download_with_nothing_to_revalidate_takes_no_stored_blob(
    harness: StoreHarness,
) -> None:
    """A download that offered no ETag has no stored blob to take."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN, head=head_of(A, PLAIN, etag=WEAK))
        async with store.open_download(A, policy=POLICY) as download:
            assert download.etag is None
            with misuse():
                await download.take_stored(NotModified(etag=WEAK, attempts=1))


async def test_two_promotions_of_one_digest_at_once_leave_one_blob(
    harness: StoreHarness,
) -> None:
    """Two downloads of one file promoted at once leave one whole blob."""
    results: list[Promoted] = []
    async with harness.run() as store:

        async def one(target: ParsedUrl) -> None:
            results.append(await fetch(store, target, LARGE))

        async with anyio.create_task_group() as group:
            group.start_soon(lambda: one(A))
            group.start_soon(lambda: one(B))
        assert results == [Promoted(blob=record(LARGE), healed=False)] * 2
        assert await store.find_blob(digest(LARGE)) == record(LARGE)
        assert await read(store, digest(LARGE)) == LARGE


async def test_a_strong_etag_from_the_request_url_is_revalidated(
    harness: StoreHarness,
) -> None:
    """A file served whole from its request's URL with a strong ETag is revalidated."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
        assert await offered(store, A) == (None, STRONG)
    async with harness.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            assert (download.partial, download.etag) == (None, STRONG)
            taken = await download.take_stored(NotModified(etag=STRONG, attempts=1))
        assert taken == record(PLAIN)
        assert await offered(store, B) == (None, None)


@pytest.mark.parametrize(
    "head",
    [
        head_of(A, PLAIN, etag=WEAK),
        head_of(A, PLAIN, etag=None),
        head_of(A, PLAIN, final=url("/moved/a.bin")),
    ],
    ids=["weak", "none", "redirected"],
)
async def test_no_revalidation_without_a_strong_etag_from_the_request_url(
    harness: StoreHarness, head: FileHead
) -> None:
    """A file with a weak ETag, with none, or behind a redirect is never revalidated."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN, head=head)
        assert await store.has_blob(digest(PLAIN))
        assert await offered(store, A) == (None, None)


@pytest.mark.parametrize("damage", [Damage.TRUNCATE, Damage.REMOVE])
async def test_no_etag_is_offered_for_a_blob_that_is_resized_or_missing(
    harness: StoreHarness, damage: Damage
) -> None:
    """A request is revalidated only while its blob is whole at its row's size."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
        assert await offered(store, A) == (None, STRONG)
        harness.damage(digest(PLAIN), damage)
        assert await offered(store, A) == (None, None)


async def test_a_heal_drops_every_revalidation_of_the_healed_blob(
    harness: StoreHarness,
) -> None:
    """A heal drops the old blob's revalidation of every request, then adds its own."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
        await fetch(store, B, PLAIN)
        harness.damage(digest(PLAIN), Damage.FLIP)
        assert await fetch(store, B, PLAIN) == Promoted(blob=record(PLAIN), healed=True)
        assert await offered(store, A) == (None, None)
        assert await offered(store, B) == (None, STRONG)


async def test_a_changed_file_replaces_the_revalidation(harness: StoreHarness) -> None:
    """A new file served for a revalidated request is revalidated with its own ETag."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
    head = head_of(A, OTHER, etag=OTHER_STRONG)
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        assert download.etag == STRONG
        # The host answered with a new file, not a 304.
        await write(download, OTHER, head=head)
        await download.promote(downloaded(head, OTHER))
    async with harness.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            assert download.etag == OTHER_STRONG
            answer = NotModified(etag=OTHER_STRONG, attempts=1)
            taken = await download.take_stored(answer)
        assert taken == record(OTHER)


async def test_a_request_with_a_partial_to_resume_is_not_revalidated(
    harness: StoreHarness,
) -> None:
    """A download that resumes a partial file sends no ETag to revalidate with."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
    head = head_of(A, OTHER, etag=OTHER_STRONG)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        assert download.etag == STRONG
        await write(download, OTHER[:5], head=head)
    async with harness.run() as store:
        assert await offered(store, A) == (head, None)


async def test_a_download_handed_another_result_promotes_its_own_partial(
    harness: StoreHarness,
) -> None:
    """A result handed to another download is checked against that one's partial."""
    head_a, head_b = head_of(A, PLAIN), head_of(B, OTHER)
    async with harness.run() as store:
        async with (
            store.open_download(A, policy=POLICY) as first,
            store.open_download(B, policy=POLICY) as second,
        ):
            await write(first, PLAIN, head=head_a)
            await write(second, OTHER, head=head_b)
            with mismatch(digest(OTHER)):
                await first.promote(downloaded(head_b, OTHER))
            assert not await store.has_blob(digest(OTHER))
            assert not await store.has_blob(digest(PLAIN))
            promoted = await second.promote(downloaded(head_b, OTHER))
        assert promoted == Promoted(blob=record(OTHER), healed=False)
        assert await read(store, digest(OTHER)) == OTHER
        assert await offered(store, A) == (None, None)
        assert await offered(store, B) == (None, STRONG)


async def test_the_same_file_handed_across_promotes_each_own_partial(
    harness: StoreHarness,
) -> None:
    """Two downloads of one file each promote their own partial, either result given."""
    head_a, head_b = head_of(A, PLAIN), head_of(B, PLAIN)
    expected = Promoted(blob=record(PLAIN), healed=False)
    async with harness.run() as store:
        async with (
            store.open_download(A, policy=POLICY) as first,
            store.open_download(B, policy=POLICY) as second,
        ):
            await write(first, PLAIN, head=head_a)
            await write(second, PLAIN, head=head_b)
            assert await first.promote(downloaded(head_b, PLAIN)) == expected
            assert await second.promote(downloaded(head_b, PLAIN)) == expected
        assert await offered(store, B) == (None, STRONG)


async def test_a_not_modified_answer_takes_the_blob_of_its_own_request(
    harness: StoreHarness,
) -> None:
    """A "not modified" answer handed to another download takes that download's blob."""
    async with harness.run() as store:
        await fetch(store, A, PLAIN)
        await fetch(store, B, OTHER)
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as first,
        store.open_download(B, policy=POLICY) as second,
    ):
        answer_a = NotModified(etag=STRONG, attempts=1)
        answer_b = NotModified(etag=STRONG, attempts=2)
        assert await first.take_stored(answer_b) == record(PLAIN)
        assert await second.take_stored(answer_a) == record(OTHER)


async def test_a_partial_that_could_resume_is_kept_when_the_run_fails(
    harness: StoreHarness,
) -> None:
    """A run that fails keeps a resumable partial, and the next run resumes it."""
    head = head_of(A, LARGE)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=head)
    async with harness.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            assert (download.partial, download.etag) == (head, None)
            assert await held(download) == LARGE[:1000]
            await write(download, LARGE[1000:])
            promoted = await download.promote(downloaded(head, LARGE))
        assert promoted == Promoted(blob=record(LARGE), healed=False)
    async with harness.run() as store:
        assert await offered(store, A) == (None, STRONG)


@pytest.mark.parametrize(
    "ending", ["error", "errors", "interrupt", "interrupts", "cancellation"]
)
async def test_a_partial_that_could_resume_is_kept_on_any_end_but_a_return(
    harness: StoreHarness, ending: str
) -> None:
    """A run stopped by an error, an interrupt, or a cancellation keeps its partial."""
    head = head_of(A, LARGE)
    with (
        anyio.CancelScope() as scope,
        contextlib.suppress(_RunFailedError, KeyboardInterrupt),
    ):
        async with harness.run() as store:
            async with store.open_download(A, policy=POLICY) as download:
                await write(download, LARGE[:1000], head=head)
            await stop(scope, ending)
    assert scope.cancel_called is (ending == "cancellation")
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        assert (download.partial, download.etag) == (head, None)
        assert await held(download) == LARGE[:1000]


async def test_a_partial_is_removed_when_the_run_returns(harness: StoreHarness) -> None:
    """A run that returns normally keeps no partial file."""
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=head_of(A, LARGE))
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)


async def test_starting_over_empties_the_partial_and_replaces_its_head(
    harness: StoreHarness,
) -> None:
    """A resumed partial that starts over holds nothing, and keeps the new head."""
    first = head_of(A, LARGE)
    second = head_of(A, PACKED, etag=OTHER_STRONG)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=first)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        assert download.partial == first
        await write(download, head=second)
        assert await held(download) == b""
        await write(download, PACKED[:10])
    async with harness.run() as store:
        async with store.open_download(A, policy=POLICY) as download:
            assert download.partial == second
            assert await held(download) == PACKED[:10]
            await write(download, PACKED[10:])
            promoted = await download.promote(downloaded(second, PACKED))
        assert promoted == Promoted(blob=record(PACKED, CONTENT), healed=False)


@pytest.mark.parametrize(
    ("target", "etag"),
    [(A, WEAK), (A, None), (url("/a.bin", NEVER), STRONG)],
    ids=["weak", "no-etag", "host-never-resumes"],
)
async def test_a_partial_that_could_not_resume_is_removed_when_the_run_fails(
    harness: StoreHarness, target: ParsedUrl, etag: str | None
) -> None:
    """A failed run keeps no partial without a strong ETag from a host that resumes."""
    async with (
        failing_run(harness) as store,
        store.open_download(target, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=head_of(target, LARGE, etag=etag))
    async with (
        harness.run() as store,
        store.open_download(target, policy=POLICY) as download,
    ):
        assert download.partial is None
        assert await held(download) == b""


async def test_a_partial_without_a_head_is_removed_when_the_run_fails(
    harness: StoreHarness,
) -> None:
    """A failed run keeps no partial file that never stored a head."""
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY),
    ):
        pass
    async with harness.run() as store:
        assert await offered(store, A) == (None, None)


async def test_a_partial_that_another_run_holds_is_left_alone(
    harness: StoreHarness,
) -> None:
    """Of two runs at once, only one takes a kept partial; the other starts its own."""
    head = head_of(A, LARGE)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=head)
    async with (
        harness.run() as first,
        harness.run() as second,
        first.open_download(A, policy=POLICY) as taken,
        second.open_download(A, policy=POLICY) as other,
    ):
        assert taken.partial == head
        assert await held(taken) == LARGE[:1000]
        assert other.partial is None
        assert await held(other) == b""


async def test_a_resumed_partial_needs_the_rest_and_the_unpacked_size_free(
    harness: StoreHarness,
) -> None:
    """A partial is resumed only when the disk has the rest of its length and more."""
    head = head_of(A, LARGE)
    async with (
        failing_run(harness) as store,
        store.open_download(A, policy=POLICY) as download,
    ):
        await write(download, LARGE[:1000], head=head)
    need = len(LARGE) - 1000 + 10
    harness.set_free_space(need - 1)
    async with failing_run(harness) as store:
        with no_space():
            async with store.open_download(A, policy=POLICY, unpacked=10):
                pass
    harness.set_free_space(need)
    async with (
        harness.run() as store,
        store.open_download(A, policy=POLICY, unpacked=10) as download,
    ):
        assert download.partial == head
        assert await held(download) == LARGE[:1000]
