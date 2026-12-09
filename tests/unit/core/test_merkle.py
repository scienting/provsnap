# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Merkle Tree Hash, the two roots, and the record-set digest.

Covers "Index, Roots, and the Record-Set Digest" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0023.
"""

import hashlib

import pytest
from exact_errors import raises_exactly

from provsnap._core.canonical import canonical_json, digest
from provsnap._core.errors import (
    DuplicateRecordIdError,
    InternalError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    NullNotAllowedError,
    TypeMismatchError,
)
from provsnap._core.merkle import (
    MerkleAccumulator,
    data_root,
    license_root,
    merkle_tree_hash,
    record_set_digest,
)

EMPTY = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ONE = digest(b"1")
TWO = digest(b"2")


def _reference_mth(leaves: list[bytes]) -> bytes:
    # RFC 6962 section 2.1, written over slices, as a second implementation.
    if not leaves:
        return hashlib.sha256().digest()
    if len(leaves) == 1:
        return hashlib.sha256(b"\x00" + leaves[0]).digest()
    split = 1
    while split * 2 < len(leaves):
        split *= 2
    left = _reference_mth(leaves[:split])
    right = _reference_mth(leaves[split:])
    return hashlib.sha256(b"\x01" + left + right).digest()


@pytest.mark.parametrize("count", range(18))
def test_the_tree_hash_matches_a_second_implementation(count: int) -> None:
    """Every count from 0 to 17 leaves, whether odd or even."""
    leaves = [bytes([index]) * index for index in range(count)]
    assert merkle_tree_hash(leaves) == _reference_mth(leaves)


def test_the_tree_hash_of_no_leaves_is_the_hash_of_no_bytes() -> None:
    """`MTH()` is SHA-256 of the empty string."""
    assert merkle_tree_hash([]) == hashlib.sha256(b"").digest()


def test_a_leaf_is_bytes() -> None:
    """Text is a defect in the caller, never encoded."""
    with raises_exactly(InternalError, "expected bytes as a leaf, not str"):
        merkle_tree_hash([b"a", "b"])  # ty: ignore[invalid-argument-type]


def test_the_data_root_sorts_rows_by_id_in_byte_order() -> None:
    """Row order never matters, and 10 sorts before 2."""
    rows = [("demo.item:2", TWO), ("demo.item:10", ONE)]
    leaves = [
        canonical_json(["demo.item:10", ONE]),
        canonical_json(["demo.item:2", TWO]),
    ]
    expected = "sha256:" + merkle_tree_hash(leaves).hex()
    assert data_root(rows) == expected
    assert data_root(reversed(rows)) == expected
    assert data_root(iter(rows)) == expected


def test_the_root_of_no_rows_is_the_digest_of_no_bytes() -> None:
    """Both roots of an empty record set."""
    assert data_root([]) == EMPTY
    assert license_root([]) == EMPTY


def test_the_license_root_uses_the_license_as_the_second_member() -> None:
    """The leaves are [_id, _license], and a license change changes the root."""
    rows = [("a:1", "CC0-1.0"), ("a:2", "CC-BY-4.0")]
    leaves = [canonical_json(["a:1", "CC0-1.0"]), canonical_json(["a:2", "CC-BY-4.0"])]
    assert license_root(rows) == "sha256:" + merkle_tree_hash(leaves).hex()
    assert license_root([("a:1", "CC0-1.0"), ("a:2", "MIT")]) != license_root(rows)


@pytest.mark.parametrize("root", [data_root, license_root])
def test_an_index_row_is_a_pair(root: object) -> None:
    """A list or a triple is a defect in the caller."""
    assert callable(root)
    with raises_exactly(InternalError, "expected an index row as a pair, not list"):
        root([["a:1", ONE]])
    with raises_exactly(InternalError, "expected an index row as a pair, not tuple"):
        root([("a:1", ONE, ONE)])


@pytest.mark.parametrize("root", [data_root, license_root])
def test_an_index_id_follows_its_grammar(root: object) -> None:
    """The _id of every row is checked."""
    assert callable(root)
    message = (
        "'1' is not an _id: at most 255 ASCII characters, a prefix of a-z, 0-9,"
        " ., _, -, a colon, and printable characters with no space"
    )
    with raises_exactly(InvalidRecordIdError, message):
        root([("1", "CC0-1.0")])


@pytest.mark.parametrize(
    ("root", "value"), [(data_root, ONE), (license_root, "CC0-1.0")]
)
def test_an_id_occurs_once_in_an_index(root: object, value: str) -> None:
    """A repeated _id fails, wherever the two rows are."""
    assert callable(root)
    rows = [("a:1", value), ("a:2", value), ("a:1", value)]
    with raises_exactly(
        DuplicateRecordIdError, "two rows of the index have the _id a:1"
    ):
        root(rows)


@pytest.mark.parametrize(
    "value", [None, 7, ONE.removeprefix("sha256:"), ONE.upper(), ONE + " "]
)
def test_a_record_hash_is_a_digest_string(value: object) -> None:
    """Any other value, including null and a number, is invalid."""
    message = f"a:1: _record_sha256 {value!r} is not a digest string"
    with raises_exactly(InvalidRecordValueError, message):
        data_root([("a:1", value)])


@pytest.mark.parametrize("value", ["CC BY", "", 1, "x" * 129, None])
def test_a_license_is_a_license_id(value: object) -> None:
    """The license-ID grammar of "`licensing`" in the lock specification."""
    message = f"a:1: _license {value!r} is not a license ID"
    with raises_exactly(InvalidRecordValueError, message):
        license_root([("a:1", value)])


@pytest.mark.parametrize("root", [data_root, license_root])
def test_an_index_id_is_a_string_and_never_null(root: object) -> None:
    """An _id of an index row is checked as in a record."""
    assert callable(root)
    with raises_exactly(NullNotAllowedError, "an _id is never null"):
        root([(None, ONE)])
    with raises_exactly(TypeMismatchError, "expected a string as an _id, not int"):
        root([(7, ONE)])


def test_the_record_set_digest_hashes_the_three_digests() -> None:
    """The object has exactly the three members, sorted."""
    expected = digest(
        canonical_json(
            {"license_root_sha256": TWO, "root_sha256": ONE, "schema_sha256": EMPTY}
        )
    )
    assert record_set_digest(ONE, EMPTY, TWO) == expected


@pytest.mark.parametrize("position", range(3))
def test_each_part_of_a_record_set_digest_is_a_digest_string(position: int) -> None:
    """Each argument is checked, and named when it fails."""
    names = ["root_sha256", "schema_sha256", "license_root_sha256"]
    values: list[object] = [ONE, TWO, EMPTY]
    values[position] = "bad"
    message = f"{names[position]} must be a digest string, not 'bad'"
    with raises_exactly(InternalError, message):
        record_set_digest(*values)


def test_merkle_accumulator_matches_merkle_tree_hash_across_all_sizes() -> None:
    """Streaming O(log N) accumulator matches `merkle_tree_hash` up to 260 leaves."""
    acc = MerkleAccumulator()
    assert acc.count == 0
    assert acc.root() == hashlib.sha256(b"").digest()
    assert acc.root_digest() == EMPTY
    leaves: list[bytes] = []
    for index in range(260):
        leaf = f"leaf-{index}".encode()
        leaves.append(leaf)
        acc.add(leaf)
        assert acc.count == index + 1
        expected = merkle_tree_hash(leaves)
        # Calling `root()` repeatedly must not mutate internal state.
        assert acc.root() == expected
        assert acc.root() == expected
        assert acc.root_digest() == "sha256:" + expected.hex()
    assert acc.root() == _reference_mth(leaves)


def test_merkle_accumulator_rejects_non_bytes_leaf() -> None:
    """Passing a non-bytes leaf to `MerkleAccumulator.add` raises `InternalError`."""
    acc = MerkleAccumulator()
    with raises_exactly(InternalError, "expected bytes as a leaf, not str"):
        acc.add("bad")  # ty: ignore[invalid-argument-type]
    assert acc.count == 0
