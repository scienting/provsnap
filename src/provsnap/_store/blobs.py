# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The blob store of one run, over the store's files and its catalog.

`StoreBlobs` implements the `BlobStore` port of `provsnap._ports` for one
run of one open store. It joins the file rules of `provsnap._store.files`
to the rows of the catalog, which is an index over the files and nothing
more (ADR 0037). A file is written before its row, and a row is believed
only once its file agrees with it.

**Lookups.**
A blob is present when a regular file has its digest's name and, where the
catalog has a row for it, the row's size. A file of another size is never
trusted, so it is taken as absent, as a missing one is. A link, a directory,
or anything else that is not a regular file under a digest's name is
refused with `store.unusable`, and never followed (ADR 0072, ADR 0073). Of
the blobs that share one content digest, a lookup by content returns the
present one whose raw digest sorts first.

**Reads.**
Every read hashes the blob's bytes as it yields them (ADR 0072). A blob
that is missing, or of another size than its row's, fails before its first
chunk, and one whose bytes do not hash to its name fails after its last,
each with `store.blob_mismatch`. Before either raises, the store deletes
the blob's revalidation rows, so that the next run downloads the file whole
and its promotion heals the blob. A failure of that deletion never
replaces the integrity error, which is raised with it as its cause.

**Storing a file.**
A body or a finished download enters the store in the four steps of
ADR 0037: written in `tmp/`, made read-only and synced, renamed into
place, and made durable in each directory on its path. A finished download
is checked first: its partial file must hold the length that its head
declared, and the second pass reads it once more for its raw digest, which
must be the download's, and its content digest. A partial that fails either
check is removed in every case, with its row, since it is whole and wrong.
A gzip file that the decoder rejects, in a download or in an API body, is
data fetched in this run, so its error carries the origin upstream. When a
regular file already has the digest's name, the store reads it through the
hashing reader. One that has the length and hashes to its name stays, and
the new file is dropped. Any other is healed: the blob's revalidation rows
are deleted, and the new file is renamed over it (ADR 0072). Either way the
blob's directory is then synced. Only then does the catalog gain the
blob's row and the encoding it was served with, and, for a download from
its request's own URL with a strong ETag, the row that lets a later run
revalidate it (ADR 0077). A partial whose promotion has begun holds its
whole file, which no download resumes. If the promotion is canceled or its
placement fails, the partial stays recorded, and the run's close removes it
however the run ends. A file whose removal fails stays open and recorded,
so that the run's close removes it through its own descriptor.

**Downloads.**
`StoreBlobs.open_download` opens the download of one request, keyed by the
SHA-256 of its URL's canonical text, as the download keys it (ADR 0075). It
takes over the first partial file that an earlier run left for the request
and that no one holds, or makes a new one. The run holds the partial
through its open descriptor and its lock until it is promoted or removed,
or the run closes. A partial with a stored head is offered for the download
to resume, unless its file is longer than its head's length, which the
download then starts over. A request with no partial to resume, whose
stored blob is present, is offered the ETag that its revalidation row
keeps. The sink that the download writes into checks free space and stores
the new head before the first body byte of each answer that begins the
file. It reaches the catalog on the event loop through `anyio.from_thread`,
so that the write runs behind the catalog's limiter as any other call does.

**Free space** (ADR 0076).
A run's declared total is checked by `StoreBlobs.preflight`, before its
first request. A partial that starts over needs its head's length and the
unpacked size that the caller declared. A partial that is resumed needs
what it still lacks and that size, checked as its download opens. An API
body needs its length.

**The run's temporaries** (ADR 0075).
The run records each temporary file that it creates or takes over, and its
close removes every one that is left, with its catalog row, in a shielded
scope bounded by the grace of a canceled run's cleanup. One exception: when
the run ends in any way but its own normal return, by an error, an
interrupt, or a cancellation, a partial that a later run could resume is
kept with its row. Such a partial has a strong ETag, a host that resumes,
and its head stored. A Ctrl-C reaches a run as a cancellation (ADR 0009),
so a cancellation keeps them too.

