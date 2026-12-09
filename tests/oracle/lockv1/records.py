# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Schema descriptions, record hashes, and sequence digests.

This module implements "Record Hash", "The Sequence Digest", and
"Schema Description and the `schema_sha256` Digest" in the lock specification
(`docs/spec/lock-v1.md`). It also checks a line of "The Record Carrier", a
record's date by "Precision and Intervals", and a query record, and the source
filter that a record passes, by "Options of the Built-in Sources" in the lock
specification. ADR 0020, ADR 0021, and ADR 0022 record the reasons, and ADR
0059 those for the source filter.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import cast

from .canonical import DIGEST, MAX_INTEGER, check_text, digest, jcs, show_integer
from .errors import fail
from .values import TYPE_NAMES, convert, map_value

RECORD_SET_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}")
"""The pattern of a record set's name."""

DESCRIBED_RESERVED = ("_id", "_public_on", "_public_precision")
"""The reserved columns that every description holds."""

UNDESCRIBED_RESERVED = frozenset(
    {
        "_source",
        "_release",
        "_artifact",
        "_license",
        "_license_rule",
        "_record_sha256",
    }
)
"""The six reserved columns outside every description."""

MOLECULE_TYPES = frozenset({"protein", "dna", "rna", "na_hybrid", "other"})
"""The five molecule types."""

ID_PREFIX = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
"""The pattern of an `id_prefix`, shared by a recipe's name."""

LICENSE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,127}")
"""The pattern of a license ID."""

_COLUMN_NAME = re.compile(r"[a-z_][a-z0-9_]{0,63}")
_ID = re.compile(r"[a-z0-9][a-z0-9._-]*:[\x21-\x7e]+")
_BASE_MEMBERS = frozenset({"name", "type", "nullable", "hashed", "role"})
_ROLES: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    # Each role's additional members and allowed types.
    "key": (frozenset(), frozenset({"string"})),
    "ref": (frozenset({"ref_to"}), frozenset({"string", "list<string>"})),
    "molecule.smiles": (frozenset(), frozenset({"string"})),
    "molecule.inchi": (frozenset(), frozenset({"string"})),
    "molecule.inchikey": (frozenset(), frozenset({"string"})),
    "sequence.protein": (frozenset(), frozenset({"string"})),
    "sequence.nucleotide": (frozenset(), frozenset({"string"})),
    "sequence.polymer": (frozenset(), frozenset({"string"})),
    "sequence.digest": (
        frozenset({"digest_of", "molecule_type_column"}),
        frozenset({"string"}),
    ),
    "structure.file": (frozenset(), frozenset({"string"})),
    "date.public": (frozenset({"basis", "bound", "accession"}), frozenset({"date32"})),
    "date.deposited": (frozenset({"basis", "bound"}), frozenset({"date32"})),
    "date.modified": (frozenset({"basis", "bound"}), frozenset({"date32"})),
    "property": (
        frozenset({"unit", "method"}),
        frozenset({"int", "float64", "string"}),
    ),
    "taxon": (frozenset(), frozenset({"int", "list<int>"})),
}
_SEQUENCE_ROLES = frozenset(
    {"sequence.protein", "sequence.nucleotide", "sequence.polymer"}
)
_SEQUENCE_CORE: dict[str, tuple[tuple[str, bool, bool], frozenset[str | None]]] = {
    # The core columns of a sequence record set: type, nullable, hashed, and
    # the roles allowed.
    "sequence": (("string", False, True), _SEQUENCE_ROLES),
    "sequence_sha256": (("string", False, True), frozenset({"sequence.digest"})),
    "length": (("int", False, False), frozenset({None})),
    "molecule_type": (("string", False, True), frozenset({None})),
    "taxon_ids": (("list<int>", True, True), frozenset({"taxon"})),
}
_UNRESERVED = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


@dataclass(frozen=True, slots=True)
class Field:
    """One validated field of a schema description.

    Attributes:
        name: The column name.
        type_name: One of the ten type names.
        nullable: Whether the column may hold a null.
        hashed: Whether the column enters the record hash.
        role: The role, or `None`.
        attributes: The members that the role adds.
    """

    name: str
    type_name: str
    nullable: bool
    hashed: bool
    role: str | None
    attributes: dict[str, object]


