# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The typed errors of the store, each in one family of the core.

ADR 0013, Exit Codes and the Error Model, gives every failure one class and
one stable string code, and `provsnap._core.errors` holds the families. The
store has eight errors, and each class sits in exactly one family and
inherits that family's exit code:

- Integrity, exit 4: a blob read back does not hash to its name, or a
  partial's second pass does not give the digest that its download computed
  (`BlobMismatchError`). A record set's table cannot be decoded, or its
  stored description is not the one its lock expects
  (`TableUnreadableError`). A retrieval manifest's bytes are not the ones
  its lock names (`ManifestMismatchError`).
- Store, exit 7: the store cannot be used (`StoreUnusableError`), the disk
  has no room (`NoSpaceError`), the store or its catalog is locked
  (`StoreLockedError`), a system call failed in any other way
  (`IoFailedError`), or the catalog cannot be trusted
  (`CatalogUnusableError`).

ADR 0070 ranks the families when several errors end one run: an integrity
error comes before a store error.

A message holds only what is safe to show. That is a digest, a path below
the store's root that the store built from validated names, a number that
provsnap parsed or counted, or a token from a closed list, such as a
system error's symbolic name. It never holds a byte of a file, a URL, a
header value, or the store's location, which is the user's own.

Three failures of the store use codes that exist elsewhere. A gzip file
that the second pass rejects is the core's `artifact.gzip_invalid`. A
misuse of the store by provsnap's own code is a plain `InternalError`, and
so is a row that the catalog's own checks refuse.
"""

from provsnap._core.errors import IntegrityError, ProvsnapError, StoreError


class BlobMismatchError(IntegrityError):
    """A blob's bytes do not hash to its name.

    A blob read back from the store hashed to another digest, or the second
    pass over a finished partial did not give the digest that its download
    computed. The message names the blob by its digest.
    """

    code = "store.blob_mismatch"


class TableUnreadableError(IntegrityError):
    """A record set's table cannot be read as the table that its lock names.

    Its file cannot be decoded, a page fails its checksum, or the schema
    description that it stores is not the one that its lock expects. The
    message names the record set, or the table by its digest.
    """

    code = "store.table_unreadable"


class ManifestMismatchError(IntegrityError):
    """A retrieval manifest's bytes are not the ones that its lock names.

    Its SHA-256 or its count of rows differs from the lock's, or the strict
    reader of manifests refuses its bytes. The message names the manifest by
    its filename, once `provsnap._store.layout` has found it to be a
    manifest's.
    """

    code = "store.manifest_mismatch"


class StoreUnusableError(StoreError):
    """The store, or a directory or file below its root, cannot be used.

    It cannot be created or opened, is a link below the root, or is not a
    directory or a regular file. In a private store, it is not the user's
    own, or group or others can write it.
    The catalog's file changed between its check and its connection, the
    store's location is not an absolute path, or no temporary name could be
    drawn.
    """

    code = "store.unusable"


class NoSpaceError(StoreError):
    """The disk has no room for what the store must write.

    A preflight found less free space than the need, or a write, a sync, or
    a rename met `ENOSPC` or `EDQUOT`.
    """

    code = "store.no_space"


class StoreLockedError(StoreError):
    """The store is held by another process, or its catalog stays busy.

    An exclusive operation found the store lock held, or the catalog stayed
    busy past its bound.
    """

    code = "store.locked"


class IoFailedError(StoreError):
    """A system call on the store's files failed, other than for space.

    The message names the error by its symbolic name, such as `EIO`. The
    run's journal that cannot keep up with its events is one too.
    """

    code = "store.io_failed"


class CatalogUnusableError(StoreError):
    """The catalog cannot be trusted, so the store refuses to use it.

    Its SQLite is below the floor or lacks a protection, it fails its
    integrity check, its schema is not its version's, its version is newer
    than provsnap knows, or it does not run in WAL mode.
    """

    code = "store.catalog_unusable"


STORE_ERRORS: dict[str, type[ProvsnapError]] = {
    error.code: error
    for error in (
        BlobMismatchError,
        TableUnreadableError,
        ManifestMismatchError,
        StoreUnusableError,
        NoSpaceError,
        StoreLockedError,
        IoFailedError,
        CatalogUnusableError,
    )
}
"""Each of the eight errors of the store, by its code."""