Every method does its disk work in worker threads, each call short or
polling for cancellation, except the sync of a large file, which is one
call (ADR 0009, ADR 0075).
"""

import hashlib
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial

import anyio
from anyio import from_thread, to_thread

from provsnap._core.artifacts import content_sha256
from provsnap._core.canonical import format_digest, is_digest_string, misuse
from provsnap._core.errors import (
    InternalError,
    InvalidGzipError,
    Origin,
    ProvsnapError,
    StoreError,
)
from provsnap._net.download import Downloaded, FileHead, url_sha256
from provsnap._net.policy import POLICIES, GroupPolicy, ResumeRule
from provsnap._net.urls import ParsedUrl
from provsnap._ports import (
    BlobRecord,
    Catalog,
    Clock,
    ContentEncoding,
    NotModified,
    PartialRow,
    Promoted,
    RevalidationRow,
)
from provsnap._store.errors import BlobMismatchError
from provsnap._store.files import (
    Digests,
    StoreFiles,
    TemporaryFile,
    Unavailable,
)
from provsnap._store.layout import TemporaryKind, blob_path

_CLOSE_GRACE = POLICIES.default.numbers.close_grace


@dataclass(eq=False)
class _Temporary:
    """A temporary file that the run created or took over, until it is gone.

    Attributes:
        file: The file, open, which holds a partial's lock.
        resumes: Whether the host of a partial's download resumes, by its
            policy.
        created: When a partial was made, which its row keeps.
        head: The head that a partial's row stores, or `None` while it has
            none.
        row: Whether the catalog may hold a row of the partial.
        doomed: Whether it goes however the run ends: a partial whose
            promotion has begun, which holds its whole file or is wrong, and
            which no download resumes either way.
        done: Whether it was placed or removed, and closed.
    """

    file: TemporaryFile
    resumes: bool = False
    created: datetime | None = None
    head: FileHead | None = None
    row: bool = False
    doomed: bool = False
    done: bool = False

    @property
    def keepable(self) -> bool:
        """Whether a later run could resume it, so that a failed run keeps it."""
        head = self.head
        return (
            self.file.kind is TemporaryKind.PARTIAL
            and self.resumes
            and not self.doomed
            and head is not None
            and head.strong_etag is not None
        )


class _Temporaries:
    # The run's record of its temporary files. Worker threads add to it, so
    # it is guarded; once the run closes, it takes no more.

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: list[_Temporary] = []
        self._open = True

    def add(self, entry: _Temporary) -> None:
        with self._guard:
            if self._open:
                self._entries.append(entry)
                return
        # Only a call that outlived its run's close gets here. The file is let
        # go, and a later run, or `gc`, finds it.
        with suppress(StoreError):
            entry.file.close()
        msg = "the store's run has closed, so it records no new temporary file"
        raise InternalError(msg)

    def close(self) -> list[_Temporary]:
        with self._guard:
            self._open = False
            left = [entry for entry in self._entries if not entry.done]
            self._entries = []
            return left


@dataclass(frozen=True, slots=True)
class _Stored:
    # What storing a file found: its digests, and whether it healed a blob.
    digests: Digests
    healed: bool


class StoreBlobs:
    """The `BlobStore` of one run, over the store's files and its catalog.

    The run's store makes it once the store and its catalog are open, and
    closes it with `close`, before the catalog closes, saying whether the
    run ended by its own normal return.
    """

    def __init__(
        self,
        files: StoreFiles,
        catalog: Catalog,
        *,
        clock: Clock,
        close_grace: float = _CLOSE_GRACE,
    ) -> None:
        """Hold the run's blob store.

        Args:
            files: The store's files, over its open root.
            catalog: The store's open catalog.
            clock: The clock whose wall-clock time a new partial's row
                records.
            close_grace: How long the close may take to clear the run's
                temporary files, in seconds: the default policy's grace for a
                canceled run's cleanup (ADR 0064), unless a test passes
                another.
        """
        self._files = files
        self._catalog = catalog
        self._clock = clock
        self._grace = close_grace
        self._temporaries = _Temporaries()
        self._open = True

    @property
    def files(self) -> StoreFiles:
        """The store's files."""
        return self._files

    @property
    def catalog(self) -> Catalog:
        """The store's catalog."""
        return self._catalog

    @property
    def is_open(self) -> bool:
        """Whether the run is open, so that the store may be used."""
        return self._open

    async def has_blob(self, raw_sha256: str) -> bool:
        """Say whether the store holds a blob, found by its raw digest.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            Whether a regular file has the blob's name, of its row's size
            when the catalog has a row for it.

        Raises:
            InternalError: If `raw_sha256` is not a digest string, or the
                run has closed.
            StoreUnusableError: If a link or any other entry that is not a
                regular file has the blob's name, or a directory on the way
                fails the store's checks.
            IoFailedError: If a system call fails otherwise.
        """
        self._check_open()
        _check_digest(raw_sha256, "a blob's raw_sha256")
        row = await self._catalog.blob(raw_sha256)
        return await self._present(raw_sha256, row)

    async def find_blob(self, content_sha256: str) -> BlobRecord | None:
        """Find a blob by the digest of its content, through the catalog.

        Args:
            content_sha256: The digest string of the blob's content.

        Returns:
            Of the blobs present whose rows give that content digest, the one
            whose raw digest sorts first; `None` when none is present.

        Raises:
            InternalError: If `content_sha256` is not a digest string, or the
                run has closed.
            StoreUnusableError: If a link or any other entry that is not a
                regular file has the name of a blob that the catalog gives,
                or a directory on the way fails the store's checks.
            IoFailedError: If a system call fails otherwise.
        """
        self._check_open()
        _check_digest(content_sha256, "a blob's content_sha256")
        for row in await self._catalog.blobs_with_content(content_sha256):
            if await self._present(row.raw_sha256, row):
                return row
        return None

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a blob's bytes in chunks, hashing them as they are read (ADR 0072).

        A caller must not treat what it derived from the chunks as valid
        until the generator has ended without an error, and a caller that
        stops early closes the generator, as `contextlib.aclosing` does.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Yields:
            The chunks, which hold the blob's bytes in order.

        Raises:
            InternalError: If `raw_sha256` is not a digest string, or the run
                has closed.
            BlobMismatchError: If the blob's file is missing, or has another
                size than its row's, before any chunk; or if its bytes do not
                hash to its name, once the last chunk has been read. The
                blob's revalidation rows are deleted first; when that fails,
                its failure is the error's cause.
            StoreUnusableError: If a link or any other entry that is not a
                regular file has the blob's name, or a directory on the way
                fails the store's checks.
            IoFailedError: If a read fails.
        """
        self._check_open()
        _check_digest(raw_sha256, "a blob's raw_sha256")
        row = await self._catalog.blob(raw_sha256)
        size = None if row is None else row.size
        try:
            async with aclosing(self._files.read_blob(raw_sha256, size=size)) as chunks:
                async for chunk in chunks:
                    yield chunk
        except BlobMismatchError as error:
            # A failure to delete the rows never replaces the integrity error,
            # which ranks before it (ADR 0070); the next failed read tries
            # again.
            try:
                await self._catalog.drop_revalidations(raw_sha256)
            except ProvsnapError as failure:
                raise error from failure
            raise

    async def put_body(
        self, body: bytes, content_encoding: ContentEncoding
    ) -> Promoted:
        """Store an API response's body from memory, as served.

        Both digests are taken from the bytes in memory, which are written in
        the four steps of ADR 0037 and not read back.

        Args:
            body: The body's bytes as served, never decoded.
            content_encoding: The content encoding that it was served with,
                which the catalog records.

        Returns:
            The stored blob, and whether storing it healed a blob.

        Raises:
            InternalError: If `body` is not `bytes`, `content_encoding` is not
                a `ContentEncoding`, or the run has closed.
            NoSpaceError: If the disk has less free space than the body's
                length, or no room for a write.
            InvalidGzipError: If the body is a gzip file that the decoder
                rejects, with the origin upstream, since an API body was
                fetched in this run; nothing is written then.
            StoreUnusableError: If a link or any other entry that is not a
                regular file has the blob's name, a directory on the way fails
                the store's checks, or no temporary name can be drawn.
            IoFailedError: If a system call fails otherwise.
        """
        self._check_open()
        if type(body) is not bytes:
            raise misuse(body, "an API body as bytes")
        if type(content_encoding) is not ContentEncoding:
            raise misuse(content_encoding, "a ContentEncoding")
        files, catalog, temporaries = self._files, self._catalog, self._temporaries
        stored = await to_thread.run_sync(
            lambda: _put(files, catalog, temporaries, body)
        )
        record = _record(stored.digests)
        await catalog.add_blob(record, content_encoding)
        return Promoted(blob=record, healed=stored.healed)

    async def preflight(self, total: int) -> None:
        """Check, before a run's first request, that the disk has room for it.

        Args:
            total: The bytes that the run declares it needs: the sum of its
                files' declared lengths and unpacked sizes.

        Raises:
            InternalError: If `total` is not a whole number of bytes, or the
                run has closed.
            NoSpaceError: If the free space is less than `total`.
            StoreUnusableError: If `tmp/` fails the store's checks.
            IoFailedError: If the free space cannot be measured.
        """
        self._check_open()
        if type(total) is not int or total < 0:
            msg = "a preflight's total is a whole number of bytes, zero or more"
            raise InternalError(msg)
        files = self._files
        await to_thread.run_sync(lambda: files.require_room(total))

    @asynccontextmanager
    async def open_download(
        self, url: ParsedUrl, *, policy: GroupPolicy, unpacked: int = 0
    ) -> AsyncGenerator["StoreDownloadOfRun"]:
        """Open the download of one request's file.

        The context takes over a partial file of the request that no one
        holds, or makes a new one, and the run holds it until it is promoted
        or removed, or the run closes.

        Args:
            url: The request's URL, as `provsnap._net.urls.parse_url` gives
                it.
            policy: The policy of the request's limit group, the one that the
                download is given; only the resume rule of the URL's host is
                read from it.
            unpacked: The bytes that the file takes once unpacked, which each
                check of free space adds to the file's length.

        Yields:
            The store's side of the download.

        Raises:
            InternalError: If an argument is malformed, the URL's origin is
                not a host of `policy`, or the run has closed.
            NoSpaceError: If a partial to resume needs more free space than
                the disk has, for what it lacks and the unpacked size.
            StoreUnusableError: If `tmp/` or a file in it fails the store's
                checks, no temporary name can be drawn, or a link or any other
                entry that is not a regular file has the name of the blob to
                revalidate.
            IoFailedError: If a system call fails otherwise.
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
        # The download keys the request by the same canonical text (ADR 0075).
        key = url_sha256(url.text)
        resumes = host.resume is ResumeRule.STRONG_ETAG
        entry = await self._take_partial(key, resumes=resumes)
        if entry is None:
            entry = await self._new_partial(resumes=resumes)
        offered = entry.head
        stored: BlobRecord | None = None
        etag: str | None = None
        if offered is not None:
            files, file, length = self._files, entry.file, offered.length
            await to_thread.run_sync(
                lambda: files.require_room(length - file.size() + unpacked)
            )
        else:
            revalidated = await self._revalidation(key)
            if revalidated is not None:
                stored, etag = revalidated
        download = StoreDownloadOfRun(
            self,
            entry,
            key=key,
            head=offered,
            etag=etag,
            stored=stored,
            unpacked=unpacked,
        )
        try:
            yield download
        finally:
            download.close()

    async def close(self, *, returned: bool) -> None:
        """Close the run's blob store, and clear what the run leaves in `tmp/`.

        Each temporary file that the run created or took over and that is
        still there is removed, with its catalog row. When the run did not end
        by its own normal return, a partial that a later run could resume is
        kept with its row instead, and only let go. The close is a cleanup,
        shielded and bounded by the grace that the store was given
        (ADR 0009); past the bound, what is left stays for `gc`. Closing again
        does nothing.

        Args:
            returned: Whether the run ended by its own normal return.

        Raises:
            StoreError: The first failure to remove a file or its row, or to
                close a file, once each has been tried.
        """
        if not self._open:
            return
        self._open = False
        left = self._temporaries.close()
        if not left:
            return
        failures: list[StoreError] = []
        with anyio.move_on_after(self._grace, shield=True):
            rows = await to_thread.run_sync(
                lambda: _clear(left, returned=returned, failures=failures),
                abandon_on_cancel=True,
            )
            for name in rows:
                try:
                    await self._catalog.remove_partial(name)
                except StoreError as error:
                    failures.append(error)
        if failures:
            raise failures[0]

    async def _take_partial(self, key: str, *, resumes: bool) -> _Temporary | None:
        # The first partial of the request that no one holds, taken over with
        # its lock; a row whose file is missing is deleted.
        files, temporaries = self._files, self._temporaries
        for row in await self._catalog.partials(key):
            taken = await to_thread.run_sync(
                partial(_take, files, temporaries, row, resumes=resumes)
            )
            if taken is Unavailable.MISSING:
                await self._catalog.remove_partial(row.name)
                continue
            if taken is Unavailable.HELD:
                continue
            return taken
        return None

    async def _new_partial(self, *, resumes: bool) -> _Temporary:
        created = self._clock.wall()
        files, temporaries = self._files, self._temporaries

        def make() -> _Temporary:
            # The file is recorded in the call that makes it, so that a
            # cancellation cannot lose it.
            entry = _Temporary(
                files.create_temporary(TemporaryKind.PARTIAL),
                resumes=resumes,
                created=created,
            )
            temporaries.add(entry)
            return entry

        return await to_thread.run_sync(make)

    async def _revalidation(self, key: str) -> tuple[BlobRecord, str] | None:
        # The stored blob and the ETag to revalidate a request with, while the
        # blob is present at its row's size (ADR 0077).
        row = await self._catalog.revalidation(key)
        if row is None:
            return None
        blob = await self._catalog.blob(row.raw_sha256)
        if blob is None or not await self._present(blob.raw_sha256, blob):
            return None
        return blob, row.etag

    async def _present(self, raw_sha256: str, row: BlobRecord | None) -> bool:
        files = self._files
        size = await to_thread.run_sync(lambda: files.blob_size(raw_sha256))
        return size is not None and (row is None or size == row.size)

    def _check_open(self) -> None:
        if not self._open:
            msg = "the store's run has closed, so its blob store cannot be used"
            raise InternalError(msg)