@dataclass(frozen=True, slots=True)
class Schema:
    """A validated schema description.

    Attributes:
        fields: Every field, by name, in byte order of the names.
        canonical: The canonical description, with `fields` sorted by name.
    """

    fields: dict[str, Field]
    canonical: dict[str, object]

    @property
    def sha256(self) -> str:
        """The schema hash, `digest(JCS(canonical description))`."""
        return digest(jcs(self.canonical))


def check_schema(description: object) -> Schema:
    """Validate a schema description.

    Args:
        description: The parsed description, `{"fields": [...]}`, or
            `None` when the record set has none.

    Returns:
        The validated schema.

    Raises:
        LockV1Error: `schema.missing` for `None`, and `schema.invalid_field` for
            a field with an unknown type or role, the wrong members, or an invalid
            attribute. Also, `schema.invalid_name` for a name that breaks its
            grammar or is reserved; `schema.duplicate_name` for a name that occurs
            twice; and `schema.role_rule` for a description that breaks a role
            rule.
    """
    if description is None:
        fail("schema.missing", "a record set without a description cannot be verified")
    if not isinstance(description, dict) or set(description) != {"fields"}:
        fail("schema.invalid_field", "a description has exactly one member, fields")
    given = description["fields"]
    if not isinstance(given, list):
        fail("schema.invalid_field", "fields is an array")
    fields: dict[str, Field] = {}
    for member in given:
        field = _check_field(member)
        if field.name in fields:
            fail("schema.duplicate_name", field.name)
        fields[field.name] = field
    ordered = sorted(fields, key=lambda name: name.encode())
    _check_role_rules(fields)
    canonical = {"fields": [_field_object(given, name) for name in ordered]}
    return Schema({name: fields[name] for name in ordered}, canonical)


def _field_object(given: list[object], name: str) -> object:
    """Find the field object that a name describes."""
    return next(f for f in given if isinstance(f, dict) and f.get("name") == name)


def _check_field(field: object) -> Field:
    """Check one field object's members and values."""
    if not isinstance(field, dict) or not field.keys() >= _BASE_MEMBERS:
        fail("schema.invalid_field", "a field has name, type, nullable, hashed, role")
    name, role = field["name"], field["role"]
    if role is not None and (not isinstance(role, str) or role not in _ROLES):
        fail("schema.invalid_field", f"{name}: unknown role {role!r}")
    extra = _ROLES[role][0] if role is not None else frozenset()
    if field.keys() != _BASE_MEMBERS | extra:
        fail("schema.invalid_field", f"{name}: wrong attribute set for role {role}")
    if not isinstance(name, str) or not _COLUMN_NAME.fullmatch(name):
        fail("schema.invalid_name", repr(name))
    if name.startswith("_") and name not in DESCRIBED_RESERVED:
        fail("schema.invalid_name", f"{name}: names that start with '_' are reserved")
    type_name, nullable, hashed = field["type"], field["nullable"], field["hashed"]
    if not isinstance(type_name, str) or type_name not in TYPE_NAMES:
        fail("schema.invalid_field", f"{name}: unknown type {type_name!r}")
    if not isinstance(nullable, bool) or not isinstance(hashed, bool):
        fail("schema.invalid_field", f"{name}: nullable and hashed are booleans")
    attributes = {key: field[key] for key in extra}
    for key, value in attributes.items():
        if not _attribute_ok(key, value):
            fail("schema.invalid_field", f"{name}: invalid {key} {value!r}")
    return Field(name, type_name, nullable, hashed, role, attributes)


