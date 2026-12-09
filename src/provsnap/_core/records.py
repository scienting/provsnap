# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `_id`, the record object, and the record hash.

Implements "The `_id`", "The Record Object and the Record Hash", "Nulls", and
"Columns Outside the Hash" in the lock specification (`docs/spec/lock-v1.md`).
It also checks the rules of "Role Rules" and "Sequence Record Sets" in the lock
specification that bind the values of a record:

- `_public_precision` agrees with `_public_on`, by the table that
  `provsnap._core.dates` follows, from "Precision and Intervals" in the lock
  specification.
- Each value of a `key` or `ref` column, and each element of a `ref` list, is
  an `_id`.
- A structure file is a digest string.
- A sequence digest is the digest of its sequence, and the molecule type is
  one of the five.
- `length` counts the letters of the sequence.
- A list of taxon IDs is sorted without repeats.

ADR 0020, What a Record's Hash Covers, and the `_id` Rules, gives the reasons,
and ADR 0022, The Sequence Digest and Its Alphabet, those for sequences.

A record is a mapping from column names to typed values, as
`provsnap._core.values` defines them. It has a value, possibly null, for every
column of its schema description, and it may also hold the six reserved
columns that no description holds; their values are ignored.
"""

import re
from collections.abc import Mapping

from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    check_integer,
    check_string,
    digest,
    is_digest_string,
    misuse,
    type_mismatch,
)
from provsnap._core.dates import public_interval
from provsnap._core.errors import (
    ColumnMismatchError,
    InvalidRecordIdError,
    InvalidRecordValueError,
    NullNotAllowedError,
)
from provsnap._core.schema import UNDESCRIBED_RESERVED_COLUMNS, Schema
from provsnap._core.sequences import MOLECULE_TYPES, canonical_sequence
from provsnap._core.values import canonical_value

RECORD_ID = re.compile(r"[a-z0-9][a-z0-9._-]*:[\x21-\x7e]+", re.ASCII)
"""The grammar of an `_id`: a prefix, a colon, a local part."""

MAX_RECORD_ID_LENGTH = 255
"""The most bytes an `_id` may have."""

_UNRESERVED = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


def check_record_id(value: object) -> str:
    r"""Check an `_id` against its grammar.

    Args:
        value: The `_id`: ASCII, 1 to 255 bytes, matching
            `^[a-z0-9][a-z0-9._-]*:[\x21-\x7e]+$`.

    Returns:
        `value`, unchanged.

    Raises:
        NullNotAllowedError: If `value` is null: an `_id` never is.
        TypeMismatchError: If it is not a string.
        InvalidRecordIdError: If it is a string not of that form.
    """
    if value is None:
        msg = "an _id is never null"
        raise NullNotAllowedError(msg)
    if type(value) is not str:
        raise type_mismatch(value, "a string as an _id")
    if len(value) > MAX_RECORD_ID_LENGTH or RECORD_ID.fullmatch(value) is None:
        msg = (
            f"{value!r} is not an _id: at most 255 ASCII characters, a prefix of"
            " a-z, 0-9, ., _, -, a colon, and printable characters with no space"
        )
        raise InvalidRecordIdError(msg)
    return value


def record_id_component(value: object) -> str:
    """Write one component of an `_id` template.

    An integer is written as its decimal digits. Text is percent-encoded: each
    byte of its UTF-8 form that is not `A-Z`, `a-z`, `0-9`, `-`,
    `.`, `_`, or `~` becomes `%` and two uppercase hexadecimal digits.

    Args:
        value: An `int` or a `str`.

    Returns:
        The component.

    Raises:
        TypeMismatchError: If `value` is neither an `int` nor a `str`.
        IntegerOutOfDomainError: If an integer lies outside the domain.
        InvalidRecordIdError: If the text is empty.
        InvalidUnicodeError: If the text holds a surrogate.

    Examples:
        >>> record_id_component("a/b c")
        'a%2Fb%20c'
    """
    if type(value) is int:
        return str(check_integer(value))
    if type(value) is not str:
        raise type_mismatch(value, "an integer or a string")
    if not value:
        msg = "an _id component is empty"
        raise InvalidRecordIdError(msg)
    return "".join(
        chr(byte) if byte in _UNRESERVED else f"%{byte:02X}"
        for byte in check_string(value).encode()
    )


def record_object(schema: Schema, record: Mapping[str, object]) -> dict[str, JsonValue]:
    """Check a record and return its record object.

    Every described column, hashed or not, is checked and mapped by its
    declared type. The record object holds one member for each hashed column,
    null values included.

    Args:
        schema: The record set's schema, from `parse_schema`.
        record: The record: column names mapped to typed values.

    Returns:
        The record object, as a JSON object.

    Raises:
        InternalError: If `record` is not a mapping.
        TypeMismatchError: If a value does not fit its column's type.
        ColumnMismatchError: If a described column is absent, or a column is
            neither described nor reserved.
        NullNotAllowedError: If a non-nullable column, or a list, holds null.
        IntegerOutOfDomainError: If an integer lies outside the domain.
        FloatNotFiniteError: If a `float64` is NaN or an infinity.
        InvalidUnicodeError: If a string holds a surrogate.
        DateOutOfRangeError: If a `date32` lies outside its range.
        InvalidDateError: If `_public_precision` is not a precision, or
            disagrees with `_public_on`.
        InvalidRecordIdError: If a `key` or `ref` value is not an `_id`.
        InvalidRecordValueError: If a `structure.file` value is not a
            digest string, or a `taxon` list is not sorted without repeats.
            It is also raised if a sequence record's digest is not the digest
            of its sequence, its molecule type is not one of the five, or its
            `length` is not the number of its letters.
        InvalidSequenceCharacterError: If the sequence of a sequence record
            holds an invalid byte.
        EmptySequenceError: If the sequence of a sequence record holds no
            letter.
    """
    _check_columns(schema, record)
    values = {
        field.name: canonical_value(
            field.type_name, record[field.name], nullable=field.nullable
        )
        for field in schema.fields
    }
    # _public_precision must agree with _public_on. Both values have passed
    # the value mapping, so `_public_on` is null or a `date32` value.
    public_interval(record["_public_on"], values["_public_precision"])
    for field in schema.fields:
        if field.role in {"key", "ref"}:
            _check_record_ids(values[field.name])
        elif field.role == "structure.file":
            _check_structure_file(field.name, values[field.name])
        elif field.role == "taxon":
            _check_taxon_ids(field.name, values[field.name])
    if any(field.role == "sequence.digest" for field in schema.fields):
        _check_sequence_columns(values)
    return {field.name: values[field.name] for field in schema.fields if field.hashed}


def record_sha256(schema: Schema, record: Mapping[str, object]) -> str:
    """Return the record hash, `_record_sha256`.

    The hash depends on the record alone: not on the record set's name, the
    schema hash, the source, the release, or the fetch path.

    Args:
        schema: The record set's schema, from `parse_schema`.
        record: The record: column names mapped to typed values.

    Returns:
        `digest(JCS(record object))`.

    Raises:
        ProvsnapError: Each error that `record_object` raises.
    """
    return digest(canonical_json(record_object(schema, record)))


def _check_columns(schema: Schema, record: Mapping[str, object]) -> None:
    # Every described column is present, and every other column is one of the
    # six reserved columns that no description holds.
    if not isinstance(record, Mapping):
        raise misuse(record, "a mapping from column names to values")
    described = {field.name for field in schema.fields}
    present = set(record)
    absent = described - present
    extra = present - described - UNDESCRIBED_RESERVED_COLUMNS
    if absent or extra:
        msg = (
            f"the record lacks the described columns {sorted(absent)} and has"
            f" the undescribed columns {sorted(extra, key=repr)}"
        )
        raise ColumnMismatchError(msg)


def _check_record_ids(value: JsonValue) -> None:
    # Each value of a key or ref column, and each element of a ref list, is an
    # _id.
    for item in value if type(value) is list else [value]:
        if item is not None:
            check_record_id(item)


def _check_structure_file(name: str, value: JsonValue) -> None:
    # A structure file is pinned by its `content_sha256`.
    if value is not None and not is_digest_string(value):
        msg = f"{name}: {value!r} is not a digest string"
        raise InvalidRecordValueError(msg)


def _check_taxon_ids(name: str, value: JsonValue) -> None:
    # A list of taxon IDs is a set, sorted with no repeats. The value mapping
    # has already checked that each element is an int.
    if type(value) is not list:
        return
    ids = [item for item in value if type(item) is int]
    if ids != sorted(set(ids)):
        msg = f"{name}: {value} is not sorted in ascending order without repeats"
        raise InvalidRecordValueError(msg)


def _check_sequence_columns(values: Mapping[str, JsonValue]) -> None:
    # The molecule type, the sequence digest, and the length, over the core
    # columns of a sequence record set. Those columns are not nullable, so every
    # record has a sequence, a digest, a length, and a molecule type.
    molecule_type = values["molecule_type"]
    if molecule_type not in MOLECULE_TYPES:
        msg = (
            f"molecule_type: {molecule_type!r} is not a molecule type:"
            f" {', '.join(MOLECULE_TYPES)}"
        )
        raise InvalidRecordValueError(msg)
    letters = canonical_sequence(values["sequence"])
    stored = values["sequence_sha256"]
    if stored != digest(letters):
        msg = f"sequence_sha256: {stored} is not the sequence digest of sequence"
        raise InvalidRecordValueError(msg)
    if values["length"] != len(letters):
        msg = (
            f"length: {values['length']} is not the number of letters of the"
            f" sequence, {len(letters)}"
        )
        raise InvalidRecordValueError(msg)
