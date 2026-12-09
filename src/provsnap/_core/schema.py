# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Column names, schema descriptions, field roles, and the schema hash.

Implements "Columns and Names", "Sequence Record Sets", and
"Schema Description and the `schema_sha256` Digest" in the lock specification
(`docs/spec/lock-v1.md`). It covers column names, the core columns of a
sequence record set, and the schema description, with its fields, the closed
role vocabulary, the role rules that bind a description, and `schema_sha256`.
The role rules that bind the values of a record are in
`provsnap._core.records`. ADR 0021, The Schema Hash over a Canonical
Description, gives the reasons, with ADR 0020 for column names and ADR 0022
for the core columns of a sequence record set.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    check_string,
    digest,
)
from provsnap._core.dates import DateBound
from provsnap._core.errors import (
    DuplicateColumnNameError,
    InvalidColumnNameError,
    InvalidFieldError,
    MissingSchemaError,
    RoleRuleError,
)
from provsnap._core.values import TYPE_NAMES

COLUMN_NAME = re.compile(r"[a-z_][a-z0-9_]{0,63}", re.ASCII)
"""The grammar of a column name."""

RECORD_SET_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}", re.ASCII)
"""The grammar of a record-set name, `<source id>.<short name>`."""

DESCRIBED_RESERVED_COLUMNS = ("_id", "_public_on", "_public_precision")
"""The reserved columns that every schema description holds."""

UNDESCRIBED_RESERVED_COLUMNS = frozenset(
    {"_source", "_release", "_artifact", "_license", "_license_rule", "_record_sha256"}
)
"""The reserved columns that no schema description holds."""

SEQUENCE_ROLES = frozenset(
    {"sequence.protein", "sequence.nucleotide", "sequence.polymer"}
)
"""The roles of a residue string, which a sequence digest may name."""


@dataclass(frozen=True, slots=True)
class Role:
    """What one role allows.

    Attributes:
        types: The type names a field with the role may have.
        members: The members a field with the role has beyond the five that
            every field has.
    """

    types: frozenset[str]
    members: frozenset[str]


_STRING = frozenset({"string"})
_DATE = frozenset({"date32"})
_NO_MEMBERS: frozenset[str] = frozenset()
_DATE_MEMBERS = frozenset({"basis", "bound"})

ROLES: Mapping[str | None, Role] = {
    None: Role(TYPE_NAMES, _NO_MEMBERS),
    "key": Role(_STRING, _NO_MEMBERS),
    "ref": Role(frozenset({"string", "list<string>"}), frozenset({"ref_to"})),
    "molecule.smiles": Role(_STRING, _NO_MEMBERS),
    "molecule.inchi": Role(_STRING, _NO_MEMBERS),
    "molecule.inchikey": Role(_STRING, _NO_MEMBERS),
    "sequence.protein": Role(_STRING, _NO_MEMBERS),
    "sequence.nucleotide": Role(_STRING, _NO_MEMBERS),
    "sequence.polymer": Role(_STRING, _NO_MEMBERS),
    "sequence.digest": Role(_STRING, frozenset({"digest_of", "molecule_type_column"})),
    "structure.file": Role(_STRING, _NO_MEMBERS),
    "date.public": Role(_DATE, _DATE_MEMBERS | {"accession"}),
    "date.deposited": Role(_DATE, _DATE_MEMBERS),
    "date.modified": Role(_DATE, _DATE_MEMBERS),
    "property": Role(
        frozenset({"int", "float64", "string"}), frozenset({"unit", "method"})
    ),
    "taxon": Role(frozenset({"int", "list<int>"}), _NO_MEMBERS),
}
"""The closed role vocabulary, with `None` for no role."""

_BASE_MEMBERS = frozenset({"name", "type", "nullable", "hashed", "role"})
_POINTERS = frozenset({"digest_of", "molecule_type_column"})
_BOUNDS = tuple(DateBound)
_MEMBER_RULES = {
    "unit": "a non-empty string",
    "method": "a non-empty string",
    "basis": "a non-empty string",
    "bound": "exact or lower_bound",
    "accession": "a boolean",
    "ref_to": "a record-set name",
}


@dataclass(frozen=True, slots=True)
class DigestPointers:
    """The two fields that a sequence digest field names.

    Attributes:
        digest_of: The field that holds the residue string.
        molecule_type_column: The field that holds the molecule type.
    """

    digest_of: str
    molecule_type_column: str


@dataclass(frozen=True, slots=True)
class Field:
    """One checked field of a schema description.

    Attributes:
        name: The column name.
        type_name: One of the ten type names.
        nullable: Whether a value may be null.
        hashed: Whether the column enters the record hash.
        role: The role, or `None` for no role.
        digest_pointers: For the role `sequence.digest`, the fields it
            names; otherwise `None`.
    """

    name: str
    type_name: str
    nullable: bool
    hashed: bool
    role: str | None
    digest_pointers: DigestPointers | None = None


