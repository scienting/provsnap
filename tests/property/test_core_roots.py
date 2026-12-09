# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of the two roots of a record set, and of the Merkle Tree Hash.

Covers "The Merkle Tree Hash", "The Data Root", and "The License Root" in the lock
specification (`docs/spec/lock-v1.md`), and ADR 0023.
"""

import hashlib
from random import Random

from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.canonical import digest
from provsnap._core.merkle import data_root, license_root, merkle_tree_hash

RECORD_IDS = st.from_regex(r"\A[a-z0-9][a-z0-9._-]{0,8}:[!-~]{1,12}\Z")
DIGESTS = st.binary(min_size=1, max_size=8).map(digest)
LICENSES = st.sampled_from(["CC0-1.0", "CC-BY-4.0", "MIT", "LicenseRef-x"])
ROWS = st.lists(st.tuples(RECORD_IDS, DIGESTS, LICENSES), unique_by=lambda r: r[0])


def _reference_mth(leaves: list[bytes]) -> bytes:
    # RFC 6962 section 2.1 over slices: a second implementation to compare.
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


@given(st.lists(st.binary(max_size=4), max_size=40))
def test_the_tree_hash_agrees_with_a_second_implementation(leaves: list[bytes]) -> None:
    """Every count of leaves, whether odd or even."""
    assert merkle_tree_hash(leaves) == _reference_mth(leaves)


@given(ROWS, st.randoms(use_true_random=False))
def test_the_roots_ignore_row_order(
    rows: list[tuple[str, str, str]], random: Random
) -> None:
    """Rows in any order, or in batches of any size, give one root."""
    shuffled = list(rows)
    random.shuffle(shuffled)
    data = [(record_id, sha) for record_id, sha, _ in rows]
    licenses = [(record_id, license_id) for record_id, _, license_id in rows]
    assert data_root([(r, s) for r, s, _ in shuffled]) == data_root(data)
    assert license_root([(r, lic) for r, _, lic in shuffled]) == license_root(licenses)


@given(ROWS.filter(bool), st.data())
def test_a_changed_record_hash_changes_only_the_data_root(
    rows: list[tuple[str, str, str]], data: st.DataObject
) -> None:
    """The license root is computed from other leaves."""
    index = data.draw(st.integers(0, len(rows) - 1))
    record_id, sha, license_id = rows[index]
    changed = list(rows)
    changed[index] = (record_id, digest(sha.encode()), license_id)
    assert data_root([(r, s) for r, s, _ in changed]) != data_root(
        [(r, s) for r, s, _ in rows]
    )
    assert license_root([(r, lic) for r, _, lic in changed]) == license_root(
        [(r, lic) for r, _, lic in rows]
    )


@given(ROWS.filter(bool), st.data())
def test_a_changed_license_changes_only_the_license_root(
    rows: list[tuple[str, str, str]], data: st.DataObject
) -> None:
    """A change of license never changes the data root."""
    index = data.draw(st.integers(0, len(rows) - 1))
    record_id, sha, license_id = rows[index]
    other = data.draw(LICENSES.filter(lambda value: value != license_id))
    changed = list(rows)
    changed[index] = (record_id, sha, other)
    assert license_root([(r, lic) for r, _, lic in changed]) != license_root(
        [(r, lic) for r, _, lic in rows]
    )
    assert data_root([(r, s) for r, s, _ in changed]) == data_root(
        [(r, s) for r, s, _ in rows]
    )


@given(ROWS, st.tuples(RECORD_IDS, DIGESTS, LICENSES))
def test_an_added_record_changes_both_roots(
    rows: list[tuple[str, str, str]], extra: tuple[str, str, str]
) -> None:
    """Adding a record adds a leaf to both trees."""
    if extra[0] in {row[0] for row in rows}:
        return
    grown = [*rows, extra]
    assert data_root([(r, s) for r, s, _ in grown]) != data_root(
        [(r, s) for r, s, _ in rows]
    )
    assert license_root([(r, lic) for r, _, lic in grown]) != license_root(
        [(r, lic) for r, _, lic in rows]
    )
