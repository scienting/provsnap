# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""An in-memory `BlobStore`, for tests (ADR 0008).

`MemoryStorage` holds in memory what a store keeps on disk from one run to
the next: each blob's file, the partial files, and the catalog's rows of
blobs, encodings, revalidation, and partial files. Its
`run` opens one run's `MemoryBlobStore` on it and closes it as the run ends,
so a test can run several runs in turn, or at once, on one storage.

The store follows the `BlobStore` port and the store's design, and passes
the contract suite of `tests/contract/test_blob_store.py`, which the real
store passes too:

- A lookup trusts a blob's file only when it is a regular file of its row's
  size, and refuses a link or a directory under a digest's name
  (ADR 0072, ADR 0073).
- A read hashes the bytes as it yields them. It fails with
  `store.blob_mismatch` when the file is missing, has another size than its
  row's, or does not hash to its name, and drops the blob's revalidation
  rows first (ADR 0072).
- A promotion takes only what a download returned. It reads the partial
  file once more, computing both digests, heals a file under the digest's
  name that fails its check, and corrects a blob row that disagrees with
  the bytes it verified (ADR 0072). A file download from its request's own
  URL with a strong ETag gains a revalidation row (ADR 0077).
- A download's partial file is keyed by the digest of its request's URL. A
  later download of the same request takes one that no run holds and that
  has its head stored. A run's end keeps it for a later run when the
  partial could resume and the run ends in any way but its own normal
  return: by an error, an interrupt, or a cancellation (ADR 0075). A
  download that resumes no partial revalidates the blob that its request
  fetched before.
- Free space is a number that the test sets, and each check of it follows
  ADR 0076: a run's declared total, a partial that starts over or resumes,
  and an API body.

It takes shortcuts where nothing that a caller can observe depends on them:
a file is bytes in memory, nothing is synced, and the store lock is not
modeled. A sink still writes its partial file's head in the event loop's
thread, through `anyio.from_thread`, as the real store does, so a caller
that calls it outside a worker thread fails here too. `damage` stands for
what can happen to a blob's file on disk, for the tests of the store's
checks.
"""

import hashlib
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
from random import Random
from typing import Protocol

import anyio
import anyio.lowlevel
from anyio import from_thread

from provsnap._core.artifacts import content_sha256
from provsnap._core.canonical import digest, is_digest_string, misuse
from provsnap._core.errors import InternalError, InvalidGzipError, Origin
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import GroupPolicy, ResumeRule
from provsnap._net.urls import ParsedUrl
from provsnap._ports import (
    BlobRecord,
    ContentEncoding,
    NotModified,
    PartialRow,
    Promoted,
    RevalidationRow,
)
from provsnap._store.errors import (
    BlobMismatchError,
    NoSpaceError,
    StoreUnusableError,
)
from provsnap._store.layout import NAME_BITS, NAME_DRAWS

DEFAULT_FREE_SPACE = 1 << 50
"""The free space of a storage whose test sets none, more than any test writes."""

DEFAULT_CHUNK = 1 << 16
"""The size of the chunks that a read yields and a sink reads back."""

CREATED = datetime(2026, 1, 1, tzinfo=UTC)
"""When every partial file of a storage was made, unless a clock is given."""


class Damage(Enum):
    """What may happen to a blob's file on disk, outside the store."""

    FLIP = auto()
    """One byte is changed, and the size is kept."""

    TRUNCATE = auto()
    """The last byte is cut off."""

    REMOVE = auto()
    """The file is removed, and its row is kept."""

    LINK = auto()
    """A symbolic link takes the file's place."""

    DIRECTORY = auto()
    """A directory takes the file's place."""


class RandomBits(Protocol):
    """A source of random bits, as `random.Random` is one."""

    def getrandbits(self, k: int, /) -> int:
        """Draw random bits.

        Args:
            k: How many.

        Returns:
            A number of `k` random bits.
        """
        ...


class WallClock(Protocol):
    """What the storage reads of a `Clock`: the wall-clock time."""

    def wall(self) -> datetime:
        """Return the wall-clock time.

        Returns:
            The time, in UTC, as an aware `datetime`.
        """
        ...


