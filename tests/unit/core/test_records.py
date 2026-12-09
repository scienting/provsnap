# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the `_id`, the record object, and the record hash.

Covers "Record Hash", "Role Rules", and "Sequence Record Sets" in the lock
specification (`docs/spec/lock-v1.md`).
"""

import datetime as dt

import pytest
from exact_errors import raises_exactly

from provsnap._core.canonical import JsonValue, canonical_json, digest
from provsnap._core.errors import (
    ColumnMismatchError,
    EmptySequenceError,
    IntegerOutOfDomainError,
    InternalError,
    InvalidDateError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    InvalidSequenceCharacterError,
    InvalidUnicodeError,
    NullNotAllowedError,
    TypeMismatchError,
)
from provsnap._core.records import (
    check_record_id,
    record_id_component,
    record_object,
    record_sha256,
)
from provsnap._core.schema import parse_schema
from provsnap._core.sequences import sequence_sha256

DIGEST = "sha256:" + "ab" * 32

SCHEMA = parse_schema(
    {
        "fields": [
            {
                "name": "_id",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": "key",
            },
            {
                "name": "_public_on",
                "type": "date32",
                "nullable": True,
                "hashed": True,
                "role": "date.public",
                "basis": "release",
                "bound": "exact",
                "accession": True,
            },
            {
                "name": "_public_precision",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "entries",
                "type": "list<string>",
                "nullable": True,
                "hashed": True,
                "role": "ref",
                "ref_to": "rcsb.entries",
            },
            {
                "name": "entry",
                "type": "string",
                "nullable": True,
                "hashed": True,
                "role": "ref",
                "ref_to": "rcsb.entries",
            },
            {
                "name": "file",
                "type": "string",
                "nullable": True,
                "hashed": True,
                "role": "structure.file",
            },
            {
                "name": "note",
                "type": "string",
                "nullable": True,
                "hashed": False,
                "role": None,
            },
            {
                "name": "taxa",
                "type": "list<int>",
                "nullable": True,
                "hashed": True,
                "role": "taxon",
            },
            {
                "name": "taxon",
                "type": "int",
                "nullable": True,
                "hashed": True,
                "role": "taxon",
            },
        ]
    }
)

SEQUENCES = parse_schema(
    {
        "fields": [
            {
                "name": "_id",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": "key",
            },
            {
                "name": "_public_on",
                "type": "date32",
                "nullable": True,
                "hashed": True,
                "role": "date.public",
                "basis": "release",
                "bound": "exact",
                "accession": True,
            },
            {
                "name": "_public_precision",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "length",
                "type": "int",
                "nullable": False,
                "hashed": False,
                "role": None,
            },
            {
                "name": "molecule_type",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "sequence",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": "sequence.polymer",
            },
            {
                "name": "sequence_sha256",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": "sequence.digest",
                "digest_of": "sequence",
                "molecule_type_column": "molecule_type",
            },
            {
                "name": "taxon_ids",
                "type": "list<int>",
                "nullable": True,
                "hashed": True,
                "role": "taxon",
            },
        ]
    }
)


def _record(**changes: object) -> dict[str, object]:
    record: dict[str, object] = {
        "_id": "demo.item:1",
        "_public_on": 18899,
        "_public_precision": "day",
        "entries": ["pdb:pdb_00001abc", "pdb:pdb_00002def"],
        "entry": "pdb:pdb_00001abc",
        "file": DIGEST,
        "note": "unhashed",
        "taxa": [9606, 10090],
        "taxon": 9606,
    }
    record.update(changes)
    return record


def _sequence_record(**changes: object) -> dict[str, object]:
    record: dict[str, object] = {
        "_id": "pdb.entity:pdb_00001abc_1",
        "_public_on": None,
        "_public_precision": "unknown",
        "length": 5,
        "molecule_type": "protein",
        "sequence": "mqifv\n",
        "sequence_sha256": sequence_sha256("MQIFV"),
        "taxon_ids": None,
    }
    record.update(changes)
    return record


@pytest.mark.parametrize(
    "value",
    ["a:b", "pdb:pdb_00006oav", "demo.item:1", "a-b_c.d:!~", "a:" + "x" * 253, "0:a:b"],
)
def test_an_id_matches_the_grammar(value: str) -> None:
    """A prefix, the first colon, and printable ASCII with no space."""
    assert check_record_id(value) is value


@pytest.mark.parametrize(
    "value",
    [
        "10",
        "a:",
        ":b",
        "A:b",
        "-a:b",
        "a b:c",
        "a:b c",
        "a:\x7f",
        "a:caf\xe9",
        "a:b\n",
        "a:" + "x" * 254,
        "",
    ],
)
def test_an_id_outside_the_grammar_is_invalid(value: object) -> None:
    """No prefix, a space, a non-ASCII character, or 256 bytes all fail."""
    message = (
        f"{value!r} is not an _id: at most 255 ASCII characters, a prefix of"
        " a-z, 0-9, ., _, -, a colon, and printable characters with no space"
    )
    with raises_exactly(InvalidRecordIdError, message):
        check_record_id(value)


@pytest.mark.parametrize(
    ("value", "component"),
    [
        (1001, "1001"),
        (-5, "-5"),
        (0, "0"),
        ("CHEMBL203", "CHEMBL203"),
        ("AZaz09-._~", "AZaz09-._~"),
        ("a/b c:\xe9", "a%2Fb%20c%3A%C3%A9"),
        ("%", "%25"),
        ("\x00", "%00"),
    ],
)
def test_an_id_component_is_digits_or_percent_encoded_text(
    value: object, component: str
) -> None:
    """Bytes outside the unreserved set become %XX, in uppercase hex."""
    assert record_id_component(value) == component


def test_an_id_component_is_never_empty() -> None:
    """The empty string is no component."""
    with raises_exactly(InvalidRecordIdError, "an _id component is empty"):
        record_id_component("")


def test_an_id_component_is_checked_by_its_kind() -> None:
    """Integers keep their domain, text its scalar values, and nothing else fits."""
    message = "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1"
    with raises_exactly(IntegerOutOfDomainError, message):
        record_id_component(2**53)
    with raises_exactly(
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ):
        record_id_component("\ud800")
    with raises_exactly(TypeMismatchError, "expected an integer or a string, not bool"):
        record_id_component(True)  # noqa: FBT003 - the value under test
    with raises_exactly(
        TypeMismatchError, "expected an integer or a string, not float"
    ):
        record_id_component(1.0)


def test_the_record_object_holds_the_hashed_columns() -> None:
    """Unhashed and reserved columns are left out; hashed nulls stay."""
    record = _record(entry=None, _source="demo", _license="CC0-1.0", _release=None)
    expected: dict[str, JsonValue] = {
        "_id": "demo.item:1",
        "_public_on": "2021-09-29",
        "_public_precision": "day",
        "entries": ["pdb:pdb_00001abc", "pdb:pdb_00002def"],
        "entry": None,
        "file": DIGEST,
        "taxa": [9606, 10090],
        "taxon": 9606,
    }
    assert record_object(SCHEMA, record) == expected
    assert record_sha256(SCHEMA, record) == digest(canonical_json(expected))


def test_the_record_hash_ignores_unhashed_and_reserved_values() -> None:
    """Changing them leaves the hash alone, and the key order never matters."""
    base = record_sha256(SCHEMA, _record())
    assert record_sha256(SCHEMA, _record(note=None, _license="MIT")) == base
    assert record_sha256(SCHEMA, dict(reversed(_record().items()))) == base
    assert record_sha256(SCHEMA, _record(_public_on=dt.date(2021, 9, 29))) == base
    assert record_sha256(SCHEMA, _record(entry="pdb:pdb_00002def")) != base


def test_an_id_is_a_string_and_never_null() -> None:
    """As in a record: null and a number fail before the grammar."""
    with raises_exactly(NullNotAllowedError, "an _id is never null"):
        check_record_id(None)
    with raises_exactly(TypeMismatchError, "expected a string as an _id, not int"):
        check_record_id(1)


def test_a_record_is_a_mapping() -> None:
    """A list of values is a defect in the caller."""
    message = "expected a mapping from column names to values, not list"
    with raises_exactly(InternalError, message):
        record_object(SCHEMA, [("_id", "a:b")])  # ty: ignore[invalid-argument-type]


def test_a_record_has_every_described_column_and_nothing_else() -> None:
    """Absent and undescribed columns are both named."""
    record = _record()
    del record["note"]
    del record["entry"]
    message = (
        "the record lacks the described columns ['entry', 'note'] and has the"
        " undescribed columns []"
    )
    with raises_exactly(ColumnMismatchError, message):
        record_object(SCHEMA, record)
    message = (
        "the record lacks the described columns [] and has the undescribed"
        " columns ['surprise', 1]"
    )
    with raises_exactly(ColumnMismatchError, message):
        record_object(SCHEMA, {**_record(), "surprise": 1, 1: 2})  # ty: ignore[invalid-argument-type]


def test_every_described_value_is_checked() -> None:
    """Unhashed columns keep the value domain, and nulls their rules."""
    with raises_exactly(TypeMismatchError, "expected a string, not int"):
        record_object(SCHEMA, _record(note=1))
    with raises_exactly(
        NullNotAllowedError, "a null in a non-nullable column of type string"
    ):
        record_object(SCHEMA, _record(_id=None))


@pytest.mark.parametrize(
    ("day", "precision"),
    [
        (dt.date(2021, 9, 29), "day"),
        (dt.date(2021, 9, 1), "month"),
        (dt.date(2021, 1, 1), "year"),
        (dt.date(2021, 1, 1), "month"),
        (dt.date(2021, 1, 1), "day"),
        (None, "unknown"),
    ],
)
def test_the_public_date_agrees_with_its_precision(
    day: dt.date | None, precision: str
) -> None:
    """The precision agrees with the public date, by the precision table."""
    record_object(SCHEMA, _record(_public_on=day, _public_precision=precision))


@pytest.mark.parametrize(
    ("day", "precision", "message"),
    [
        (None, "week", "'week' is not a precision: day, month, year, or unknown"),
        (None, "Day", "'Day' is not a precision: day, month, year, or unknown"),
        (None, "day", "_public_on is null exactly when _public_precision is unknown"),
        (
            dt.date(2021, 1, 1),
            "unknown",
            "_public_on is null exactly when _public_precision is unknown",
        ),
        (
            dt.date(2021, 9, 2),
            "month",
            "a month-precision date is the first of its month, not 2021-09-02",
        ),
        (
            dt.date(2021, 3, 1),
            "year",
            "a year-precision date is January 1, not 2021-03-01",
        ),
        (
            dt.date(2021, 1, 2),
            "year",
            "a year-precision date is January 1, not 2021-01-02",
        ),
    ],
)
def test_a_public_date_that_disagrees_is_invalid(
    day: dt.date | None, precision: str, message: str
) -> None:
    """A breach of either part of the precision rule is a date error."""
    with raises_exactly(InvalidDateError, message):
        record_object(SCHEMA, _record(_public_on=day, _public_precision=precision))


@pytest.mark.parametrize(
    ("column", "value", "shown"),
    [
        ("_id", "10", "'10'"),
        ("entry", "pdb_00001abc", "'pdb_00001abc'"),
        ("entries", ["pdb:pdb_00001abc", "bad id"], "'bad id'"),
    ],
)
def test_key_and_ref_values_are_ids(column: str, value: object, shown: str) -> None:
    """Each value, and each element of a ref list."""
    message = (
        f"{shown} is not an _id: at most 255 ASCII characters, a prefix of"
        " a-z, 0-9, ., _, -, a colon, and printable characters with no space"
    )
    with raises_exactly(InvalidRecordIdError, message):
        record_object(SCHEMA, _record(**{column: value}))


def test_null_and_empty_refs_are_allowed() -> None:
    """A nullable ref may be null, and a ref list may be empty."""
    record_object(SCHEMA, _record(entry=None, entries=None))
    record_object(SCHEMA, _record(entries=[]))


def test_a_structure_file_is_a_digest_string() -> None:
    """For a non-null value."""
    record_object(SCHEMA, _record(file=None))
    with raises_exactly(InvalidRecordValueError, "file: 'abc' is not a digest string"):
        record_object(SCHEMA, _record(file="abc"))
    upper = DIGEST.upper()
    with raises_exactly(
        InvalidRecordValueError, f"file: {upper!r} is not a digest string"
    ):
        record_object(SCHEMA, _record(file=upper))


@pytest.mark.parametrize("taxa", [[1], [], [1, 2, 3], None])
def test_a_sorted_list_of_taxa_is_allowed(taxa: list[int] | None) -> None:
    """A sorted list without repeats passes, and so does null."""
    record_object(SCHEMA, _record(taxa=taxa))


@pytest.mark.parametrize("taxa", [[10090, 9606], [1, 1], [1, 3, 2]])
def test_a_list_of_taxa_must_be_sorted_without_repeats(taxa: list[int]) -> None:
    """A taxon list is sorted in ascending order and has no repeats."""
    message = f"taxa: {taxa} is not sorted in ascending order without repeats"
    with raises_exactly(InvalidRecordValueError, message):
        record_object(SCHEMA, _record(taxa=taxa))


def test_a_sequence_record_hashes_its_sequence_as_received() -> None:
    """The sequence column keeps its text; the digest is of the letters."""
    obj = record_object(SEQUENCES, _sequence_record())
    assert obj["sequence"] == "mqifv\n"
    assert "length" not in obj


@pytest.mark.parametrize(
    "molecule_type", ["protein", "dna", "rna", "na_hybrid", "other"]
)
def test_each_molecule_type_is_allowed(molecule_type: str) -> None:
    """The closed list of molecule types."""
    record_object(SEQUENCES, _sequence_record(molecule_type=molecule_type))


def test_an_unknown_molecule_type_is_invalid() -> None:
    """A molecule type outside the closed list is invalid."""
    message = (
        "molecule_type: 'peptide' is not a molecule type: protein, dna, rna,"
        " na_hybrid, other"
    )
    with raises_exactly(InvalidRecordValueError, message):
        record_object(SEQUENCES, _sequence_record(molecule_type="peptide"))


def test_the_digest_must_be_that_of_the_sequence() -> None:
    """A digest column holds the sequence digest of its `digest_of` column."""
    wrong = sequence_sha256("MQIFVK")
    message = f"sequence_sha256: {wrong} is not the sequence digest of sequence"
    with raises_exactly(InvalidRecordValueError, message):
        record_object(SEQUENCES, _sequence_record(sequence_sha256=wrong))


@pytest.mark.parametrize("length", [4, 6, 0])
def test_the_length_is_the_number_of_letters(length: int) -> None:
    """Whitespace is not counted."""
    message = f"length: {length} is not the number of letters of the sequence, 5"
    with raises_exactly(InvalidRecordValueError, message):
        record_object(SEQUENCES, _sequence_record(length=length))


def test_a_sequence_that_the_digest_rejects_keeps_its_code() -> None:
    """The record fails with the sequence's own error."""
    with raises_exactly(
        InvalidSequenceCharacterError,
        "the sequence holds the byte 0x28, which is neither an ASCII letter nor"
        " ASCII whitespace",
    ):
        record_object(SEQUENCES, _sequence_record(sequence="MK(MSE)V"))
    with raises_exactly(EmptySequenceError, "the sequence holds no letter"):
        record_object(SEQUENCES, _sequence_record(sequence=" "))


def test_a_sequence_record_is_checked_in_every_rule() -> None:
    """The taxa of a sequence record are a sorted set too."""
    record: dict[str, object] = _sequence_record(taxon_ids=[2, 1])
    message = "taxon_ids: [2, 1] is not sorted in ascending order without repeats"
    with raises_exactly(InvalidRecordValueError, message):
        record_object(SEQUENCES, record)
    value: JsonValue = record_object(SEQUENCES, _sequence_record(taxon_ids=[1, 2]))
    assert isinstance(value, dict)
    assert value["taxon_ids"] == [1, 2]