class StoreDownloadOfRun:
    """The store's side of one download, a `StoreDownload` of `provsnap._ports`.

    `StoreBlobs.open_download` yields it. Its two methods end the download,
    one of them once, while its context and its run are open.
    """

    def __init__(  # noqa: PLR0913 - the download's parts, each a keyword after the first two
        self,
        store: StoreBlobs,
        entry: _Temporary,
        *,
        key: str,
        head: FileHead | None,
        etag: str | None,
        stored: BlobRecord | None,
        unpacked: int,
    ) -> None:
        """Hold one download's partial file, and what the store offers it.

        Args:
            store: The run's blob store.
            entry: The partial file, as the run records it.
            key: The request's key.
            head: The head of the partial to resume, or `None`.
            etag: The ETag to revalidate the stored blob with, or `None`.
            stored: The record of the blob to revalidate, or `None`.
            unpacked: The bytes that the file takes once unpacked.
        """
        self._store = store
        self._entry = entry
        self._key = key
        self._head = head
        self._etag = etag
        self._stored = stored
        self._open = True
        self._ended = False
        self._sink = PartialSink(self, entry, key=key, unpacked=unpacked)

    @property
    def request_key(self) -> str:
        """The digest string of the request URL's canonical text."""
        return self._key

    @property
    def sink(self) -> "PartialSink":
        """The partial file that the download writes into."""
        return self._sink

    @property
    def partial(self) -> FileHead | None:
        """The head of the partial that the download may resume, or `None`."""
        return self._head

    @property
    def etag(self) -> str | None:
        """The strong ETag to send in `If-None-Match`, or `None`."""
        return self._etag

    @property
    def live(self) -> bool:
        """Whether the context is open, and its run too."""
        return self._open and self._store.is_open

    @property
    def store(self) -> StoreBlobs:
        """The run's blob store."""
        return self._store

    async def promote(self, downloaded: Downloaded) -> Promoted:
        """Promote the partial file into the store, once the download returned.

        Args:
            downloaded: What the download returned for this request.

        Returns:
            The stored blob, and whether the promotion healed a blob.

        Raises:
            InternalError: If `downloaded` is not a `Downloaded`, its digest is
                not a digest string, or the download was ended already or its
                context or run has closed.
            BlobMismatchError: If the partial does not hold its head's length,
                or its bytes do not hash to the download's digest; the partial
                is removed, and the message names that digest.
            InvalidGzipError: If the partial is a gzip file that the decoder
                rejects, with the origin upstream; the partial is removed.
            StoreUnusableError: If a link or any other entry that is not a
                regular file has the blob's name, or a directory on the way
                fails the store's checks; nothing is promoted.
            NoSpaceError: If the disk has no room for a sync or the rename.
            IoFailedError: If a system call fails otherwise.
        """
        if type(downloaded) is not Downloaded:
            raise misuse(downloaded, "the Downloaded that a download returned")
        self._end()
        files, catalog, entry = self._store.files, self._store.catalog, self._entry
        # A partial handed what its download returned holds its whole file,
        # or is wrong; no download resumes either. So from here on the run's
        # close removes it however the run ends, a cancellation during the
        # second pass included (ADR 0075).
        entry.doomed = True
        try:
            stored = await to_thread.run_sync(
                lambda: _promote(files, catalog, entry, downloaded)
            )
        except (BlobMismatchError, InvalidGzipError) as error:
            # The row goes with its file; a failure to delete it never
            # replaces the check's error, and the next lookup of the request
            # deletes a row whose file is missing.
            if entry.row:
                try:
                    await catalog.remove_partial(entry.file.name)
                except ProvsnapError as failure:
                    raise error from failure
                entry.row = False
            raise
        record = _record(stored.digests)
        head = downloaded.head
        etag = head.strong_etag
        # Only a strong ETag that the request's own URL served lets a later
        # run revalidate the file (ADR 0077).
        revalidation = None
        if etag is not None and head.url_sha256 == self._key:
            revalidation = RevalidationRow(
                request_key=self._key, raw_sha256=record.raw_sha256, etag=etag
            )
        await catalog.add_blob(
            record,
            downloaded.content_encoding,
            revalidation=revalidation,
            partial=entry.file.name if entry.row else None,
        )
        entry.row = False
        return Promoted(blob=record, healed=stored.healed)

    async def take_stored(self, answer: NotModified) -> BlobRecord:
        """Take the stored blob, once the download answered "not modified".

        The partial file that was made for the download holds nothing, and
        goes now.

        Args:
            answer: What the download returned for this request.

        Returns:
            The record of the blob that the request fetched before.

        Raises:
            InternalError: If `answer` is not a `NotModified`, or states
                another ETag than the one offered, or the download offered
                none, was ended already, or its context or run has closed.
            IoFailedError: If the partial file cannot be removed.
        """
        if type(answer) is not NotModified:
            raise misuse(answer, "the NotModified that a download returned")
        self._end()
        stored = self._stored
        if stored is None or self._etag is None:
            msg = "the download revalidated no stored blob, so it has none to take"
            raise InternalError(msg)
        if answer.etag != self._etag:
            msg = "a 304 to the download states another ETag than the one it sent"
            raise InternalError(msg)
        entry = self._entry
        await to_thread.run_sync(lambda: _discard(entry))
        if entry.row:
            await self._store.catalog.remove_partial(entry.file.name)
            entry.row = False
        return stored

    def close(self) -> None:
        """Close the context; the run keeps the partial file until it closes."""
        self._open = False

    def _end(self) -> None:
        if not self.live:
            msg = "a download is ended only while its context and its run are open"
            raise InternalError(msg)
        if self._ended:
            msg = (
                "a download is ended once, by a promotion or by taking its stored blob"
            )
            raise InternalError(msg)
        self._ended = True