@dataclass(frozen=True, slots=True)
class PartialFile:
    """A partial file as a test reads it back.

    Attributes:
        name: Its name in `tmp/`.
        row: Its catalog row, or `None` before its download first started it
            over with a head.
        data: The bytes it holds.
        held: Whether a run holds it.
    """

    name: str
    row: PartialRow | None
    data: bytes
    held: bool


class MemoryStorage:
    """What a store keeps from one run to the next, held in memory.

    Safe to use from several threads: every change is made under one lock,
    as when a download's sink writes from a worker thread while a test reads
    the storage from the event loop.
    """

    def __init__(
        self,
        *,
        free_space: int = DEFAULT_FREE_SPACE,
        names: RandomBits | None = None,
        clock: WallClock | None = None,
        chunk: int = DEFAULT_CHUNK,
    ) -> None:
        """Make an empty storage.

        Args:
            free_space: The bytes that the disk has free.
            names: The source that names partial files, as the store's
                caller passes one; a source seeded with 0 by default.
            clock: The clock whose wall-clock time a partial file records
                when it is made; `CREATED` without one.
            chunk: The size of the chunks that a read yields and a sink reads
                back.
        """
        source = Random(0) if names is None else names  # noqa: S311 - names, not secrets
        self._state = _State(free_space, source, clock, chunk)

    @property
    def free_space(self) -> int:
        """The bytes that the disk has free, which a test may set at any time."""
        return self._state.free_space

    @free_space.setter
    def free_space(self, free: int) -> None:
        self._state.free_space = free

    @asynccontextmanager
    async def run(self) -> AsyncGenerator["MemoryBlobStore"]:
        """Open one run's store, and close it as the run ends.

        The close removes the partial files that the run made or took over,
        with their rows. A run may also end in another way than its own
        normal return: by an error, a `KeyboardInterrupt`, or a cancellation,
        also inside an exception group. Then the close keeps each partial that
        a later run could resume: one with a head whose ETag is strong, from a
        host that resumes (ADR 0075). An interrupt reaches a run through the
        engine's bridge as a cancellation (ADR 0009), so a cancellation keeps
        them too.

        Yields:
            The run's store.
        """
        run = _Run()
        try:
            yield MemoryBlobStore(self._state, run)
        except BaseException:
            self._state.close(run, returned=False)
            raise
        self._state.close(run, returned=True)

    def damage(self, raw_sha256: str, damage: Damage) -> None:
        """Change a blob's file as something outside the store could.

        Args:
            raw_sha256: The blob's digest string.
            damage: What happens to its file.

        Raises:
            AssertionError: If the change needs a file that the storage does
                not hold as a regular file, or a byte that it lacks.
        """
        state = self._state
        with state.guard:
            entry = state.files.get(raw_sha256)
            if damage is Damage.LINK:
                state.files[raw_sha256] = _Planted.LINK
                return
            if damage is Damage.DIRECTORY:
                state.files[raw_sha256] = _Planted.DIRECTORY
                return
            if type(entry) is not bytes or (damage is not Damage.REMOVE and not entry):
                msg = (
                    f"the storage holds no file of {raw_sha256} that can be changed so"
                )
                raise AssertionError(msg)
            if damage is Damage.REMOVE:
                del state.files[raw_sha256]
            elif damage is Damage.TRUNCATE:
                state.files[raw_sha256] = entry[:-1]
            else:
                middle = len(entry) // 2
                flipped = bytes([entry[middle] ^ 0x01])
                state.files[raw_sha256] = entry[:middle] + flipped + entry[middle + 1 :]

    def blob(self, raw_sha256: str) -> bytes | None:
        """Read a blob's file, as a test sees the disk.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            The file's bytes, or `None` when no regular file has the name.
        """
        with self._state.guard:
            entry = self._state.files.get(raw_sha256)
        return entry if type(entry) is bytes else None

    @property
    def rows(self) -> tuple[BlobRecord, ...]:
        """The catalog's rows of blobs, sorted by `raw_sha256`."""
        rows = self._state.rows
        with self._state.guard:
            return tuple(rows[raw] for raw in sorted(rows))

    def encodings(self, raw_sha256: str) -> frozenset[ContentEncoding]:
        """Read the content encodings that a blob was served with.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            Each encoding that the catalog records for it.
        """
        with self._state.guard:
            return frozenset(self._state.encodings.get(raw_sha256, ()))

    @property
    def revalidations(self) -> tuple[RevalidationRow, ...]:
        """The catalog's revalidation rows, sorted by request key."""
        rows = self._state.revalidations
        with self._state.guard:
            return tuple(rows[key] for key in sorted(rows))

    @property
    def partials(self) -> tuple[PartialFile, ...]:
        """The partial files, sorted by name."""
        with self._state.guard:
            return tuple(
                PartialFile(
                    name=name,
                    row=partial.row(),
                    data=bytes(partial.data),
                    held=partial.holder is not None,
                )
                for name, partial in sorted(self._state.partials.items())
            )