def _attribute_ok(key: str, value: object) -> bool:
    """Check a role attribute's value."""
    if key == "accession":
        return isinstance(value, bool)
    if key == "bound":
        return isinstance(value, str) and value in {"exact", "lower_bound"}
    if key == "ref_to":
        return isinstance(value, str) and RECORD_SET_NAME.fullmatch(value) is not None
    if key in {"digest_of", "molecule_type_column"}:
        # A pointer must be a string; one that names no fitting column, the
        # empty string included, breaks a role rule instead.
        return isinstance(value, str)
    # The remaining attributes are unit, method, and basis.
    return isinstance(value, str) and value != ""


def _check_role_rules(fields: dict[str, Field]) -> None:
    """Check the role rules that bind a description."""
    for role, name, spec in (
        ("key", "_id", ("string", False, True)),
        ("date.public", "_public_on", ("date32", True, True)),
    ):
        holders = [field for field in fields.values() if field.role == role]
        if [field.name for field in holders] != [name] or _spec(holders[0]) != spec:
            fail("schema.role_rule", f"exactly one {role} field, named {name}: {spec}")
    precision = fields.get("_public_precision")
    if precision is None or precision.role is not None:
        fail("schema.role_rule", "_public_precision is required, with no role")
    if _spec(precision) != ("string", False, True):
        fail("schema.role_rule", "_public_precision: string, not nullable, hashed")
    for field in fields.values():
        if field.role is not None and field.type_name not in _ROLES[field.role][1]:
            fail("schema.role_rule", f"{field.name}: type not allowed for its role")
        if field.role == "sequence.digest":
            target = fields.get(str(field.attributes["digest_of"]))
            if target is None or target.role not in _SEQUENCE_ROLES:
                fail("schema.role_rule", f"{field.name}: digest_of names no sequence")
            kind = fields.get(str(field.attributes["molecule_type_column"]))
            if kind is None or _spec(kind) != ("string", False, True):
                fail("schema.role_rule", f"{field.name}: bad molecule_type_column")
    if any(field.role == "sequence.digest" for field in fields.values()):
        _check_sequence_core(fields)


def _check_sequence_core(fields: dict[str, Field]) -> None:
    """Check the core columns of a sequence record set."""
    digests = [f.name for f in fields.values() if f.role == "sequence.digest"]
    if digests != ["sequence_sha256"]:
        fail("schema.role_rule", "exactly one sequence.digest field, sequence_sha256")
    pointers = fields["sequence_sha256"].attributes
    if pointers != {"digest_of": "sequence", "molecule_type_column": "molecule_type"}:
        fail("schema.role_rule", "sequence_sha256 points at sequence and molecule_type")
    for name, (spec, roles) in _SEQUENCE_CORE.items():
        field = fields.get(name)
        if field is None or _spec(field) != spec or field.role not in roles:
            fail(
                "schema.role_rule",
                f"{name}: not the core column of a sequence record set",
            )


def _spec(field: Field) -> tuple[str, bool, bool]:
    """A field's type, nullability, and hashing."""
    return field.type_name, field.nullable, field.hashed


def check_id(value: object) -> str:
    """Check an `_id` against its grammar.

    Args:
        value: The candidate `_id`.

    Returns:
        The `_id`.

    Raises:
        LockV1Error: `record.invalid_id` for a value that breaks the grammar.
    """
    if not isinstance(value, str) or len(value) > 255 or not _ID.fullmatch(value):
        fail("record.invalid_id", repr(value))
    return value


def record_object(schema: Schema, record: object) -> dict[str, object]:
    """Check a record and build its record object.

    Args:
        schema: The record set's validated schema.
        record: One record in the JSON carrier, all of its columns included.

    Returns:
        The record object: one member per hashed column, nulls included.

    Raises:
        LockV1Error: `record.column_mismatch` for a missing or unknown column,
            and the codes of `convert` and `map_value` for a value outside its
            column's domain. Also, `date.invalid` for a public date and precision
            that disagree, and `record.invalid_id`, `record.invalid_value`, or a
            code of `sequence_bytes` for a value that breaks a rule of its
            column's role.
    """
    if not isinstance(record, dict):
        fail("record.column_mismatch", "a record is an object")
    absent = sorted(schema.fields.keys() - record.keys())
    extra = sorted(record.keys() - schema.fields.keys() - UNDESCRIBED_RESERVED)
    if absent or extra:
        fail("record.column_mismatch", f"extra={extra} absent={absent}")
    values = {
        name: map_value(
            field.type_name,
            convert(field.type_name, record[name]),
            nullable=field.nullable,
        )
        for name, field in schema.fields.items()
    }
    check_precision(values["_public_on"], values["_public_precision"])
    for field in schema.fields.values():
        _check_role_value(field, values)
    return {name: values[name] for name, field in schema.fields.items() if field.hashed}


