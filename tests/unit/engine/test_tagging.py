# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for license tagging, `provsnap._engine.tagging` (ADR 0030).

Each test loads a registry of its own, never the one that provsnap ships:
one record set with a rule, one with key columns, and none for any other,
as for a plugin's record set.
"""

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, InvalidRegistryError, Origin, exit_code
from provsnap._core.licensing import UNVERIFIED, ReasonCode, Verdict
from provsnap._engine.tagging import (
    LICENSE_COLUMN,
    LICENSE_RULE_COLUMN,
    LICENSE_RULE_TYPE,
    LICENSE_TYPE,
    LicenseTagger,
)

REGISTRY = b"""\
version = "test-1"
share_alike_compatible = []

[licenses."CC0-1.0"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "not_required"

[record_sets."demo.items"]
columns = []

[record_sets."demo.keyed"]
columns = ["source"]

[rules.demo-items]
record_set = "demo.items"
match = {}
license = "CC0-1.0"
statement_url = "https://example.org/terms"
checked_on = 2026-11-28
"""


def _batch(*ids: str) -> pa.RecordBatch:
    return pa.record_batch(
        [pa.array(list(ids), pa.string()), pa.array(range(len(ids)), pa.int64())],
        names=["_id", "value"],
    )


def test_a_record_set_with_a_rule_gets_its_license() -> None:
    """Both columns follow the record's own, never null, and the counts add up."""
    tagger = LicenseTagger(REGISTRY)
    tagged = tagger.tag("demo.items", _batch("demo.item:a", "demo.item:b"))
    assert tagged.schema == pa.schema(
        [
            pa.field("_id", pa.string()),
            pa.field("value", pa.int64()),
            pa.field(LICENSE_COLUMN, LICENSE_TYPE, nullable=False),
            pa.field(LICENSE_RULE_COLUMN, LICENSE_RULE_TYPE, nullable=False),
        ]
    )
    assert tagged.column("_id").to_pylist() == ["demo.item:a", "demo.item:b"]
    assert tagged.column(LICENSE_COLUMN).to_pylist() == ["CC0-1.0", "CC0-1.0"]
    assert tagged.column(LICENSE_RULE_COLUMN).to_pylist() == [
        ["demo-items"],
        ["demo-items"],
    ]
    tagger.tag("demo.items", _batch("demo.item:c"))
    assert dict(tagger.counts("demo.items")) == {"CC0-1.0": 3}
    verdict = tagger.verdict()
    assert verdict.verdict is Verdict.OK
    assert verdict.reason_codes == ()


def test_a_record_set_with_no_rule_is_unverified() -> None:
    """As every plugin's record set is, with an empty list of rules."""
    tagger = LicenseTagger(REGISTRY)
    tagger.tag("demo.items", _batch("demo.item:a"))
    tagged = tagger.tag("plugin.things", _batch("plugin.thing:a", "plugin.thing:b"))
    assert tagged.column(LICENSE_COLUMN).to_pylist() == [UNVERIFIED, UNVERIFIED]
    assert tagged.column(LICENSE_RULE_COLUMN).to_pylist() == [[], []]
    assert tagged.column(LICENSE_RULE_COLUMN).null_count == 0
    assert dict(tagger.counts("plugin.things")) == {UNVERIFIED: 2}
    assert ReasonCode.UNVERIFIED in tagger.verdict().reason_codes


def test_an_empty_record_set_has_no_counts() -> None:
    """Its batch gains the columns, and its licensing counts are `{}`."""
    tagger = LicenseTagger(REGISTRY)
    tagged = tagger.tag("demo.items", _batch())
    assert tagged.num_rows == 0
    assert tagged.schema.names == ["_id", "value", LICENSE_COLUMN, LICENSE_RULE_COLUMN]
    assert dict(tagger.counts("demo.items")) == {}
    assert dict(tagger.counts("demo.never")) == {}
    assert tagger.verdict().reason_codes == ()


def test_an_assignment_is_made_once_for_each_record_set() -> None:
    """Every record of a record set has the one key `{}`."""
    tagger = LicenseTagger(REGISTRY)
    first = tagger.assignment("demo.items")
    assert (first.license, first.rules) == ("CC0-1.0", ("demo-items",))
    assert tagger.assignment("demo.items") is first


def test_a_key_column_for_a_run_s_record_set_is_a_defect() -> None:
    """No record of a run carries one, so the shipped registry is wrong: exit 1."""
    tagger = LicenseTagger(REGISTRY)
    message = (
        "the registry gives the record set demo.keyed key columns, which no"
        " record of a run carries"
    )
    with raises_exactly(InternalError, message):
        tagger.tag("demo.keyed", _batch("demo.keyed:a"))
    with raises_exactly(InternalError, message):
        tagger.assignment("demo.keyed")


def test_keyed_record_set_tags_each_row_by_key_columns() -> None:
    """When the batch carries the declared key columns, each row gets its license."""
    registry_bytes = (
        REGISTRY
        + b"""
[rules."demo.keyed.known"]
record_set = "demo.keyed"
match = { source = "alpha" }
license = "CC0-1.0"
statement_url = "https://example.org/alpha"
checked_on = 2026-11-29
"""
    )
    tagger = LicenseTagger(registry_bytes)
    batch = pa.record_batch(
        [
            pa.array(["demo.keyed:1", "demo.keyed:2", "demo.keyed:3"], pa.string()),
            pa.array(["alpha", "beta", None], pa.string()),
        ],
        names=["_id", "source"],
    )
    tagged = tagger.tag("demo.keyed", batch)
    assert tagged.column(LICENSE_COLUMN).to_pylist() == [
        "CC0-1.0",
        UNVERIFIED,
        UNVERIFIED,
    ]
    assert tagged.column(LICENSE_RULE_COLUMN).to_pylist() == [
        ["demo.keyed.known"],
        [],
        [],
    ]
    assert dict(tagger.counts("demo.keyed")) == {"CC0-1.0": 1, UNVERIFIED: 2}


@pytest.mark.parametrize(
    ("names", "held"),
    [
        (["_id", LICENSE_COLUMN], "_license"),
        ([LICENSE_RULE_COLUMN, "_id", LICENSE_COLUMN], "_license, _license_rule"),
    ],
)
def test_only_tagging_writes_the_two_columns(names: list[str], held: str) -> None:
    """A batch that already holds either is refused."""
    batch = pa.record_batch([pa.array(["x"], pa.string()) for _ in names], names=names)
    with raises_exactly(
        InternalError,
        f"a batch of the record set demo.items already holds {held}, which only"
        " the tagging step writes",
    ):
        LicenseTagger(REGISTRY).tag("demo.items", batch)


def test_a_batch_is_a_record_batch() -> None:
    """A table, or a record set's name that is not a string, is misuse."""
    tagger = LicenseTagger(REGISTRY)
    with raises_exactly(InternalError, "expected a pyarrow RecordBatch, not Table"):
        tagger.tag("demo.items", untyped(pa.table({"_id": ["x"]})))
    with raises_exactly(
        InternalError, "expected a record-set name as a string, not int"
    ):
        tagger.assignment(untyped(1))


def test_the_reference_names_the_bytes_loaded() -> None:
    """The lock records the registry's version and the digest of these bytes."""
    tagger = LicenseTagger(REGISTRY)
    assert tagger.reference.version == "test-1"
    assert tagger.reference.sha256 == digest(REGISTRY)
    assert tagger.registry.version == "test-1"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            b"\xff",
            (
                "the registry file is not UTF-8 text: the bytes are not well-formed"
                " UTF-8 at offset 0"
            ),
        ),
        (
            b'version = "1"\n',
            "the registry lacks licenses, record_sets, rules, share_alike_compatible",
        ),
    ],
)
def test_a_registry_that_fails_to_load_is_a_defect(data: bytes, message: str) -> None:
    """The registry ships with provsnap, so its error has provsnap's origin: exit 1."""
    caught: list[InvalidRegistryError] = []
    with raises_exactly(InvalidRegistryError, message):
        try:
            LicenseTagger(data)
        except InvalidRegistryError as error:
            caught.append(error)
            raise
    assert [error.origin for error in caught] == [Origin.DECLARATION]
    assert exit_code(caught[0], Origin.DECLARATION) == 1
