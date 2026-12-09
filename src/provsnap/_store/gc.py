# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The rule that selects what `gc` removes, as a pure function.

ADR 0080 has `gc` run only when the user asks, and remove two kinds of file,
each only once it is older than a grace period of 14 days: the blobs that
no snapshot references, and the temporary files. `gc` holds the store lock
exclusively throughout, so no run is open meanwhile, and the grace period,
which `git gc` also keeps, protects the recent files of a process that held
no lock.

The rule here decides and does nothing else: it opens no file, reads no
clock, and removes nothing, so that ADR 0083 can put it in the mutation run.
Its caller, the store's maintenance, lists the store under the exclusive
lock and hands over what it found, with what `lstat` said of each entry. It
also hands over the set of `raw_sha256` values that the snapshots
reference, which it takes from its own caller, since only the engine's
retrieval manifest records the blobs of observed artifacts (ADR 0017), and
the wall-clock time. It then removes what the rule selected.

**What a caller lists.**
A caller lists only what it could remove: each entry at the path that
`provsnap._store.layout` builds for its digest or name, and nothing else.

- Under `blobs/sha256/`, a file whose listed names `blob_digest` turns into
  a digest, so that it lies at `blob_path` of that digest. A name that is not
  64 hexadecimal digits, or a file under the wrong fan-out directories, is
  skipped.
- In `tmp/`, an entry whose name `is_temporary_name` accepts. Any other
  entry is skipped.

What the caller skips stays in place, as the rebuild leaves the odd files
that it skips (ADR 0080), so a removal never takes a path that the layout
did not build. Such a walk never names one blob, or one temporary file,
twice, so a listing that does is refused as a defect. Were its entries to
differ, a stale copy could otherwise have a recent blob removed under its
digest.

**What the rule selects.**

- A blob, by its `raw_sha256`, when its entry is a regular file, no
  snapshot references it, and its time of last change is older than the
  grace period.
- A temporary file, by its name, when its entry is a regular file whose
  time of last change is older than the grace period. A partial download
  that a run kept to resume is one too (ADR 0075), and its caller removes
  the partial's row with it.

"Older than" is strict: a file whose age is exactly the grace period stays,
which is the side that removes less. A time of change after the wall-clock
time is no age at all, so such a file stays too.

**What it never selects.**
A link, a directory, or anything else that is not a regular file is never
selected, so no link is followed or removed through. Nothing in `runs/` or
`snapshots/` is selected, journals among them: the selection names only
blobs, by digest, and temporary files, by name, from which
`provsnap._store.layout` builds the only paths that a removal may take.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from provsnap._core.canonical import is_digest_string
from provsnap._core.errors import InternalError
from provsnap._store.disk import FileKind, FileStatus
from provsnap._store.layout import is_temporary_name