class PartialSink:
    """A download's partial file, the `DownloadSink` of `provsnap._net.download`.

    The download calls each method in a worker thread, one call at a time.
    `start_over` writes the partial's row on the event loop, through
    `anyio.from_thread`, so that the write runs behind the catalog's limiter
    as every call does, and waits through the clock while the catalog is
    busy (ADR 0074).
    """

    def __init__(
        self,
        download: StoreDownloadOfRun,
        entry: _Temporary,
        *,
        key: str,
        unpacked: int,
    ) -> None:
        """Hold the partial file of one download.

        Args:
            download: The download, whose context must be open.
            entry: The partial file, as the run records it.
            key: The request's key, which the partial's row keeps.
            unpacked: The bytes that the file takes once unpacked.
        """
        self._download = download
        self._entry = entry
        self._key = key
        self._unpacked = unpacked

    def held(self) -> int:
        """Say how many bytes the partial file holds.

        Returns:
            The count.

        Raises:
            InternalError: If the partial is no longer the download's.
            IoFailedError: If the call fails.
        """
        return self._live().size()

    def read_back(self) -> Iterator[bytes]:
        """Read back the bytes that the partial file holds, in chunks.

        Returns:
            The chunks, in order, each read as it is taken.

        Raises:
            InternalError: If the partial is no longer the download's.
        """
        return self._live().read_chunks()

    def append(self, data: bytes) -> None:
        """Write bytes after those that the partial file holds.

        Args:
            data: The bytes, as served.

        Raises:
            InternalError: If `data` is not `bytes`, or the partial is no
                longer the download's.
            NoSpaceError: If the disk has no room for them.
            IoFailedError: If a write fails otherwise.
        """
        self._live().append(data)

    def start_over(self, head: FileHead) -> None:
        """Check free space, empty the partial file, and store its new head.

        Args:
            head: The head of the answer whose body follows.

        Raises:
            InternalError: If `head` is not a `FileHead`, or the partial is no
                longer the download's.
            NoSpaceError: If the disk has less free space than the head's
                length and the declared unpacked size, or no room for the
                change.
            StoreLockedError: If the catalog stays busy past its bound.
            IoFailedError: If a call fails otherwise.
        """
        if type(head) is not FileHead:
            raise misuse(head, "a FileHead")
        file = self._live()
        entry = self._entry
        store = self._download.store
        store.files.require_room(head.length + self._unpacked)
        created = entry.created
        if created is None:  # pragma: no cover - a partial records when it was made
            msg = "a partial file records when it was made"
            raise InternalError(msg)
        # Until the new head is stored, the bytes belong to no head, and a run
        # that ends meanwhile keeps none of them.
        entry.head = None
        file.empty()
        row = PartialRow(
            name=file.name,
            request_key=self._key,
            length=head.length,
            etag=head.etag,
            last_modified=head.last_modified,
            final_url_key=head.url_sha256,
            created=created,
        )
        entry.row = True
        from_thread.run(partial(store.catalog.put_partial, row))
        entry.head = head

    def _live(self) -> TemporaryFile:
        entry = self._entry
        if not self._download.live or entry.done:
            msg = "the partial file was promoted or removed, or its download closed"
            raise InternalError(msg)
        return entry.file