def carrier_record(schema: Schema, record: object) -> dict[str, object]:
    """Check a carrier object's members, then build its record object.

    Unlike `record_object` alone, the carrier requires `_license` and holds
    one license ID in it.

    Args:
        schema: The record set's validated schema.
        record: One parsed carrier line.

    Returns:
        The record object.

    Raises:
        LockV1Error: `record.column_mismatch` for a missing or unknown member,
            `_license` included; `record.invalid_value` for a `_license` that is
            not one license ID; and every code of `record_object`.
    """
    if not isinstance(record, dict):
        fail("record.column_mismatch", "a carrier line holds one object")
    required = schema.fields.keys() | {"_license"}
    if not required <= record.keys() <= required | UNDESCRIBED_RESERVED:
        fail(
            "record.column_mismatch", "a line holds the described columns and _license"
        )
    license_id = record["_license"]
    if type(license_id) is not str or not LICENSE_ID.fullmatch(license_id):
        fail("record.invalid_value", f"_license: {license_id!r} is not a license ID")
    return record_object(schema, record)


def record_sha256(schema: Schema, record: object) -> str:
    """Compute a record hash, `digest(JCS(record object))`.

    Args:
        schema: The record set's validated schema.
        record: One record in the JSON carrier.

    Returns:
        The record hash as a digest string.

    Raises:
        LockV1Error: `record.column_mismatch` for a missing or unknown column,
            and the codes of `convert` and `map_value` for a value outside its
            column's domain. Also, `date.invalid` for a public date and precision
            that disagree, and `record.invalid_id`, `record.invalid_value`, or a
            code of `sequence_bytes` for a value that breaks a rule of its
            column's role.
    """
    return digest(jcs(record_object(schema, record)))


def check_precision(public_on: object, precision: object) -> None:
    """Check that a record's date and precision agree.

    Args:
        public_on: The mapped `_public_on`: a date string or `None`.
        precision: The mapped `_public_precision`.

    Raises:
        LockV1Error: `date.invalid` for an unknown precision, or a date that disagrees
            with it.
    """
    if precision not in {"day", "month", "year", "unknown"}:
        fail("date.invalid", f"precision {precision!r}")
    if (public_on is None) != (precision == "unknown"):
        fail("date.invalid", "_public_on is null exactly when the precision is unknown")
    if precision == "month" and str(public_on)[8:] != "01":
        fail("date.invalid", "a month-precision date is the first day of the month")
    if precision == "year" and str(public_on)[5:] != "01-01":
        fail("date.invalid", "a year-precision date is January 1")


def _check_role_value(field: Field, values: dict[str, object]) -> None:
    """Check one column's value against the rules of its role."""
    value = values[field.name]
    unsorted = isinstance(value, list) and any(a >= b for a, b in pairwise(value))
    if field.role == "taxon" and unsorted:
        fail("record.invalid_value", f"{field.name}: not sorted, or not unique")
    if field.role in {"key", "ref"} and value is not None:
        for item in value if isinstance(value, list) else [value]:
            check_id(item)
    if field.role == "structure.file" and not (value is None or _is_digest(value)):
        fail("record.invalid_value", f"{field.name}: not a digest string")
    if field.role == "sequence.digest":
        if values[str(field.attributes["molecule_type_column"])] not in MOLECULE_TYPES:
            fail("record.invalid_value", f"{field.name}: unknown molecule type")
        sequence = values[str(field.attributes["digest_of"])]
        if value is not None:
            if not isinstance(sequence, str):
                fail("record.invalid_value", f"{field.name}: the sequence is null")
            if sequence_sha256(sequence) != value:
                fail(
                    "record.invalid_value",
                    f"{field.name}: not the digest of the sequence",
                )
            if values["length"] != len(sequence_bytes(sequence)):
                fail("record.invalid_value", "length: not the number of letters")