@dataclass(frozen=True, slots=True)
class Schema:
    """A checked schema description, in canonical form.

    Build one with `parse_schema`.

    Attributes:
        fields: The fields, sorted by name in byte order.
        canonical: The canonical description as bytes: `JCS({"fields":
            [...]})`, with the field objects sorted by name. Bytes cannot
            change, so the description and its hash always agree.
        sha256: `schema_sha256`, the digest of `canonical`.
    """

    fields: tuple[Field, ...]
    canonical: bytes
    sha256: str

    @property
    def description(self) -> dict[str, JsonValue]:
        """A fresh copy of the canonical description, as a JSON object."""
        return cast("dict[str, JsonValue]", json.loads(self.canonical))


_RESERVED_FIELDS = (
    Field("_id", "string", nullable=False, hashed=True, role="key"),
    Field("_public_on", "date32", nullable=True, hashed=True, role="date.public"),
    Field("_public_precision", "string", nullable=False, hashed=True, role=None),
)

_SEQUENCE_DIGEST = Field(
    "sequence_sha256",
    "string",
    nullable=False,
    hashed=True,
    role="sequence.digest",
    digest_pointers=DigestPointers("sequence", "molecule_type"),
)

# The other core columns of a sequence record set: name, type, nullable,
# hashed, and the roles allowed.
_SEQUENCE_COLUMNS: tuple[tuple[str, str, bool, bool, frozenset[str | None]], ...] = (
    ("sequence", "string", False, True, frozenset(SEQUENCE_ROLES)),
    ("length", "int", False, False, frozenset({None})),
    ("molecule_type", "string", False, True, frozenset({None})),
    ("taxon_ids", "list<int>", True, True, frozenset({"taxon"})),
)


def check_column_name(name: object) -> str:
    """Check a column name against its grammar.

    Args:
        name: The name: `^[a-z_][a-z0-9_]{0,63}$`, in ASCII.

    Returns:
        `name`, unchanged.

    Raises:
        InvalidColumnNameError: If `name` is not a string of that form.
    """
    if type(name) is not str or COLUMN_NAME.fullmatch(name) is None:
        msg = f"{name!r} is not a column name: a-z or _, then up to 63 of a-z, 0-9, _"
        raise InvalidColumnNameError(msg)
    return name


def check_unique_names(names: Iterable[str]) -> None:
    """Check that no two columns share a name.

    A writer runs this on the column names of the table it was given, before
    any step that could merge or drop a duplicated column.

    Args:
        names: The column names, in any order.

    Raises:
        DuplicateColumnNameError: If a name occurs twice.
    """
    seen: set[str] = set()
    for name in names:
        if name in seen:
            msg = f"two columns are named {name!r}"
            raise DuplicateColumnNameError(msg)
        seen.add(name)


def parse_schema(description: JsonValue) -> Schema:
    """Check a schema description and put it in canonical form.

    The order of the fields does not matter: the canonical description sorts
    them by name.

    Args:
        description: The parsed JSON object `{"fields": [<field>, ...]}`,
            or `None` when the record set has no description.

    Returns:
        The checked schema, with its canonical description and its hash.

    Raises:
        MissingSchemaError: If `description` is `None`: a description is
            never guessed.
        InvalidFieldError: If the description or a field has the wrong
            members, or a field has an unknown type or role or an invalid
            attribute.
        InvalidColumnNameError: If a field's name breaks the grammar or is
            reserved.
        DuplicateColumnNameError: If two fields share a name.
        RoleRuleError: If the fields break a rule of "Role Rules" in the
            lock specification, or the core shape of a sequence record set.
        InvalidUnicodeError: If an attribute string holds a surrogate.
    """
    if description is None:
        msg = "the record set has no schema description"
        raise MissingSchemaError(msg)
    if type(description) is not dict or list(description) != ["fields"]:
        msg = "a schema description is an object whose one member is fields"
        raise InvalidFieldError(msg)
    entries = description["fields"]
    if type(entries) is not list:
        msg = "the fields of a schema description are an array"
        raise InvalidFieldError(msg)
    parsed = [_parse_field(entry) for entry in entries]
    fields = [field for field, _ in parsed]
    check_unique_names(field.name for field in fields)
    _check_role_rules(fields)
    # Names are ASCII, so the order of `str` is byte order.
    parsed.sort(key=lambda pair: pair[0].name)
    canonical = canonical_json({"fields": [entry for _, entry in parsed]})
    return Schema(
        fields=tuple(field for field, _ in parsed),
        canonical=canonical,
        sha256=digest(canonical),
    )


def schema_sha256(description: JsonValue) -> str:
    """Return the schema hash of a schema description.

    Args:
        description: The parsed JSON object `{"fields": [<field>, ...]}`.

    Returns:
        `digest(JCS(canonical description))`.

    Raises:
        MissingSchemaError: As `parse_schema` does.
        InvalidFieldError: As `parse_schema` does.
        InvalidColumnNameError: As `parse_schema` does.
        DuplicateColumnNameError: As `parse_schema` does.
        RoleRuleError: As `parse_schema` does.
        InvalidUnicodeError: As `parse_schema` does.
    """
    return parse_schema(description).sha256