def _check_digest(value: object, what: str) -> None:
    # Misuse by provsnap's own code: the message does not echo the value.
    if not is_digest_string(value):
        msg = f"{what} must be a digest string"
        raise InternalError(msg)


def _record(digests: Digests) -> BlobRecord:
    return BlobRecord(
        raw_sha256=digests.raw_sha256,
        size=digests.size,
        content_sha256=digests.content_sha256,
    )


def _take(
    files: StoreFiles, temporaries: _Temporaries, row: PartialRow, *, resumes: bool
) -> _Temporary | Unavailable:
    # Runs in a worker thread. The file is recorded in the call that takes
    # it, so that a cancellation cannot lose it.
    taken = files.take_partial(row.name)
    if isinstance(taken, Unavailable):
        return taken
    head = FileHead(
        url_sha256=row.final_url_key,
        length=row.length,
        etag=row.etag,
        last_modified=row.last_modified,
    )
    entry = _Temporary(taken, resumes=resumes, created=row.created, head=head, row=True)
    temporaries.add(entry)
    # A file longer than its head's length is no part of that file, so it is
    # offered with no head, and the download starts it over.
    if taken.size() > head.length:
        entry.head = None
    return entry


def _put(
    files: StoreFiles, catalog: Catalog, temporaries: _Temporaries, body: bytes
) -> _Stored:
    # Runs in a worker thread: the free space, the two digests, and then the
    # four steps, with the heal.
    files.require_room(len(body))
    hashed = hashlib.sha256()
    for piece in _pieces(body, files.chunk_size):
        hashed.update(piece)
    raw = format_digest(hashed.digest())
    try:
        content = content_sha256(_pieces(body, files.chunk_size))
    except InvalidGzipError as error:
        raise error.attach_origin(Origin.UPSTREAM) from None
    entry = _Temporary(files.create_temporary(TemporaryKind.PUT))
    temporaries.add(entry)
    try:
        entry.file.append(body)
        entry.file.make_durable()
        healed = _place(files, catalog, entry, raw, len(body))
    except BaseException:
        # A body that was not stored goes at once; one that cannot be removed
        # stays recorded for the run's close.
        _discard_quietly(entry)
        raise
    digests = Digests(raw_sha256=raw, content_sha256=content, size=len(body))
    return _Stored(digests, healed)