class MemoryBlobStore:
    """One run's `BlobStore` on a `MemoryStorage`, from `MemoryStorage.run`."""

    def __init__(self, state: "_State", run: "_Run") -> None:
        """Open the store for one run.

        Args:
            state: What the store keeps from one run to the next.
            run: The run.
        """
        self._state = state
        self._run = run

    async def has_blob(self, raw_sha256: str) -> bool:
        """Say whether the store holds a blob, found by its raw digest.

        Args:
            raw_sha256: The blob's digest string.

        Returns:
            Whether its file is a regular file, of its row's size when it has
            a row.
        """
        self._check_open()
        _check_digest(raw_sha256, "a blob's raw_sha256")
        await anyio.lowlevel.checkpoint()
        with self._state.guard:
            return self._state.present(raw_sha256)

    async def find_blob(self, content_sha256: str) -> BlobRecord | None:
        """Find a blob by the digest of its content.

        Args:
            content_sha256: The digest string of the blob's content.

        Returns:
            Of the blobs present, the one whose raw digest sorts first, or
            `None`.
        """
        self._check_open()
        _check_digest(content_sha256, "a blob's content_sha256")
        await anyio.lowlevel.checkpoint()
        state = self._state
        with state.guard:
            for raw in sorted(state.rows):
                record = state.rows[raw]
                if record.content_sha256 == content_sha256 and state.present(raw):
                    return record
        return None

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a blob's bytes in chunks, hashing them as they are read.

        Args:
            raw_sha256: The blob's digest string.

        Yields:
            The chunks, in order.

        Raises:
            BlobMismatchError: If the file is missing or has another size than
                its row's, before any chunk, or its bytes do not hash to its
                name, after the last.
        """
        self._check_open()
        _check_digest(raw_sha256, "a blob's raw_sha256")
        state = self._state
        with state.guard:
            data = state.whole_blob(raw_sha256)
        sha = hashlib.sha256()
        for start in range(0, len(data), state.chunk):
            await anyio.lowlevel.checkpoint()
            piece = data[start : start + state.chunk]
            sha.update(piece)
            yield piece
        await anyio.lowlevel.checkpoint()
        found = f"sha256:{sha.hexdigest()}"
        if found != raw_sha256:
            with state.guard:
                state.drop_revalidations(raw_sha256)
            msg = (
                f"the blob {raw_sha256} does not hash to its name: its bytes hash"
                f" to {found}"
            )
            raise BlobMismatchError(msg)

    async def put_body(
        self, body: bytes, content_encoding: ContentEncoding
    ) -> Promoted:
        """Store an API response's body, as served.

        Args:
            body: The bytes as served.
            content_encoding: The content encoding that it was served with.

        Returns:
            The stored blob, and whether storing it healed a blob.
        """
        self._check_open()
        if type(body) is not bytes:
            raise misuse(body, "an API body as bytes")
        if type(content_encoding) is not ContentEncoding:
            raise misuse(content_encoding, "a ContentEncoding")
        await anyio.lowlevel.checkpoint()
        return self._state.put(body, content_encoding)

    async def preflight(self, total: int) -> None:
        """Check that the disk has room for a run's declared total.

        Args:
            total: The bytes that the run declares it needs.
        """
        self._check_open()
        if type(total) is not int or total < 0:
            msg = "a preflight's total is a whole number of bytes, zero or more"
            raise InternalError(msg)
        await anyio.lowlevel.checkpoint()
        with self._state.guard:
            self._state.check_space(total)

    @asynccontextmanager
    async def open_download(
        self, url: ParsedUrl, *, policy: GroupPolicy, unpacked: int = 0
    ) -> AsyncGenerator["MemoryDownload"]:
        """Open the download of one request's file.

        Args:
            url: The request's URL.
            policy: The policy of the request's limit group.
            unpacked: The bytes that the file takes once unpacked.

        Yields:
            The store's side of the download.

        Raises:
            InternalError: If the URL's origin is not a host of `policy`.
        """
        self._check_open()
        if type(url) is not ParsedUrl:
            raise misuse(url, "a ParsedUrl")
        if not isinstance(policy, GroupPolicy):
            raise misuse(policy, "a GroupPolicy")
        if type(unpacked) is not int or unpacked < 0:
            msg = "a download's unpacked size is a whole number of bytes, zero or more"
            raise InternalError(msg)
        host = next((host for host in policy.hosts if host.origin == url.origin), None)
        if host is None:
            msg = (
                f"the download's origin, {url.origin}, is not a host of the group"
                f" {policy.name}"
            )
            raise InternalError(msg)
        await anyio.lowlevel.checkpoint()
        download = self._state.begin(
            self._run,
            url_sha256(url.text),
            resumes=host.resume is ResumeRule.STRONG_ETAG,
            unpacked=unpacked,
        )
        try:
            yield download
        finally:
            download.close()

    def _check_open(self) -> None:
        if not self._run.open:
            msg = "the store's run has closed"
            raise InternalError(msg)


class MemoryDownload:
    """The store's side of one download, a `StoreDownload`."""

    def __init__(  # noqa: PLR0913 - the download's parts, each a keyword after the first three
        self,
        state: "_State",
        run: "_Run",
        partial: "_Partial",
        *,
        head: FileHead | None,
        stored: RevalidationRow | None,
        unpacked: int,
    ) -> None:
        """Hold one download's partial file, and what the store offers it.

        Args:
            state: What the store keeps from one run to the next.
            run: The run that holds the partial file.
            partial: The partial file.
            head: The head of the partial file to resume, or `None`.
            stored: The revalidation row of the blob to revalidate, or `None`.
            unpacked: The bytes that the file takes once unpacked.
        """
        self._state = state
        self._run = run
        self._partial = partial
        self._head = head
        self._stored = stored
        self._open = True
        self._ended = False
        self._sink = MemorySink(state, partial, self, unpacked)

    @property
    def request_key(self) -> str:
        """The digest string of the request URL's canonical text."""
        return self._partial.request_key

    @property
    def sink(self) -> "MemorySink":
        """The partial file that the download writes into."""
        return self._sink

    @property
    def partial(self) -> FileHead | None:
        """The head of the partial file to resume, or `None`."""
        return self._head

    @property
    def etag(self) -> str | None:
        """The strong ETag to revalidate the stored blob with, or `None`."""
        return None if self._stored is None else self._stored.etag

    @property
    def usable(self) -> bool:
        """Whether the context is open, and its run too."""
        return self._open and self._run.open

    async def promote(self, downloaded: Downloaded) -> Promoted:
        """Promote the partial file, once the download returned it whole.

        Args:
            downloaded: What the download returned.

        Returns:
            The stored blob, and whether the promotion healed a blob.
        """
        if type(downloaded) is not Downloaded:
            raise misuse(downloaded, "the Downloaded that a download returned")
        self._end()
        await anyio.lowlevel.checkpoint()
        return self._state.promote(self._partial, downloaded)

    async def take_stored(self, answer: NotModified) -> BlobRecord:
        """Take the stored blob, once the download answered "not modified".

        Args:
            answer: What the download returned.

        Returns:
            The record of the blob that the request fetched before.
        """
        if type(answer) is not NotModified:
            raise misuse(answer, "the NotModified that a download returned")
        self._end()
        stored = self._stored
        if stored is None:
            msg = "the download revalidated no stored blob, so it has none to take"
            raise InternalError(msg)
        await anyio.lowlevel.checkpoint()
        return self._state.stored(stored.raw_sha256)

    def close(self) -> None:
        """Close the context; the run keeps holding the partial file."""
        self._open = False

    def _end(self) -> None:
        if not self.usable:
            msg = "a download is ended only while its context and its run are open"
            raise InternalError(msg)
        if self._ended:
            msg = (
                "a download is ended once, by a promotion or by taking its stored blob"
            )
            raise InternalError(msg)
        self._ended = True