def _is_digest(value: object) -> bool:
    """Tell whether a value is a digest string."""
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def sequence_bytes(sequence: str) -> bytes:
    """Reduce a residue string to the bytes its digest covers.

    Args:
        sequence: The residue string.

    Returns:
        The ASCII uppercase letters that remain once ASCII whitespace is removed.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for a surrogate code point,
            `sequence.invalid_character` for a byte that is neither an ASCII letter
            nor ASCII whitespace, and `sequence.empty` for a sequence with no letter.
    """
    out = bytearray()
    for byte in check_text(sequence).encode("utf-8"):
        if byte in b" \t\n\r\f\v":
            continue
        letter = byte - 0x20 if 0x61 <= byte <= 0x7A else byte
        if not 0x41 <= letter <= 0x5A:
            fail("sequence.invalid_character", f"byte 0x{byte:02x}")
        out.append(letter)
    if not out:
        fail("sequence.empty")
    return bytes(out)


def sequence_sha256(sequence: str) -> str:
    """Compute the sequence digest of a residue string.

    Args:
        sequence: The residue string.

    Returns:
        The digest string of `sequence_bytes`.

    Raises:
        LockV1Error: `canonical.invalid_unicode` for a surrogate code point,
            `sequence.invalid_character` for a byte that is neither an ASCII letter
            nor ASCII whitespace, and `sequence.empty` for a sequence with no letter.
    """
    return digest(sequence_bytes(sequence))


def join_key(molecule_type: str, sequence: str) -> tuple[str, str]:
    """Build the key on which two records hold the same sequence.

    Args:
        molecule_type: One of `MOLECULE_TYPES`.
        sequence: The residue string.

    Returns:
        The pair of the molecule type and the sequence digest.

    Raises:
        LockV1Error: `record.invalid_value` for an unknown molecule type, and the
            codes of `sequence_bytes`.
    """
    if molecule_type not in MOLECULE_TYPES:
        fail("record.invalid_value", f"unknown molecule type {molecule_type!r}")
    return molecule_type, sequence_sha256(sequence)


def query_standard_values(
    query: Mapping[str, object], row: Mapping[str, object]
) -> dict[str, object]:
    """Give the `_id` and public date of a query row's columns.

    Args:
        query: The query's `id_prefix`, `key`, and `public_year`.
        row: The row's typed values: `int` or `str` for each key column, and
            an `int` or `None` for the year column.

    Returns:
        `_id`, `_public_on`, and `_public_precision`.

    Raises:
        LockV1Error: The codes of `query_id`; `canonical.type_mismatch` for a
            year that is not an integer; and `canonical.date_out_of_range` for
            a year outside 1 to 9999.
    """
    key = [str(column) for column in cast("list[object]", query["key"])]
    record_id = query_id(str(query["id_prefix"]), key, dict(row))
    column = query["public_year"]
    year = None if column is None else row.get(str(column))
    if year is None:
        return {"_id": record_id, "_public_on": None, "_public_precision": "unknown"}
    if type(year) is not int:
        fail("canonical.type_mismatch", f"year {year!r}")
    if not 1 <= year <= 9999:
        fail("canonical.date_out_of_range", f"year {year}")
    return {
        "_id": record_id,
        "_public_on": f"{year:04d}-01-01",
        "_public_precision": "year",
    }


def check_query_record(
    query: Mapping[str, object], record: Mapping[str, object]
) -> None:
    """Check a query record against its own columns and its query's source filter.

    Args:
        query: The query's `id_prefix`, `key`, and `public_year`, and its
            `source_column` and `sources` where it states them.
        record: The record's typed values, `_id`, `_public_on`, and
            `_public_precision` included.

    Raises:
        LockV1Error: `record.invalid_value` for an `_id`, `_public_on`, or
            `_public_precision` that the columns do not give, or a source column
            that does not pass the filter; and the codes of
            `query_standard_values`.
    """
    for member, value in query_standard_values(query, record).items():
        if record.get(member) != value:
            fail("record.invalid_value", f"{member} does not follow from the columns")
    if not passes_query_sources(query, record):
        fail(
            "record.invalid_value",
            "the source column does not pass the source filter of the query",
        )