GRACE_PERIOD = timedelta(days=14)
"""How long `gc` leaves a file alone after its last change (ADR 0080)."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_NANOSECONDS_PER_MICROSECOND = 1_000
_NO_TIME = timedelta(0)


@dataclass(frozen=True, slots=True, kw_only=True)
class ListedBlob:
    """A file that the listing found at a blob's path below `blobs/sha256/`.

    The caller lists only a file at the path that
    `provsnap._store.layout.blob_path` builds for its digest, as
    `provsnap._store.layout.blob_digest` finds it from the listed names.

    Attributes:
        raw_sha256: The digest that the file's path names, as a digest string
            ("SHA-256 and Digest Strings" in the lock specification).
        status: What `lstat` said of the entry, without following a link.
    """

    raw_sha256: str
    status: FileStatus

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the digest is not a digest string, or the status
                is not a `FileStatus`.
        """
        if not is_digest_string(self.raw_sha256):
            msg = "a listed blob's raw_sha256 must be a digest string"
            raise InternalError(msg)
        if type(self.status) is not FileStatus:
            msg = "a listed blob's status is a FileStatus"
            raise InternalError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class ListedTemporary:
    """An entry that the listing of `tmp/` found under a temporary file's name.

    The caller lists only an entry whose name
    `provsnap._store.layout.is_temporary_name` accepts, and leaves every
    other entry of `tmp/` alone.

    Attributes:
        name: The entry's name, which `provsnap._store.layout` takes for a
            temporary file's.
        status: What `lstat` said of the entry, without following a link.
    """

    name: str
    status: FileStatus

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the name is not a temporary file's, or the
                status is not a `FileStatus`.
        """
        if not is_temporary_name(self.name):
            msg = "a listed temporary file must have a temporary file's name"
            raise InternalError(msg)
        if type(self.status) is not FileStatus:
            msg = "a listed temporary file's status is a FileStatus"
            raise InternalError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """What `gc` removes, each kind sorted, with no name twice.

    Attributes:
        blobs: The `raw_sha256` of each blob to remove, with its rows.
        temporaries: The name of each temporary file to remove, with its
            partial's row where it has one.
    """

    blobs: tuple[str, ...]
    temporaries: tuple[str, ...]


def select_removals(
    *,
    blobs: Iterable[ListedBlob],
    temporaries: Iterable[ListedTemporary],
    referenced: Collection[str],
    now: datetime,
    grace: timedelta = GRACE_PERIOD,
) -> Selection:
    """Select what `gc` removes from a listing of the store (ADR 0080).

    Args:
        blobs: Each file that the listing found under a blob's name.
        temporaries: Each file that the listing found under a temporary
            file's name.
        referenced: The `raw_sha256` of each blob that a snapshot references,
            as digest strings.
        now: The wall-clock time, as an aware `datetime`.
        grace: How long a file stays after its last change; zero removes
            every file changed before `now`.

    Returns:
        The blobs and the temporary files to remove.

    Raises:
        InternalError: If an entry is not a `ListedBlob` or a
            `ListedTemporary`, a listing names one blob or one temporary
            file twice, a referenced digest is not a digest string, `now` is
            not an aware `datetime`, or `grace` is not a `timedelta` of zero
            or more.

    Examples:
        >>> from provsnap._store.disk import FileKind, FileStatus
        >>> def regular(day: int) -> FileStatus:
        ...     moment = datetime(2026, 11, day, tzinfo=UTC).timestamp()
        ...     return FileStatus(
        ...         kind=FileKind.REGULAR, mode=0o444, owner=1000, size=1,
        ...         device=1, inode=day, modified_ns=int(moment) * 10**9, links=1,
        ...     )
        >>> old, kept = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        >>> select_removals(
        ...     blobs=[
        ...         ListedBlob(raw_sha256=old, status=regular(1)),
        ...         ListedBlob(raw_sha256=kept, status=regular(1)),
        ...         ListedBlob(raw_sha256="sha256:" + "c" * 64, status=regular(30)),
        ...     ],
        ...     temporaries=[],
        ...     referenced={kept},
        ...     now=datetime(2026, 12, 3, tzinfo=UTC),
        ... ).blobs == (old,)
        True
    """
    kept = _referenced(referenced)
    cut = _cut(now, grace)
    listed_blobs: set[str] = set()
    chosen_blobs: list[str] = []
    for blob in blobs:
        if type(blob) is not ListedBlob:
            msg = "gc's listing of blobs holds ListedBlob entries"
            raise InternalError(msg)
        if blob.raw_sha256 in listed_blobs:
            msg = "gc's listing of blobs names one blob twice"
            raise InternalError(msg)
        listed_blobs.add(blob.raw_sha256)
        if blob.raw_sha256 not in kept and _older(blob.status, cut):
            chosen_blobs.append(blob.raw_sha256)
    listed_temporaries: set[str] = set()
    chosen_temporaries: list[str] = []
    for temporary in temporaries:
        if type(temporary) is not ListedTemporary:
            msg = "gc's listing of temporary files holds ListedTemporary entries"
            raise InternalError(msg)
        if temporary.name in listed_temporaries:
            msg = "gc's listing of temporary files names one file twice"
            raise InternalError(msg)
        listed_temporaries.add(temporary.name)
        if _older(temporary.status, cut):
            chosen_temporaries.append(temporary.name)
    return Selection(
        blobs=tuple(sorted(chosen_blobs)),
        temporaries=tuple(sorted(chosen_temporaries)),
    )


def _referenced(referenced: Collection[str]) -> frozenset[str]:
    # Checked one by one before the set is built, so that an entry that is
    # not a string fails here and not in hashing.
    for digest in referenced:
        if not is_digest_string(digest):
            msg = "each raw_sha256 that a snapshot references must be a digest string"
            raise InternalError(msg)
    return frozenset(referenced)


def _cut(now: datetime, grace: timedelta) -> int:
    # The time of change, in nanoseconds since the epoch, before which a file
    # is older than the grace period. Integers keep the comparison exact: a
    # `datetime` and a `timedelta` both count whole microseconds.
    if not isinstance(now, datetime) or now.utcoffset() is None:
        msg = "gc's wall-clock time is an aware datetime"
        raise InternalError(msg)
    if type(grace) is not timedelta or grace < _NO_TIME:
        msg = "gc's grace period is a timedelta of zero or more"
        raise InternalError(msg)
    return _nanoseconds(now - _EPOCH) - _nanoseconds(grace)


def _nanoseconds(span: timedelta) -> int:
    return span // _MICROSECOND * _NANOSECONDS_PER_MICROSECOND


def _older(status: FileStatus, cut: int) -> bool:
    # A regular file, never a link or anything else, whose last change came
    # strictly before the cut.
    return status.kind is FileKind.REGULAR and status.modified_ns < cut