class MemorySink:
    """A download's partial file, a `DownloadSink` held in memory.

    Each method is called in a worker thread, one call at a time, as the
    download calls it, and `start_over` writes the head's row in the event
    loop's thread, through `anyio.from_thread`, as the real store does.
    """

    def __init__(
        self,
        state: "_State",
        partial: "_Partial",
        download: MemoryDownload,
        unpacked: int,
    ) -> None:
        """Hold the partial file of one download.

        Args:
            state: What the store keeps from one run to the next.
            partial: The partial file.
            download: The download, whose context must be open.
            unpacked: The bytes that the file takes once unpacked.
        """
        self._state = state
        self._partial = partial
        self._download = download
        self._unpacked = unpacked

    def held(self) -> int:
        """Say how many bytes the partial file holds.

        Returns:
            The count.
        """
        with self._state.guard:
            self._check_live()
            return len(self._partial.data)

    def read_back(self) -> Iterator[bytes]:
        """Read back the bytes the partial file holds, in chunks.

        Returns:
            The chunks, in order.
        """
        chunk = self._state.chunk
        with self._state.guard:
            self._check_live()
            data = bytes(self._partial.data)
        return iter(
            [data[start : start + chunk] for start in range(0, len(data), chunk)]
        )

    def append(self, data: bytes) -> None:
        """Add bytes after those the partial file holds.

        Args:
            data: The bytes, as served.
        """
        if type(data) is not bytes:
            raise misuse(data, "bytes for a partial file")
        with self._state.guard:
            self._check_live()
            self._partial.data += data

    def start_over(self, head: FileHead) -> None:
        """Check free space, empty the partial file, and store its new head.

        Args:
            head: The head of the response whose body follows.
        """
        if type(head) is not FileHead:
            raise misuse(head, "a FileHead")
        state = self._state
        partial = self._partial
        with state.guard:
            self._check_live()
            state.check_space(head.length + self._unpacked)
            partial.data.clear()

        def store_head() -> None:
            with state.guard:
                partial.head = head

        from_thread.run_sync(store_head)

    def _check_live(self) -> None:
        live = (
            self._download.usable
            and self._state.partials.get(self._partial.name) is self._partial
        )
        if not live:
            msg = "the partial file was promoted or removed, or its download closed"
            raise InternalError(msg)


