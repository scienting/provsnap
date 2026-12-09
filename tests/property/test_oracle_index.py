# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on reading and checking a stored index.

Covers "The Index" in the lock specification (`docs/spec/lock-v1.md`). A stored
index is read in one pass, in strictly ascending `_id` byte order, and each row
is checked as it is read. The index is its lock's only when its record count,
data root, and license root are the lock's. Each case plants at most one fault,
in the rows or in what the lock states. ADR 0023 holds the reasons for the index
and its roots.
"""

from dataclasses import asdict

from hypothesis import given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    BAD_DIGESTS,
    BAD_LICENSE_IDS,
    BAD_RECORD_IDS,
    DIGESTS,
    LICENSE_IDS,
    RECORD_IDS,
    agree,
)

from oracle.lockv1 import check_index as oracle_check_index
from oracle.lockv1 import data_root, license_root
from provsnap._core.diffing import IndexSummary, check_index

type Row = dict[str, object]

ROW_FAULTS: dict[str, tuple[str, st.SearchStrategy[object], str]] = {
    "bad _id": ("_id", BAD_RECORD_IDS, "record.invalid_id"),
    "null _id": ("_id", st.none(), "canonical.null_not_allowed"),
    "number _id": ("_id", st.sampled_from((1, 1.5, True)), "canonical.type_mismatch"),
    "bad _record_sha256": (
        "_record_sha256",
        st.none() | st.just(1) | BAD_DIGESTS,
        "record.invalid_value",
    ),
    "bad _license": (
        "_license",
        st.none() | st.just(1) | BAD_LICENSE_IDS,
        "record.invalid_value",
    ),
}
"""A bad value of one column of a row: the column, the values, and the
condition."""

LOCK_FAULTS = ("records", "root_sha256", "license_root_sha256")


@st.composite
def stored_indexes(draw: st.DrawFn) -> tuple[list[Row], dict[str, object], str]:
    """Draw a stored index and what its lock states, with at most one fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The rows, as stored; the lock's `records`, `root_sha256`, and
        `license_root_sha256`; and the condition that the fault gives, or
        `ACCEPTED`.
    """
    fault = draw(
        st.sampled_from(
            (
                "none",
                "none",
                "none",
                "none",
                "duplicate",
                "unsorted",
                *LOCK_FAULTS,
                *ROW_FAULTS,
            )
        )
    )
    least = {"none": 0, "unsorted": 2, **dict.fromkeys(LOCK_FAULTS, 0)}.get(fault, 1)
    ids = draw(st.lists(RECORD_IDS, min_size=least, max_size=20, unique=True))
    rows: list[Row] = [
        {
            "_id": record_id,
            "_record_sha256": draw(DIGESTS),
            "_license": draw(LICENSE_IDS),
        }
        for record_id in sorted(ids, key=str.encode)
    ]
    lock: dict[str, object] = {
        "records": len(rows),
        "root_sha256": data_root(rows),
        "license_root_sha256": license_root(rows),
    }
    if fault == "none":
        return rows, lock, ACCEPTED
    if fault == "records":
        count = draw(
            st.sampled_from(
                sorted({len(rows) + 1, max(len(rows) - 1, 0), 0} - {len(rows)})
            )
        )
        return rows, lock | {"records": count}, "index.lock_mismatch"
    if fault in LOCK_FAULTS:
        other = draw(DIGESTS.filter(lambda value: value != lock[fault]))
        return rows, lock | {fault: other}, "index.lock_mismatch"
    at = draw(st.integers(0, len(rows) - 1))
    if fault == "duplicate":
        # The same _id with another record hash and license: a repeat is a
        # repeated _id, not a repeated row.
        twin = rows[at] | {
            "_record_sha256": draw(
                DIGESTS.filter(lambda value: value != rows[at]["_record_sha256"])
            ),
            "_license": draw(
                LICENSE_IDS.filter(lambda value: value != rows[at]["_license"])
            ),
        }
        rows.insert(at + draw(st.integers(0, 1)), twin)
        return rows, lock, "record.duplicate_id"
    if fault == "unsorted":
        at = min(at, len(rows) - 2)
        rows[at], rows[at + 1] = rows[at + 1], rows[at]
        return rows, lock, "index.unsorted"
    column, values, code = ROW_FAULTS[fault]
    rows[at] = rows[at] | {column: draw(values)}
    return rows, lock, code


@given(stored_indexes())
def test_index_checks_agree(case: tuple[list[Row], dict[str, object], str]) -> None:
    """Both accept an index of its lock, and reject any other alike."""
    rows, lock, code = case
    triples = [(row["_id"], row["_record_sha256"], row["_license"]) for row in rows]
    summary = IndexSummary(
        records=int(str(lock["records"])),
        root_sha256=str(lock["root_sha256"]),
        license_root_sha256=str(lock["license_root_sha256"]),
    )
    agree(
        lambda: asdict(check_index(triples, summary)),
        lambda: oracle_check_index(rows, lock),
        code,
    )
