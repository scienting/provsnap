# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The Merkle roots and the record-set digest.

This module implements "Index, Roots, and the Record-Set Digest" in the lock
specification (`docs/spec/lock-v1.md`), and ADR 0023 records its reasons.
"""

import hashlib
from collections.abc import Iterable, Mapping
from itertools import pairwise

from .canonical import DIGEST, digest, jcs
from .errors import fail
from .records import LICENSE_ID, check_id
from .values import map_value

_LEAF_VALUES = {"_record_sha256": DIGEST, "_license": LICENSE_ID}
_LEAF_KINDS = {"_record_sha256": "a digest string", "_license": "a license ID"}

type Node = tuple[int, int, str]
"""A subtree: its half-open range of leaves, and its hash in hex."""


def tree_input(leaves: list[bytes], nodes: list[Node] | None = None) -> bytes:
    """Build the bytes whose SHA-256 is the Merkle Tree Hash.

    That is nothing for no leaves, `0x00 || d(0)` for one leaf, and
    `0x01 || left || right` otherwise, as RFC 6962 section 2.1 defines.

    Args:
        leaves: The leaf data, in order.
        nodes: If given, every subtree is appended to it, in post-order.

    Returns:
        The input of the final hash.
    """
    return _node_input(leaves, 0, len(leaves), nodes)


def _node_input(
    leaves: list[bytes], lo: int, hi: int, nodes: list[Node] | None
) -> bytes:
    """Build the hash input of the subtree of leaves lo to hi."""
    if hi == lo:
        return b""
    if hi - lo == 1:
        data = b"\x00" + leaves[lo]
    else:
        # The split is at k, the largest power of two smaller than n = hi - lo.
        split = lo + (1 << ((hi - lo - 1).bit_length() - 1))
        left = hashlib.sha256(_node_input(leaves, lo, split, nodes)).digest()
        right = hashlib.sha256(_node_input(leaves, split, hi, nodes)).digest()
        data = b"\x01" + left + right
    if nodes is not None:
        nodes.append((lo, hi, hashlib.sha256(data).hexdigest()))
    return data


def index_leaves(rows: Iterable[Mapping[str, object]], column: str) -> list[bytes]:
    """Order index rows by `_id` and build their leaves.

    Args:
        rows: Index rows, in any order, each with `_id` and `column`.
        column: `_record_sha256` for the data root, `_license` for the
            license root.

    Returns:
        `JCS([_id, row[column]])` for each row, in byte order of `_id`.

    Raises:
        LockV1Error: `canonical.null_not_allowed` and
            `canonical.type_mismatch` for an `_id` that is null or not a string,
            and `record.invalid_id` for an `_id` that breaks its grammar. Also,
            `record.invalid_value` for a record hash that is not a digest string
            or a license that is not a license ID, and `record.duplicate_id` for
            an `_id` that occurs twice.
        ValueError: For a `column` that is not one of the two.
    """
    if column not in _LEAF_VALUES:
        message = f"no root has leaves of {column!r}"
        raise ValueError(message)
    rows = list(rows)
    for row in rows:
        _check_row(row, (column,))
    ordered = sorted(rows, key=lambda row: str(row["_id"]).encode())
    for first, second in pairwise(ordered):
        if first["_id"] == second["_id"]:
            fail("record.duplicate_id", f"{first['_id']} occurs twice")
    return [jcs([row["_id"], row[column]]) for row in ordered]


def _check_row(row: Mapping[str, object], columns: Iterable[str]) -> str:
    """Check an index row's `_id` and leaf values; return the `_id`."""
    row_id = check_id(map_value("string", row.get("_id"), nullable=False))
    for column in columns:
        value = row.get(column)
        if not isinstance(value, str) or not _LEAF_VALUES[column].fullmatch(value):
            fail(
                "record.invalid_value",
                f"{column}: {value!r} is not {_LEAF_KINDS[column]}",
            )
    return row_id


def check_index(
    rows: Iterable[Mapping[str, object]], lock_record_set: Mapping[str, object]
) -> dict[str, object]:
    """Read a stored index in one pass and check it against its lock.

    The rows must arrive in strictly ascending `_id` byte order, and the index
    must give the record count and both roots that the lock states for its
    record set.

    Args:
        rows: The index rows as stored, each with `_id`, `_record_sha256`, and
            `_license`.
        lock_record_set: What the lock states of the record set: `records`,
            `root_sha256`, and `license_root_sha256`.

    Returns:
        The record count and the two roots that the index gives.

    Raises:
        LockV1Error: The codes of `index_leaves` for a row; `record.duplicate_id`
            for a row whose `_id` equals the one before it, and `index.unsorted`
            for one that sorts before it; and `index.lock_mismatch` for an index
            that disagrees with the lock.
    """
    stored, previous = [], None
    for row in rows:
        row_id = _check_row(row, _LEAF_VALUES)
        key = row_id.encode()
        if previous is not None and key == previous:
            fail("record.duplicate_id", f"two rows in a row have the _id {row_id}")
        if previous is not None and key < previous:
            fail("index.unsorted", f"{row_id} follows {previous.decode()}")
        previous = key
        stored.append(row)
    found: dict[str, object] = {
        "records": len(stored),
        "root_sha256": data_root(stored),
        "license_root_sha256": license_root(stored),
    }
    for member, value in found.items():
        stated = lock_record_set.get(member)
        if type(stated) is not type(value) or stated != value:
            fail(
                "index.lock_mismatch",
                f"{member}: the index gives {value}, and the lock {stated}",
            )
    return found


def merkle_root(leaves: list[bytes]) -> str:
    """Write the Merkle Tree Hash of the leaves as a digest string.

    Args:
        leaves: The leaf data, in order.

    Returns:
        `sha256:` and the hex of the root.
    """
    return digest(tree_input(leaves))


def data_root(rows: Iterable[Mapping[str, object]]) -> str:
    """Compute `root_sha256` over a record set's index.

    Args:
        rows: Index rows with `_id` and `_record_sha256`.

    Returns:
        The data root.

    Raises:
        LockV1Error: The codes of `index_leaves`.
    """
    return merkle_root(index_leaves(rows, "_record_sha256"))


def license_root(rows: Iterable[Mapping[str, object]]) -> str:
    """Compute `license_root_sha256` over a record set's index.

    Args:
        rows: Index rows with `_id` and `_license`.

    Returns:
        The license root.

    Raises:
        LockV1Error: The codes of `index_leaves`.
    """
    return merkle_root(index_leaves(rows, "_license"))


def record_set_digest(
    root_sha256: str, schema_sha256: str, license_root_sha256: str
) -> str:
    """Compute the digest that identifies a record set.

    Args:
        root_sha256: The data root.
        schema_sha256: The schema hash.
        license_root_sha256: The license root.

    Returns:
        `digest(JCS({license_root_sha256, root_sha256, schema_sha256}))`.
    """
    return digest(
        jcs(
            {
                "license_root_sha256": license_root_sha256,
                "root_sha256": root_sha256,
                "schema_sha256": schema_sha256,
            }
        )
    )