class _Planted(Enum):
    """An entry other than a regular file under a digest's name."""

    LINK = "a symbolic link"
    DIRECTORY = "a directory"


@dataclass(eq=False)
class _Run:
    """One run: whether it is open, and the temporaries that it holds."""

    open: bool = True
    # Each partial file that the run made or took over, by name, with whether
    # the host of its download resumes.
    temporaries: dict[str, bool] = field(default_factory=dict)


@dataclass(eq=False)
class _Partial:
    """A partial file and its catalog row's head, while it exists."""

    name: str
    request_key: str
    created: datetime
    data: bytearray = field(default_factory=bytearray)
    head: FileHead | None = None
    holder: _Run | None = None

    def row(self) -> PartialRow | None:
        head = self.head
        if head is None:
            return None
        return PartialRow(
            name=self.name,
            request_key=self.request_key,
            length=head.length,
            etag=head.etag,
            last_modified=head.last_modified,
            final_url_key=head.url_sha256,
            created=self.created,
        )


class _State:
    """What the storage holds, and the store's rules over it.

    `begin`, `promote`, `stored`, `put`, and `close` take `guard` themselves,
    and every other method expects its caller to hold it.
    """

    def __init__(
        self, free_space: int, names: RandomBits, clock: WallClock | None, chunk: int
    ) -> None:
        self.free_space = free_space
        self.names = names
        self.clock = clock
        self.chunk = chunk
        self.guard = threading.Lock()
        self.files: dict[str, bytes | _Planted] = {}
        self.rows: dict[str, BlobRecord] = {}
        self.encodings: dict[str, set[ContentEncoding]] = {}
        self.revalidations: dict[str, RevalidationRow] = {}
        self.partials: dict[str, _Partial] = {}

    def check_space(self, need: int) -> None:
        free = self.free_space
        if need > free:
            msg = f"the store needs {need} bytes, and the disk has {free} free"
            raise NoSpaceError(msg)

    def present(self, raw: str) -> bool:
        # Whether a blob's file is a regular file of its row's size; a link
        # or a directory under the name is refused, never taken as absent.
        entry = self.files.get(raw)
        if entry is None:
            return False
        if isinstance(entry, _Planted):
            raise StoreUnusableError(_not_regular(raw, entry))
        row = self.rows.get(raw)
        return row is None or len(entry) == row.size

    def whole_blob(self, raw: str) -> bytes:
        # A blob is read only while it is whole: a file that is missing, or
        # of another size than its row's, is damaged storage (ADR 0072).
        entry = self.files.get(raw)
        if isinstance(entry, _Planted):
            raise StoreUnusableError(_not_regular(raw, entry))
        row = self.rows.get(raw)
        if entry is None:
            problem = f"the blob {raw} is missing from the store"
        elif row is not None and len(entry) != row.size:
            problem = (
                f"the blob {raw} holds {len(entry)} bytes, not the {row.size} of its"
                " row"
            )
        else:
            return entry
        self.drop_revalidations(raw)
        raise BlobMismatchError(problem)

    def drop_revalidations(self, raw: str) -> None:
        for key in [
            key for key, row in self.revalidations.items() if row.raw_sha256 == raw
        ]:
            del self.revalidations[key]

    def place(self, raw: str, data: bytes) -> bool:
        # The heal (ADR 0072): a regular file under the name that has the
        # length and hashes to its name stays, and any other is replaced,
        # its failed read dropping the blob's revalidation rows first.
        entry = self.files.get(raw)
        if isinstance(entry, _Planted):
            raise StoreUnusableError(_not_regular(raw, entry))
        if entry is None:
            self.files[raw] = data
            return False
        if len(entry) == len(data) and digest(entry) == raw:
            return False
        self.drop_revalidations(raw)
        self.files[raw] = data
        return True

    def record(
        self,
        blob: BlobRecord,
        encoding: ContentEncoding,
        revalidation: RevalidationRow | None,
    ) -> BlobRecord:
        # An existing row equal to the facts of the bytes just verified is
        # kept, and one that disagrees with them is replaced, since the
        # catalog is never trusted over the files (ADR 0037).
        self.rows[blob.raw_sha256] = blob
        self.encodings.setdefault(blob.raw_sha256, set()).add(encoding)
        if revalidation is not None:
            self.revalidations[revalidation.request_key] = revalidation
        return blob

    def begin(
        self, run: _Run, key: str, *, resumes: bool, unpacked: int
    ) -> MemoryDownload:
        with self.guard:
            partial = next(
                (
                    found
                    for _, found in sorted(self.partials.items())
                    if found.request_key == key
                    and found.head is not None
                    and found.holder is None
                ),
                None,
            )
            if partial is None:
                partial = self.new_partial(key)
            partial.holder = run
            run.temporaries[partial.name] = resumes
            # A partial longer than its head's length is no part of that file,
            # so its download starts it over (ADR 0075).
            head = partial.head
            if head is not None and len(partial.data) > head.length:
                head = None
            stored = None
            if head is not None:
                self.check_space(head.length - len(partial.data) + unpacked)
            else:
                row = self.revalidations.get(key)
                if row is not None and self.present(row.raw_sha256):
                    stored = row
        return MemoryDownload(
            self, run, partial, head=head, stored=stored, unpacked=unpacked
        )

    def new_partial(self, key: str) -> _Partial:
        for _ in range(NAME_DRAWS):
            name = f"partial-{self.names.getrandbits(NAME_BITS):0{NAME_BITS // 4}x}"
            if name not in self.partials:
                created = CREATED if self.clock is None else self.clock.wall()
                partial = _Partial(name, key, created)
                self.partials[name] = partial
                return partial
        msg = f"no name for a temporary file was free after {NAME_DRAWS} draws"
        raise StoreUnusableError(msg)

    def promote(self, partial: _Partial, downloaded: Downloaded) -> Promoted:
        raw = downloaded.raw_sha256
        size = downloaded.size
        with self.guard:
            data = bytes(partial.data)
            # The second pass (ADR 0072): a partial that is not the file that
            # the download returned is whole and wrong, so it goes in every
            # case.
            if len(data) != size:
                del self.partials[partial.name]
                msg = (
                    f"the partial file of the download of {raw} holds {len(data)}"
                    f" bytes, not the {size} that the download declared"
                )
                raise BlobMismatchError(msg)
            found = digest(data)
            if found != raw:
                del self.partials[partial.name]
                msg = f"the second pass over the download of {raw} gave {found}"
                raise BlobMismatchError(msg)
            try:
                content = content_sha256([data])
            except InvalidGzipError as error:
                del self.partials[partial.name]
                raise error.attach_origin(Origin.UPSTREAM) from None
            healed = self.place(raw, data)
            # Only a strong ETag that the request's own URL served lets a later
            # run revalidate the file (ADR 0077).
            head = downloaded.head
            etag = head.strong_etag
            revalidation = None
            if etag is not None and head.url_sha256 == partial.request_key:
                revalidation = RevalidationRow(
                    request_key=partial.request_key, raw_sha256=raw, etag=etag
                )
            blob = BlobRecord(raw_sha256=raw, size=size, content_sha256=content)
            record = self.record(blob, downloaded.content_encoding, revalidation)
            del self.partials[partial.name]
        return Promoted(blob=record, healed=healed)

    def stored(self, raw: str) -> BlobRecord:
        # A revalidation row is written with its blob's row, and the fake
        # deletes no blob row, so the row is there.
        with self.guard:
            return self.rows[raw]

    def put(self, body: bytes, encoding: ContentEncoding) -> Promoted:
        with self.guard:
            self.check_space(len(body))
        raw = digest(body)
        try:
            content = content_sha256([body])
        except InvalidGzipError as error:
            # An API body is bytes fetched in this run.
            raise error.attach_origin(Origin.UPSTREAM) from None
        blob = BlobRecord(raw_sha256=raw, size=len(body), content_sha256=content)
        with self.guard:
            healed = self.place(raw, body)
            record = self.record(blob, encoding, None)
        return Promoted(blob=record, healed=healed)

    def close(self, run: _Run, *, returned: bool) -> None:
        with self.guard:
            run.open = False
            for name, resumes in run.temporaries.items():
                partial = self.partials.get(name)
                if partial is None or partial.holder is not run:
                    continue
                head = partial.head
                if (
                    not returned
                    and resumes
                    and head is not None
                    and head.strong_etag is not None
                ):
                    partial.holder = None
                else:
                    del self.partials[name]


def _check_digest(value: object, what: str) -> None:
    if not is_digest_string(value):
        msg = f"{what} must be a digest string"
        raise InternalError(msg)


def _not_regular(raw: str, entry: _Planted) -> str:
    hexes = raw.removeprefix("sha256:")
    path = f"blobs/sha256/{hexes[:2]}/{hexes[2:4]}/{hexes}"
    return f"{path} is {entry.value}, not a regular file"