def _parse_field(entry: JsonValue) -> tuple[Field, dict[str, JsonValue]]:
    # One field object. Returns the checked field and a copy of the object, so
    # that a later change to the input cannot change the description.
    if type(entry) is not dict or not entry.keys() >= _BASE_MEMBERS:
        msg = "a field is an object with name, type, nullable, hashed, and role"
        raise InvalidFieldError(msg)
    name = check_column_name(entry["name"])
    if name.startswith("_") and name not in DESCRIBED_RESERVED_COLUMNS:
        msg = (
            f"{name} is reserved: a description holds no column that starts"
            " with _ except _id, _public_on, and _public_precision"
        )
        raise InvalidColumnNameError(msg)
    type_name = entry["type"]
    nullable = entry["nullable"]
    hashed = entry["hashed"]
    role = entry["role"]
    if type(type_name) is not str or type_name not in TYPE_NAMES:
        msg = f"{name}: {type_name!r} is not one of the ten type names"
        raise InvalidFieldError(msg)
    if type(nullable) is not bool or type(hashed) is not bool:
        msg = f"{name}: nullable and hashed are booleans"
        raise InvalidFieldError(msg)
    if role is not None and (type(role) is not str or role not in ROLES):
        msg = f"{name}: {role!r} is not a role"
        raise InvalidFieldError(msg)
    members = ROLES[role].members
    if entry.keys() != _BASE_MEMBERS | members:
        msg = f"{name}: the members of the field do not fit the role {role!r}"
        raise InvalidFieldError(msg)
    for member in sorted(members - _POINTERS):
        _check_attribute(name, member, entry[member])
    pointers = None
    if role == "sequence.digest":
        pointers = DigestPointers(
            _pointer(name, "digest_of", entry["digest_of"]),
            _pointer(name, "molecule_type_column", entry["molecule_type_column"]),
        )
    return Field(name, type_name, nullable, hashed, role, pointers), dict(entry)


def _check_attribute(name: str, member: str, value: JsonValue) -> None:
    # One member that a role adds, other than a pointer. That an attribute
    # string holds no surrogate is checked when the canonical description is
    # serialized.
    if member == "accession":
        valid = type(value) is bool
    elif member == "bound":
        valid = value in _BOUNDS
    elif member == "ref_to":
        valid = type(value) is str and RECORD_SET_NAME.fullmatch(value) is not None
    else:
        valid = type(value) is str and value != ""
    if not valid:
        msg = f"{name}: {member} must be {_MEMBER_RULES[member]}, not {value!r}"
        raise InvalidFieldError(msg)


def _pointer(name: str, member: str, value: JsonValue) -> str:
    # A member that names another field. Whether that field exists is a role
    # rule, checked once every field is known.
    if type(value) is not str:
        msg = f"{name}: {member} must be the name of a field, not {value!r}"
        raise InvalidFieldError(msg)
    return check_string(value)


def _check_role_rules(fields: Sequence[Field]) -> None:
    # The role rules that bind a description: the three reserved fields, the
    # types that each role allows, and the core shape of a sequence record set.
    for expected in _RESERVED_FIELDS:
        _check_reserved_field(fields, expected)
    for field in fields:
        if field.type_name not in ROLES[field.role].types:
            msg = f"{field.name}: the role {field.role} allows no {field.type_name}"
            raise RoleRuleError(msg)
    _check_sequence_record_set(fields)


def _check_reserved_field(fields: Sequence[Field], expected: Field) -> None:
    # Exactly one field has the name or the role, and it is the expected
    # field.
    holders = [
        field
        for field in fields
        if field.name == expected.name
        or (expected.role is not None and field.role == expected.role)
    ]
    if holders != [expected]:
        msg = (
            f"the schema needs exactly one field {expected.name}, with type"
            f" {expected.type_name}, nullable {expected.nullable}, hashed"
            f" {expected.hashed}, and role {expected.role}"
        )
        raise RoleRuleError(msg)


def _check_sequence_record_set(fields: Sequence[Field]) -> None:
    # A schema with a `sequence.digest` field has the core columns. This also
    # settles what the digest field's two pointers must name, because the one
    # digest field must name the column `sequence`, whose role is a sequence
    # role, and the column `molecule_type`, a string that is not nullable and
    # is hashed.
    digests = [field for field in fields if field.role == "sequence.digest"]
    if not digests:
        return
    if digests != [_SEQUENCE_DIGEST]:
        msg = (
            "a sequence record set has one sequence.digest field,"
            " sequence_sha256, with type string, nullable False, hashed True,"
            " digest_of sequence, and molecule_type_column molecule_type"
        )
        raise RoleRuleError(msg)
    by_name = {field.name: field for field in fields}
    for name, type_name, nullable, hashed, roles in _SEQUENCE_COLUMNS:
        field = by_name.get(name)
        if (
            field is None
            or (field.type_name, field.nullable, field.hashed)
            != (type_name, nullable, hashed)
            or field.role not in roles
        ):
            msg = (
                f"a sequence record set needs the column {name}, with type"
                f" {type_name}, nullable {nullable}, hashed {hashed}, and role"
                f" {' or '.join(sorted(map(str, roles)))}"
            )
            raise RoleRuleError(msg)