def passes_query_sources(
    query: Mapping[str, object], row: Mapping[str, object]
) -> bool:
    """Tell whether a query row passes its query's source filter.

    The value of a row is the decimal form of the integer in the column that
    `source_column` names, and a row with a null there has no value.

    Args:
        query: The query's `source_column` and `sources`; a query that lacks
            them states no filter.
        row: The row's typed values.

    Returns:
        Whether the row passes.
    """
    column = query.get("source_column")
    sources = query.get("sources")
    if column is None or sources is None:
        return True
    value = row.get(str(column))
    return passes_sources(
        cast("Mapping[str, Sequence[str] | None]", sources),
        None if value is None else str(value),
    )


def passes_sources(
    sources: Mapping[str, Sequence[str] | None], value: str | None
) -> bool:
    """Tell whether a record's value passes a source filter.

    A record passes when `include` is null or holds its value, and `exclude` is
    null or does not hold it, compared as bytes. A record with no value is in
    no list: it passes a filter that excludes, and not one that includes.

    Args:
        sources: The filter's `exclude` and `include`, each a list or `None`.
        value: The record's value, or `None` for a record with no value.

    Returns:
        Whether the record passes.
    """
    include, exclude = sources.get("include"), sources.get("exclude")
    if include is not None and (value is None or value not in include):
        return False
    return exclude is None or value is None or value not in exclude


def query_id(id_prefix: str, key: list[str], row: dict[str, object]) -> str:
    """Build the `_id` of a ChEMBL query row.

    Each key value is written as a component as "The `_id`" in the lock
    specification writes one, and the components follow the key column names
    in byte order, whatever order the recipe named them in.

    Args:
        id_prefix: The query's `id_prefix`.
        key: The key column names.
        row: The row's typed values: `int` or `str` for each key column.

    Returns:
        The prefix, a colon, and the components joined by `/`.

    Raises:
        LockV1Error: `record.invalid_id` for a prefix that breaks its
            pattern, a key that is empty or repeats a column, a key value that
            is neither an `int` nor a `str`, an empty component, or an
            `_id` that breaks its grammar. Also, `schema.invalid_name` for a key
            column whose name breaks the column-name grammar or is reserved;
            `record.column_mismatch` for a key column that the row lacks; and
            `canonical.integer_out_of_domain` and `canonical.invalid_unicode`
            for a value outside its domain.
    """
    if not ID_PREFIX.fullmatch(id_prefix):
        fail("record.invalid_id", f"id_prefix {id_prefix!r}")
    for column in key:
        # A key column is a declared column, so its name is a column name.
        named = type(column) is str and _COLUMN_NAME.fullmatch(column) is not None
        if not named or column.startswith("_"):
            fail("schema.invalid_name", f"key column {column!r}")
    if not key or len(set(key)) != len(key):
        fail("record.invalid_id", "a key names one or more columns, each once")
    components = []
    for column in sorted(key, key=str.encode):
        if column not in row:
            fail("record.column_mismatch", f"the row has no key column {column}")
        value = row[column]
        if isinstance(value, int) and not isinstance(value, bool):
            if abs(value) > MAX_INTEGER:
                fail("canonical.integer_out_of_domain", show_integer(value))
            component = str(value)
        elif isinstance(value, str):
            component = "".join(
                chr(byte) if byte in _UNRESERVED else f"%{byte:02X}"
                for byte in check_text(value).encode("utf-8")
            )
        else:
            fail("record.invalid_id", f"{column}: a key value is an int or a string")
        if not component:
            fail("record.invalid_id", "an empty _id component")
        components.append(component)
    return check_id(f"{id_prefix}:{'/'.join(components)}")