def _promote(
    files: StoreFiles, catalog: Catalog, entry: _Temporary, downloaded: Downloaded
) -> _Stored:
    # Runs in a worker thread: the checks of a finished partial, then the
    # four steps with the heal. A partial that fails a check is whole and
    # wrong, so it goes at once (ADR 0075).
    file = entry.file
    try:
        digests = _checked(file, downloaded)
    except (BlobMismatchError, InvalidGzipError):
        _discard_quietly(entry)
        raise
    file.make_durable()
    healed = _place(files, catalog, entry, digests.raw_sha256, digests.size)
    return _Stored(digests, healed)


def _checked(file: TemporaryFile, downloaded: Downloaded) -> Digests:
    # The partial holds the length that its head declared, and the second
    # pass gives the download's raw digest (ADR 0072).
    raw = downloaded.raw_sha256
    held = file.size()
    if held != downloaded.size:
        msg = (
            f"the partial file of the download of {raw} holds {held} bytes, not"
            f" the {downloaded.size} bytes that its head declared"
        )
        raise BlobMismatchError(msg)
    return file.second_pass(raw)


def _place(
    files: StoreFiles, catalog: Catalog, entry: _Temporary, raw: str, size: int
) -> bool:
    # The heal (ADR 0072), in a worker thread. A regular file under the name
    # that has the size and hashes to its name stays, and the new file goes.
    # Any other is replaced, once the blob's revalidation rows are deleted,
    # so that no later run takes a 304 for a blob that failed its read. Only
    # a regular file is ever replaced. Either way the name is made durable
    # before the blob's row is written, since a run killed after its rename
    # may not have synced the name (ADR 0037). Says whether it healed a blob.
    file = entry.file
    with files.open_destination(blob_path(raw)) as destination:
        healed = False
        if destination.existing() is not None:
            try:
                files.check_blob(raw, size=size)
            except BlobMismatchError:
                from_thread.run(partial(catalog.drop_revalidations, raw))
                healed = True
            else:
                file.remove()
                destination.sync()
                _close(entry)
                return False
        file.place(destination)
    _close(entry)
    return healed


