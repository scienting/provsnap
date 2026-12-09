# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The Merkle Tree Hash, the two roots of a record set, and its digest.

Implements "Index, Roots, and the Record-Set Digest" in the lock specification
(`docs/spec/lock-v1.md`): the index, the Merkle Tree Hash of RFC 6962, the data
root (`root_sha256`), the license root (`license_root_sha256`), and the
record-set digest. ADR 0023, The Record-Set Root as an RFC 6962 Merkle Tree,
gives the reasons.

Both roots are computed from the index alone: one row per record, as the pair
of its `_id` and its `_record_sha256` for the data root, or of its `_id`
and its `_license` for the license root. The rows may come in any order,
because the leaves are sorted by `_id` in byte order before hashing.
"""

import hashlib
import itertools
from collections.abc import Callable, Iterable, Sequence

from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    format_digest,
    is_digest_string,
    misuse,
)
from provsnap._core.errors import (
    DuplicateRecordIdError,
    InternalError,
    InvalidRecordValueError,
)
from provsnap._core.license_ids import is_license_id
from provsnap._core.records import check_record_id

_LEAF = b"\x00"
_NODE = b"\x01"
_ROW_SIZE = 2
_EMPTY_ROOT = hashlib.sha256(b"").digest()


class MerkleAccumulator:
    """Streaming O(log N) RFC 6962 Merkle Tree Hash accumulator.

    Maintains at most `ceil(log2(N))` 32-byte subtree digests (at most 53
    digests, ~1.7 KiB, for 2**53 leaves) and produces the exact same 32-byte
    root as `merkle_tree_hash` for every sequence length N >= 0.
    """

    __slots__ = ("_count", "_levels")

    def __init__(self) -> None:
        """Start an empty accumulator."""
        self._levels: list[bytes | None] = []
        self._count = 0

    @property
    def count(self) -> int:
        """Number of leaves fed into this accumulator."""
        return self._count

    def add(self, leaf: bytes) -> None:
        """Append one leaf to the tree in $O(1)$ amortized time.

        Args:
            leaf: The leaf payload bytes.

        Raises:
            InternalError: If `leaf` is not `bytes`.
        """
        if type(leaf) is not bytes:
            raise misuse(leaf, "bytes as a leaf")
        node = hashlib.sha256(_LEAF + leaf).digest()
        level = 0
        while level < len(self._levels):
            left = self._levels[level]
            if left is None:
                self._levels[level] = node
                break
            node = hashlib.sha256(_NODE + left + node).digest()
            self._levels[level] = None
            level += 1
        else:
            self._levels.append(node)
        self._count += 1

    def root(self) -> bytes:
        """Return the current 32-byte RFC 6962 root without mutating state.

        Returns:
            The 32-byte root digest.
        """
        if self._count == 0:
            return _EMPTY_ROOT
        nodes = [node for node in self._levels if node is not None]
        acc = nodes[0]
        for node in nodes[1:]:
            acc = hashlib.sha256(_NODE + node + acc).digest()
        return acc

    def root_digest(self) -> str:
        """Return the current root formatted as a `sha256:` digest string.

        Returns:
            The formatted digest string.
        """
        return format_digest(self.root())


def merkle_tree_hash(leaves: Sequence[bytes]) -> bytes:
    """Return the Merkle Tree Hash of RFC 6962 section 2.1.

    `MTH()` is the SHA-256 of no bytes. `MTH(d0)` is
    `SHA-256(0x00 || d0)`. For `n > 1` leaves, with `k` the largest power
    of two below `n`, `MTH(D)` is `SHA-256(0x01 || MTH(D[:k]) ||
    MTH(D[k:]))`. Nodes are joined as raw 32-byte digests, and an odd leaf is
    never duplicated.

    Args:
        leaves: The leaf data, in order.

    Returns:
        The 32-byte root.

    Raises:
        InternalError: If a leaf is not `bytes`.
    """
    for leaf in leaves:
        if type(leaf) is not bytes:
            raise misuse(leaf, "bytes as a leaf")
    if not leaves:
        return hashlib.sha256(b"").digest()
    return _subtree_hash(leaves, 0, len(leaves))


def _subtree_hash(leaves: Sequence[bytes], start: int, end: int) -> bytes:
    # `MTH(leaves[start:end])`, for `end - start >= 1`, without copying the leaves.
    count = end - start
    if count == 1:
        return hashlib.sha256(_LEAF + leaves[start]).digest()
    # The largest power of two below `count`: `k < count <= 2k`.
    split = start + (1 << ((count - 1).bit_length() - 1))
    left = _subtree_hash(leaves, start, split)
    right = _subtree_hash(leaves, split, end)
    return hashlib.sha256(_NODE + left + right).digest()


def data_root(index: Iterable[tuple[object, object]]) -> str:
    """Return the data root of a record set, `root_sha256`.

    Each leaf is `JCS([_id, _record_sha256])`, and the leaves are ordered by
    `_id` in byte order. The data root of no records is the digest of no
    bytes.

    Args:
        index: One `(_id, _record_sha256)` pair per record, in any order.

    Returns:
        The root, as a digest string.

    Raises:
        InternalError: If a row is not a pair.
        NullNotAllowedError: If an `_id` is null.
        TypeMismatchError: If an `_id` is not a string.
        InvalidRecordIdError: If an `_id` breaks its grammar.
        DuplicateRecordIdError: If two rows share an `_id`.
        InvalidRecordValueError: If a `_record_sha256` is not a digest
            string, null included.
    """
    return _index_root(index, check_record_sha256)


def license_root(index: Iterable[tuple[object, object]]) -> str:
    """Return the license root, `license_root_sha256`.

    Each leaf is `JCS([_id, _license])`, over the rows of the data root in
    the same order. A change of license changes this root and never the data
    root.

    Args:
        index: One `(_id, _license)` pair per record, in any order.

    Returns:
        The root, as a digest string.

    Raises:
        InternalError: If a row is not a pair.
        NullNotAllowedError: If an `_id` is null.
        TypeMismatchError: If an `_id` is not a string.
        InvalidRecordIdError: If an `_id` breaks its grammar.
        DuplicateRecordIdError: If two rows share an `_id`.
        InvalidRecordValueError: If a `_license` is not a license ID, null
            included.
    """
    return _index_root(index, check_record_license)


def record_set_digest(
    root_sha256: object, schema_sha256: object, license_root_sha256: object
) -> str:
    """Return the record-set digest of one record set.

    Args:
        root_sha256: The data root, as a digest string.
        schema_sha256: The schema hash, as a digest string.
        license_root_sha256: The license root, as a digest string.

    Returns:
        The digest of the canonical JSON of the object with exactly those
        three members.

    Raises:
        InternalError: If a value is not a digest string: the values come from
            a checked lock.
    """
    members: dict[str, JsonValue] = {}
    for name, value in (
        ("license_root_sha256", license_root_sha256),
        ("root_sha256", root_sha256),
        ("schema_sha256", schema_sha256),
    ):
        if not is_digest_string(value):
            msg = f"{name} must be a digest string, not {value!r}"
            raise InternalError(msg)
        members[name] = value
    return digest(canonical_json(members))


def check_record_sha256(record_id: str, value: object) -> str:
    """Check the `_record_sha256` of an index row.

    Args:
        record_id: The row's `_id`, already checked, which the message names.
        value: The record hash.

    Returns:
        `value`, unchanged.

    Raises:
        InvalidRecordValueError: If `value` is not a digest string, whatever
            it is: null, a number, or another string.
    """
    if not is_digest_string(value):
        msg = f"{record_id}: _record_sha256 {value!r} is not a digest string"
        raise InvalidRecordValueError(msg)
    return value


def check_record_license(record_id: str, value: object) -> str:
    """Check the `_license` of an index row.

    Args:
        record_id: The row's `_id`, already checked, which the message names.
        value: The license ID.

    Returns:
        `value`, unchanged.

    Raises:
        InvalidRecordValueError: If `value` is not a license ID, whatever it
            is: null, a number, or another string.
    """
    if not is_license_id(value):
        msg = f"{record_id}: _license {value!r} is not a license ID"
        raise InvalidRecordValueError(msg)
    return value


def _index_root(
    index: Iterable[tuple[object, object]], check_value: Callable[[str, object], str]
) -> str:
    rows: list[tuple[str, str]] = []
    for row in index:
        if type(row) is not tuple or len(row) != _ROW_SIZE:
            raise misuse(row, "an index row as a pair")
        record_id = check_record_id(row[0])
        rows.append((record_id, check_value(record_id, row[1])))
    # Rows sort by _id first, and an _id is ASCII, so the order of `str` is byte
    # order. A repeated _id sorts next to itself.
    rows.sort()
    for before, after in itertools.pairwise(rows):
        if before[0] == after[0]:
            msg = f"two rows of the index have the _id {after[0]}"
            raise DuplicateRecordIdError(msg)
    leaves = [canonical_json([record_id, value]) for record_id, value in rows]
    return format_digest(merkle_tree_hash(leaves))