def _discard(entry: _Temporary) -> None:
    # Runs in a worker thread: removes a temporary file that holds nothing
    # the store keeps, and closes it.
    entry.file.remove()
    _close(entry)


def _discard_quietly(entry: _Temporary) -> None:
    # As `_discard`, on the way out of a failure, whose error goes on, so a
    # failure to remove or close is passed over. A file that could not be
    # removed stays open and recorded, so that the run's close removes it
    # through its own descriptor, which holds a partial's lock.
    try:
        _remove(entry.file)
    except StoreError:
        return
    with suppress(StoreError):
        _close(entry)


def _close(entry: _Temporary) -> None:
    entry.done = True
    entry.file.close()


def _remove(file: TemporaryFile) -> None:
    # A file that its rename placed is no longer in `tmp/`, and `remove`
    # refuses it as misuse; nothing of it is left to remove then. A
    # placement can fail after its rename, as when a directory's sync fails.
    with suppress(InternalError):
        file.remove()


def _clear(
    entries: list[_Temporary], *, returned: bool, failures: list[StoreError]
) -> list[str]:
    # Runs in a worker thread: lets each file go, kept or removed, and
    # returns the names of the partials whose rows must go too. Each file is
    # tried even when an earlier one failed.
    rows: list[str] = []
    for entry in entries:
        file = entry.file
        keep = not returned and entry.keepable
        try:
            if not keep:
                _remove(file)
                if entry.row:
                    rows.append(file.name)
        except StoreError as error:
            failures.append(error)
        try:
            file.close()
        except StoreError as error:
            failures.append(error)
        entry.done = True
    return rows


def _pieces(data: bytes, size: int) -> Iterator[bytes]:
    # A piece at a time, polling for cancellation before each, so that a call
    # in a worker thread is short however large the bytes are (ADR 0009).
    view = memoryview(data)
    for start in range(0, len(data), size):
        from_thread.check_cancelled()
        yield bytes(view[start : start + size])
