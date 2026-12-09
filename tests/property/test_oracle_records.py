# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on schemas, records, and the carrier.

Covers "Schema Description and the `schema_sha256` Digest", "Record Hash",
"Sequence Record Sets", "The Record Carrier", "The Data Root",
"The License Root", and "The Record-Set Digest" in the lock specification
(`docs/spec/lock-v1.md`). They cover schema descriptions, their role rules,
and `schema_sha256`; the record object and the record hash; sequence record
sets; the record carrier; and the count, the roots, and the record-set digest of
a carrier file. A schema is drawn with every role that a column can have, in any
field order, and records are drawn to fit it. Each test plants at most one
fault, and both implementations must agree on the result, or on the condition
that the fault gives.
"""

import hashlib
import string
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

import pytest
from exact_errors import untyped
from hypothesis import given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    BAD_DIGESTS,
    BAD_LICENSE_IDS,
    BAD_RECORD_IDS,
    DAYS,
    DIGESTS,
    FLOATS,
    INTEGERS,
    LICENSE_IDS,
    LINE_SPACE,
    NOT_FINITE,
    RECORD_IDS,
    RECORD_SET_NAMES,
    SURROGATES,
    TEXT,
    agree,
    date_of,
    date_string,
    day_of,
    spell_float,
    write_json,
    write_string,
)

from oracle.lockv1 import (
    RecordSetInput,
    carrier_record,
    check_schema,
    digest,
    jcs,
    load_carrier,
    read_json_lines,
    recompute_record_set,
    text_from_file,
)
from oracle.lockv1 import record_sha256 as oracle_record_sha256
from provsnap._core.canonical import MAX_INTEGER, JsonValue
from provsnap._core.json_text import parse_carrier_file, parse_carrier_line
from provsnap._core.merkle import data_root, license_root, record_set_digest
from provsnap._core.records import record_object, record_sha256
from provsnap._core.schema import parse_schema
from provsnap._core.values import FIRST_DAY, LAST_DAY, LIST_ITEM_TYPES, TYPE_NAMES

TYPE_MISMATCH = "canonical.type_mismatch"
NULL_NOT_ALLOWED = "canonical.null_not_allowed"
INVALID_UNICODE = "canonical.invalid_unicode"
COLUMN_MISMATCH = "record.column_mismatch"
INVALID_VALUE = "record.invalid_value"
INVALID_ID = "record.invalid_id"
INVALID_FIELD = "schema.invalid_field"
INVALID_NAME = "schema.invalid_name"
ROLE_RULE = "schema.role_rule"

type Field = dict[str, JsonValue]
type Description = dict[str, JsonValue]
type Record = dict[str, object]

ROLE_TYPES: dict[str | None, tuple[str, ...]] = {
    None: tuple(sorted(TYPE_NAMES)),
    "ref": ("string", "list<string>"),
    "molecule.smiles": ("string",),
    "molecule.inchi": ("string",),
    "molecule.inchikey": ("string",),
    "sequence.protein": ("string",),
    "sequence.nucleotide": ("string",),
    "sequence.polymer": ("string",),
    "structure.file": ("string",),
    "date.deposited": ("date32",),
    "date.modified": ("date32",),
    "property": ("int", "float64", "string"),
    "taxon": ("int", "list<int>"),
}
"""The roles that an adapter's column may have, with the types that "Roles" in
the lock specification allows for each. `key`, `date.public`, and
`sequence.digest` belong to the reserved columns and the core of a sequence
record set."""

ROLES = tuple(sorted(ROLE_TYPES, key=str))
ATTRIBUTE = TEXT.filter(bool)
BOUNDS = st.sampled_from(("exact", "lower_bound"))
SEQUENCE_ROLES = ("sequence.protein", "sequence.nucleotide", "sequence.polymer")
SEQUENCE_COLUMNS = (
    "sequence",
    "sequence_sha256",
    "length",
    "molecule_type",
    "taxon_ids",
)
MOLECULE_TYPES = ("protein", "dna", "rna", "na_hybrid", "other")
PRECISIONS = ("day", "month", "year", "unknown")
UNDESCRIBED = ("_source", "_release", "_artifact", "_license_rule", "_record_sha256")
ASCII_WHITESPACE = " \t\n\r\x0c\x0b"

COLUMN_NAMES = st.from_regex(r"[a-z][a-z0-9_]{0,11}", fullmatch=True).filter(
    lambda name: name not in SEQUENCE_COLUMNS
)
"""Names for an adapter's columns: at most 12 characters, so that a name of
13 or more never collides with one."""

REF_COLUMN = "reference_column"
"""The name of the `ref` column that a description may be drawn with."""


def field(
    name: str,
    type_name: str,
    *,
    nullable: bool = True,
    hashed: bool = True,
    role: str | None = None,
) -> Field:
    """Build a field object of a schema description.

    Args:
        name: The column name.
        type_name: The type name.
        nullable: Whether the column may hold null.
        hashed: Whether it enters the record hash.
        role: Its role.

    Returns:
        The field object, without the attributes of its role.
    """
    return {
        "name": name,
        "type": type_name,
        "nullable": nullable,
        "hashed": hashed,
        "role": role,
    }


ID_FIELD = field("_id", "string", nullable=False, role="key")
PRECISION_FIELD = field("_public_precision", "string", nullable=False)


@st.composite
def adapter_fields(
    draw: st.DrawFn, name: str, roles: tuple[str | None, ...] = ROLES
) -> Field:
    """Draw one valid field for an adapter's column.

    Args:
        draw: Hypothesis's draw function.
        name: The column name.
        roles: The roles to draw the field's role from.

    Returns:
        The field object, with the attributes that its role requires.
    """
    role = draw(st.sampled_from(roles))
    entry = field(
        name,
        draw(st.sampled_from(ROLE_TYPES[role])),
        nullable=draw(st.booleans()),
        hashed=draw(st.booleans()),
        role=role,
    )
    if role == "ref":
        entry["ref_to"] = draw(RECORD_SET_NAMES)
    elif role in {"date.deposited", "date.modified"}:
        entry |= {"basis": draw(ATTRIBUTE), "bound": draw(BOUNDS)}
    elif role == "property":
        entry |= {"unit": draw(ATTRIBUTE | st.just("1")), "method": draw(ATTRIBUTE)}
    return entry


@st.composite
def descriptions(draw: st.DrawFn, *, ref: bool = False) -> Description:
    """Draw a valid schema description, its fields in random order.

    Args:
        draw: Hypothesis's draw function.
        ref: Whether the description must hold a `ref` column, `REF_COLUMN`.

    Returns:
        `{"fields": [...]}`: the three reserved fields, perhaps the five
        core columns of a sequence record set, and up to five columns of an
        adapter, with `REF_COLUMN` besides when `ref` is set.
    """
    public_on = field("_public_on", "date32", role="date.public") | {
        "basis": draw(ATTRIBUTE),
        "bound": draw(BOUNDS),
        "accession": draw(st.booleans()),
    }
    fields = [ID_FIELD, public_on, PRECISION_FIELD]
    if draw(st.booleans()):
        fields += [
            field(
                "sequence",
                "string",
                nullable=False,
                role=draw(st.sampled_from(SEQUENCE_ROLES)),
            ),
            field("sequence_sha256", "string", nullable=False, role="sequence.digest")
            | {"digest_of": "sequence", "molecule_type_column": "molecule_type"},
            field("length", "int", nullable=False, hashed=False),
            field("molecule_type", "string", nullable=False),
            field("taxon_ids", "list<int>", role="taxon"),
        ]
    names = draw(st.lists(COLUMN_NAMES, max_size=5, unique=True))
    fields += [draw(adapter_fields(name)) for name in names]
    if ref:
        fields.append(draw(adapter_fields(REF_COLUMN, ("ref",))))
    return {"fields": draw(st.permutations([dict(entry) for entry in fields]))}


def fields_of(description: Description) -> list[Field]:
    """List the field objects of a description.

    Args:
        description: The description.

    Returns:
        Its fields, in its order.
    """
    fields = description["fields"]
    assert isinstance(fields, list)
    return [entry for entry in fields if isinstance(entry, dict)]


def replaced(description: Description, name: str, entry: Field | None) -> Description:
    """Replace one field of a description, or remove it.

    Args:
        description: The description.
        name: The name of the field to replace.
        entry: The new field object, or `None` to remove the field.

    Returns:
        A new description.
    """
    fields = [entry if old["name"] == name else old for old in fields_of(description)]
    return {"fields": [old for old in fields if old is not None]}


def added(description: Description, entry: Field) -> Description:
    """Add one field to a description.

    Args:
        description: The description.
        entry: The new field object.

    Returns:
        A new description.
    """
    return {"fields": [*fields_of(description), entry]}


type SchemaFault = Callable[[st.DrawFn, Description, dict[str, Field]], object]

_BAD_ATTRIBUTES: dict[str, tuple[object, ...]] = {
    "unit": ("", 1, None, ["m"]),
    "method": ("", 1, None),
    "basis": ("", 1, None),
    "bound": ("upper", "Exact", None, 0),
    "accession": ("true", 1, None),
    "ref_to": ("", "no_dot", "A.b", 1),
    "digest_of": (1, None, ["sequence"]),
    "molecule_type_column": (1, None, True),
}
"""Values of the wrong form for each attribute of a role."""

_ABSENT = object()


def _blank_attribute(
    draw: st.DrawFn, description: Description, by_name: dict[str, Field]
) -> object:
    # A role attribute that must be a nonempty string, left empty.
    # `_public_on` always has its basis, so the fault always applies.
    texts = [
        (name, member)
        for name, entry in sorted(by_name.items())
        for member in ("unit", "method", "basis")
        if member in entry
    ]
    name, member = draw(st.sampled_from(texts))
    return replaced(description, name, by_name[name] | {member: ""})


def _attribute_fault(
    draw: st.DrawFn, description: Description, by_name: dict[str, Field]
) -> object:
    # A field whose role attribute is absent, of the wrong form, or one that
    # its role does not have.
    entry = draw(
        st.sampled_from(sorted(by_name.values(), key=lambda f: str(f["name"])))
    )
    attributes = sorted(set(entry) & set(_BAD_ATTRIBUTES))
    if attributes:
        member = draw(st.sampled_from(attributes))
        bad = draw(st.sampled_from((*_BAD_ATTRIBUTES[member], _ABSENT)))
    else:
        member = draw(st.sampled_from(sorted(_BAD_ATTRIBUTES)))
        bad = draw(st.sampled_from(("x", True)))
    changed = {key: value for key, value in entry.items() if key != member}
    if bad is not _ABSENT:
        changed[member] = untyped(bad)
    return replaced(description, str(entry["name"]), changed)


def _changed(name: str, **members: object) -> SchemaFault:
    return lambda _, description, by_name: replaced(
        description, name, by_name[name] | untyped(members)
    )


def _any_field(change: Callable[[st.DrawFn], dict[str, object]]) -> SchemaFault:
    def plant(
        draw: st.DrawFn, description: Description, by_name: dict[str, Field]
    ) -> object:
        name = draw(st.sampled_from(sorted(by_name)))
        return replaced(description, name, by_name[name] | untyped(change(draw)))

    return plant


def _without_member(
    draw: st.DrawFn, description: Description, by_name: dict[str, Field]
) -> object:
    name = draw(st.sampled_from(sorted(by_name)))
    member = draw(st.sampled_from(("name", "type", "nullable", "hashed", "role")))
    return replaced(
        description, name, {k: v for k, v in by_name[name].items() if k != member}
    )


def _bad_name(names: tuple[object, ...]) -> SchemaFault:
    return lambda draw, description, _: added(
        description, field(untyped(draw(st.sampled_from(names))), "int")
    )


def _duplicate(
    draw: st.DrawFn, description: Description, by_name: dict[str, Field]
) -> object:
    twin = dict(by_name[draw(st.sampled_from(sorted(by_name)))])
    return {"fields": draw(st.permutations([*fields_of(description), twin]))}


SCHEMA_FAULTS: dict[str, tuple[SchemaFault, str]] = {
    "no description": (lambda *_: None, "schema.missing"),
    "extra member": (
        lambda _, description, __: description | {"version": 1},
        INVALID_FIELD,
    ),
    "not an object": (lambda _, description, __: [description], INVALID_FIELD),
    "fields not an array": (lambda _, __, by_name: {"fields": by_name}, INVALID_FIELD),
    "field not an object": (
        lambda _, description, __: added(description, untyped(["x"])),
        INVALID_FIELD,
    ),
    "unknown type": (
        _any_field(
            lambda draw: {
                "type": draw(
                    st.sampled_from(
                        (
                            "float32",
                            "int64",
                            "String",
                            "list<list<int>>",
                            "list<int",
                            "large_list<int>",
                            "",
                            1,
                            None,
                        )
                    )
                )
            }
        ),
        INVALID_FIELD,
    ),
    "unknown role": (
        _any_field(
            lambda draw: {
                "role": draw(st.sampled_from(("smiles", "Key", "date", "", 1, ["key"])))
            }
        ),
        INVALID_FIELD,
    ),
    "not a boolean": (
        _any_field(
            lambda draw: {
                draw(st.sampled_from(("nullable", "hashed"))): draw(
                    st.sampled_from((0, 1, "true", None))
                )
            }
        ),
        INVALID_FIELD,
    ),
    "member absent": (_without_member, INVALID_FIELD),
    "bad attribute": (_attribute_fault, INVALID_FIELD),
    "blank attribute": (_blank_attribute, INVALID_FIELD),
    "bad name": (
        _bad_name(
            ("Upper", "with-hyphen", "caf\xe9", "9lives", "", "a" * 65, "a b", 1, None)
        ),
        INVALID_NAME,
    ),
    "reserved name": (
        _bad_name(
            (
                "_license",
                "_source",
                "_release",
                "_artifact",
                "_license_rule",
                "_record_sha256",
                "_x",
                "__id",
                "_",
            )
        ),
        INVALID_NAME,
    ),
    "duplicate name": (_duplicate, "schema.duplicate_name"),
    "second key": (
        lambda _, description, __: added(
            description,
            field("second_key_column", "string", nullable=False, role="key"),
        ),
        ROLE_RULE,
    ),
    "no key": (
        lambda _, description, __: replaced(description, "_id", None),
        ROLE_RULE,
    ),
    "unhashed id": (_changed("_id", hashed=False), ROLE_RULE),
    "nullable id": (_changed("_id", nullable=True), ROLE_RULE),
    "id without role": (_changed("_id", role=None), ROLE_RULE),
    "no public date": (
        lambda _, description, __: replaced(description, "_public_on", None),
        ROLE_RULE,
    ),
    "public date not nullable": (_changed("_public_on", nullable=False), ROLE_RULE),
    "no precision": (
        lambda _, description, __: replaced(description, "_public_precision", None),
        ROLE_RULE,
    ),
    "precision nullable": (_changed("_public_precision", nullable=True), ROLE_RULE),
    "precision unhashed": (_changed("_public_precision", hashed=False), ROLE_RULE),
    "type not allowed": (
        lambda draw, description, __: added(
            description,
            field(
                "wrong_type_column",
                draw(st.sampled_from(("string", "float64", "bool"))),
                role="taxon",
            ),
        ),
        ROLE_RULE,
    ),
}
"""Each fault of a schema description, and the condition that it gives. A
fault makes exactly one change."""

SEQUENCE_FAULTS: dict[str, tuple[SchemaFault, str]] = {
    "core column absent": (
        lambda draw, description, __: replaced(
            description,
            draw(st.sampled_from(("sequence", "length", "molecule_type", "taxon_ids"))),
            None,
        ),
        ROLE_RULE,
    ),
    "length hashed": (_changed("length", hashed=True), ROLE_RULE),
    "molecule type nullable": (_changed("molecule_type", nullable=True), ROLE_RULE),
    "taxon ids unhashed": (_changed("taxon_ids", hashed=False), ROLE_RULE),
    "sequence without role": (_changed("sequence", role=None), ROLE_RULE),
    "digest of": (
        lambda draw, description, by_name: replaced(
            description,
            "sequence_sha256",
            by_name["sequence_sha256"]
            | {"digest_of": draw(st.sampled_from(("", "length", "nothing", "_id")))},
        ),
        ROLE_RULE,
    ),
    "molecule type column": (
        lambda draw, description, by_name: replaced(
            description,
            "sequence_sha256",
            by_name["sequence_sha256"]
            | {
                "molecule_type_column": draw(
                    st.sampled_from(("", "length", "sequence", "taxon_ids"))
                )
            },
        ),
        ROLE_RULE,
    ),
    "second digest": (
        lambda _, description, __: added(
            description,
            field(
                "second_digest_column", "string", nullable=False, role="sequence.digest"
            )
            | {"digest_of": "sequence", "molecule_type_column": "molecule_type"},
        ),
        ROLE_RULE,
    ),
}
"""The faults of a sequence record set's core columns, each a breach of the
role rule for a `sequence.digest` field. Removing `sequence_sha256` is not among
them: without a `sequence.digest` field the other four are ordinary columns."""


@st.composite
def faulty_descriptions(draw: st.DrawFn) -> tuple[object, str]:
    """Draw a schema description with one fault planted in it.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The description, and the condition that its fault gives.
    """
    description = draw(descriptions())
    by_name = {str(entry["name"]): entry for entry in fields_of(description)}
    faults = SCHEMA_FAULTS | (SEQUENCE_FAULTS if "sequence_sha256" in by_name else {})
    plant, code = faults[draw(st.sampled_from(sorted(faults)))]
    return plant(draw, description, by_name), code


def product_schema(description: object) -> tuple[bytes, str]:
    """Check a description through provsnap.

    Args:
        description: The description.

    Returns:
        Its canonical bytes and its `schema_sha256`.
    """
    schema = parse_schema(untyped(description))
    return schema.canonical, schema.sha256


def oracle_schema(description: object) -> tuple[bytes, str]:
    """Check a description through the verifier.

    Args:
        description: The description.

    Returns:
        Its canonical bytes and its `schema_sha256`.
    """
    schema = check_schema(description)
    return jcs(schema.canonical), schema.sha256


@given(descriptions())
def test_schema_hashes_agree(description: Description) -> None:
    """Both give a description one canonical form and one hash."""
    agree(
        lambda: product_schema(description),
        lambda: oracle_schema(description),
        ACCEPTED,
    )


@given(faulty_descriptions())
def test_schema_faults_agree(case: tuple[object, str]) -> None:
    """A description with one fault has one condition, in both."""
    description, code = case
    agree(lambda: product_schema(description), lambda: oracle_schema(description), code)


@dataclass(frozen=True, slots=True)
class Column:
    """What a record's value must fit: one field of a description.

    Attributes:
        name: The column name.
        type_name: The declared type.
        nullable: Whether the column may hold null.
        role: The role, or `None`.
    """

    name: str
    type_name: str
    nullable: bool
    role: str | None


def columns_of(description: Description) -> list[Column]:
    """List the columns of a valid description.

    Args:
        description: The description.

    Returns:
        One `Column` per field.
    """
    return [
        Column(
            str(entry["name"]),
            str(entry["type"]),
            entry["nullable"] is True,
            untyped(entry["role"]),
        )
        for entry in fields_of(description)
    ]


SCALARS: dict[str, st.SearchStrategy[object]] = {
    "bool": st.booleans(),
    "int": INTEGERS,
    "float64": FLOATS,
    "string": TEXT,
    "date32": DAYS,
}
"""A typed value of each scalar type. A `date32` is its day count."""


def column_values(column: Column) -> st.SearchStrategy[object]:
    """Draw a typed value for an adapter's column.

    The value fits the column's type and the rules of its role: a `ref` value
    is an `_id`, a `structure.file` value is a digest string, and a `taxon` list
    is sorted and has no repeats.

    Args:
        column: The column.

    Returns:
        The strategy.
    """
    item_type = LIST_ITEM_TYPES.get(column.type_name)
    if column.role == "ref":
        values = RECORD_IDS if item_type is None else st.lists(RECORD_IDS, max_size=3)
    elif column.role == "structure.file":
        values = DIGESTS
    elif column.role == "taxon" and item_type is not None:
        values = st.sets(INTEGERS, max_size=4).map(sorted)
    elif item_type is not None:
        values = st.lists(SCALARS[item_type], max_size=4)
    else:
        values = SCALARS[column.type_name]
    return st.none() | values if column.nullable else values


def first_day(day: int, precision: str) -> int:
    """Find the day that `_public_on` holds at a precision.

    Args:
        day: Any day of the interval.
        precision: `day`, `month`, or `year`.

    Returns:
        The first day of the day, month, or year.
    """
    date = date_of(day)
    if precision == "month":
        date = date.replace(day=1)
    elif precision == "year":
        date = date.replace(month=1, day=1)
    return day_of(date)


@st.composite
def typed_records(draw: st.DrawFn, columns: list[Column]) -> Record:
    """Draw a valid record of typed values for a schema's columns.

    Args:
        draw: Hypothesis's draw function.
        columns: The schema's columns.

    Returns:
        The record: a `date32` as its day count, and a `float64` as a
        float. It may hold some of the five reserved columns outside the
        description, with values that no digest covers.
    """
    precision = draw(st.sampled_from(PRECISIONS))
    public_on = None if precision == "unknown" else first_day(draw(DAYS), precision)
    record: Record = {
        "_id": draw(RECORD_IDS),
        "_public_on": public_on,
        "_public_precision": precision,
    }
    if any(column.name == "sequence_sha256" for column in columns):
        letters = draw(st.text(string.ascii_letters, min_size=1, max_size=20))
        space = st.text(ASCII_WHITESPACE, max_size=1)
        record |= {
            "sequence": "".join(draw(space) + letter for letter in letters)
            + draw(space),
            "sequence_sha256": "sha256:"
            + hashlib.sha256(letters.upper().encode()).hexdigest(),
            "length": len(letters),
            "molecule_type": draw(st.sampled_from(MOLECULE_TYPES)),
            "taxon_ids": draw(st.none() | st.sets(INTEGERS, max_size=3).map(sorted)),
        }
    for column in columns:
        if column.name not in record:
            record[column.name] = draw(column_values(column))
    # Sorted, because a set of strings iterates in hash order, which Python
    # seeds anew in each process, and the draws below would follow it.
    for name in sorted(draw(st.sets(st.sampled_from(UNDESCRIBED)))):
        record[name] = draw(st.none() | TEXT | INTEGERS)
    return record


@dataclass(frozen=True, slots=True)
class Case:
    """A schema, and one record of it.

    Attributes:
        description: The schema description.
        columns: Its columns.
        record: The record, typed.
    """

    description: Description
    columns: list[Column]
    record: Record

    def having(self, *kinds: str) -> list[Column]:
        """List the columns of some types.

        Args:
            *kinds: The type names.

        Returns:
            The columns of those types.
        """
        return [column for column in self.columns if column.type_name in kinds]

    def with_values(self, **values: object) -> Record:
        """Change values of the record.

        Args:
            **values: The new value of each changed column.

        Returns:
            A new record.
        """
        return self.record | values


def _one(column: Column, value: object) -> object:
    # A bad value for a column, as an element of a list for a list column.
    return [value] if column.type_name in LIST_ITEM_TYPES else value


def _drop(draw: st.DrawFn, case: Case) -> Record:
    name = draw(st.sampled_from([column.name for column in case.columns]))
    return {key: value for key, value in case.record.items() if key != name}


def _null(draw: st.DrawFn, case: Case) -> Record:
    column = draw(st.sampled_from([c for c in case.columns if not c.nullable]))
    return case.with_values(**{column.name: None})


def _bad_typed_value(
    kinds: tuple[str, ...], values: st.SearchStrategy[object]
) -> Callable[[st.DrawFn, Case], Record]:
    def plant(draw: st.DrawFn, case: Case) -> Record:
        column = draw(
            st.sampled_from([c for c in case.having(*kinds) if c.name != "_public_on"])
        )
        return case.with_values(**{column.name: _one(column, draw(values))})

    return plant


def _precision(draw: st.DrawFn, case: Case) -> Record:
    # A date and a precision that disagree, or a precision that is not one
    # of the four.
    day = draw(DAYS)
    choices: list[Record] = [
        {
            "_public_precision": draw(
                st.sampled_from(("Day", "days", "", "unknown ", "week"))
            )
        },
        {
            "_public_on": None,
            "_public_precision": draw(st.sampled_from(("day", "month", "year"))),
        },
        {"_public_on": day, "_public_precision": "unknown"},
    ]
    if date_of(day).day != 1:
        choices.append({"_public_on": day, "_public_precision": "month"})
    if date_of(day).timetuple().tm_yday != 1:
        choices.append({"_public_on": day, "_public_precision": "year"})
    return case.record | draw(st.sampled_from(choices))


def _role_value(
    role: str, values: st.SearchStrategy[object]
) -> Callable[[st.DrawFn, Case], Record]:
    def plant(draw: st.DrawFn, case: Case) -> Record:
        column = draw(st.sampled_from([c for c in case.columns if c.role == role]))
        return case.with_values(**{column.name: _one(column, draw(values))})

    return plant


def _taxon_order(draw: st.DrawFn, case: Case) -> Record:
    column = draw(st.sampled_from(_taxon_lists(case)))
    ids = cast("list[int]", case.record[column.name])
    bad = [*ids, ids[-1]] if len(ids) < 2 or draw(st.booleans()) else ids[::-1]
    return case.with_values(**{column.name: bad})


def _taxon_lists(case: Case) -> list[Column]:
    return [
        c for c in case.having("list<int>") if c.role == "taxon" and case.record[c.name]
    ]


def _sequence_character(draw: st.DrawFn, case: Case) -> Record:
    sequence = str(case.record["sequence"])
    at = draw(st.integers(0, len(sequence)))
    bad = draw(st.sampled_from(("(MSE)", "*", "-", "1", "\xe9", "\uff21", "\xa0", ".")))
    return case.with_values(sequence=sequence[:at] + bad + sequence[at:])


def _scalar_for_list(draw: st.DrawFn, case: Case) -> Record:
    column = draw(st.sampled_from(case.having(*LIST_ITEM_TYPES)))
    item = Column(
        column.name, LIST_ITEM_TYPES[column.type_name], nullable=False, role=column.role
    )
    return case.with_values(**{column.name: draw(column_values(item))})


type RecordFault = tuple[
    Callable[[Case], bool], Callable[[st.DrawFn, Case], Record], str
]

BIG = st.integers(MAX_INTEGER + 1, 2**64) | st.integers(-(2**64), -MAX_INTEGER - 1)

RECORD_FAULTS: dict[str, RecordFault] = {
    "column absent": (lambda _: True, _drop, COLUMN_MISMATCH),
    "column unknown": (
        lambda _: True,
        lambda draw, case: case.with_values(
            **{draw(st.sampled_from(("_undescribed", "_licence", "_id_", "_ID"))): None}
        ),
        COLUMN_MISMATCH,
    ),
    "null": (lambda _: True, _null, NULL_NOT_ALLOWED),
    "surrogate": (
        lambda case: bool(case.having("string")),
        lambda draw, case: case.with_values(
            **{
                draw(st.sampled_from([c.name for c in case.having("string")])): "a:"
                + draw(SURROGATES)
            }
        ),
        INVALID_UNICODE,
    ),
    "integer out of domain": (
        lambda case: bool(case.having("int", "list<int>")),
        _bad_typed_value(("int", "list<int>"), BIG),
        "canonical.integer_out_of_domain",
    ),
    "precision": (lambda _: True, _precision, "date.invalid"),
    "bad id": (
        lambda _: True,
        lambda draw, case: case.with_values(_id=draw(BAD_RECORD_IDS)),
        INVALID_ID,
    ),
    "bad ref": (
        lambda case: any(c.role == "ref" for c in case.columns),
        _role_value("ref", BAD_RECORD_IDS),
        INVALID_ID,
    ),
    "bad file digest": (
        lambda case: any(c.role == "structure.file" for c in case.columns),
        _role_value("structure.file", BAD_DIGESTS),
        INVALID_VALUE,
    ),
    "taxon order": (lambda case: bool(_taxon_lists(case)), _taxon_order, INVALID_VALUE),
    "scalar for list": (
        lambda case: bool(case.having(*LIST_ITEM_TYPES)),
        _scalar_for_list,
        TYPE_MISMATCH,
    ),
    "sequence digest": (
        lambda case: "sequence_sha256" in case.record,
        lambda draw, case: case.with_values(sequence_sha256=draw(DIGESTS)),
        INVALID_VALUE,
    ),
    "molecule type": (
        lambda case: "sequence_sha256" in case.record,
        lambda draw, case: case.with_values(
            molecule_type=draw(
                st.sampled_from(("Protein", "DNA", "", "peptide", "na-hybrid"))
            )
        ),
        INVALID_VALUE,
    ),
    "length": (
        lambda case: "sequence_sha256" in case.record,
        lambda draw, case: case.with_values(
            length=untyped(case.record["length"]) + draw(st.sampled_from((-1, 1, 10)))
        ),
        INVALID_VALUE,
    ),
    "sequence character": (
        lambda case: "sequence_sha256" in case.record,
        _sequence_character,
        "sequence.invalid_character",
    ),
    "sequence empty": (
        lambda case: "sequence_sha256" in case.record,
        lambda draw, case: case.with_values(
            sequence=draw(st.text(ASCII_WHITESPACE, max_size=3))
        ),
        "sequence.empty",
    ),
}
"""Each fault of a record that its carrier line can hold too, with when it
applies and the condition that it gives."""

TYPED_FAULTS: dict[str, RecordFault] = RECORD_FAULTS | {
    "not finite": (
        lambda case: bool(case.having("float64", "list<float64>")),
        _bad_typed_value(("float64", "list<float64>"), NOT_FINITE),
        "canonical.float_not_finite",
    ),
    "day out of range": (
        lambda case: any(
            c.name != "_public_on" for c in case.having("date32", "list<date32>")
        ),
        _bad_typed_value(
            ("date32", "list<date32>"),
            st.sampled_from((FIRST_DAY - 1, LAST_DAY + 1, 10**9)),
        ),
        "canonical.date_out_of_range",
    ),
}
"""The faults of a typed record, which add values that no carrier can write: a
float that is not finite, and a day count outside 0001-01-01 to 9999-12-31.
Every fault means the same to both implementations' typed input: none puts a
value where only one of them converts it, such as an `int` in a `float64`
column."""


@st.composite
def cases(draw: st.DrawFn, *, ref: bool = False) -> Case:
    """Draw a schema and a valid record for it.

    Args:
        draw: Hypothesis's draw function.
        ref: Whether the schema must hold a `ref` column, as `descriptions`
            takes it.

    Returns:
        The case.
    """
    description = draw(descriptions(ref=ref))
    columns = columns_of(description)
    return Case(description, columns, draw(typed_records(columns)))


def fault_name(
    draw: st.DrawFn,
    case: Case,
    faults: Mapping[str, tuple[Callable[[Case], bool], object, str]],
    planted: str | None,
) -> str:
    """Choose the fault to plant in a case.

    Args:
        draw: Hypothesis's draw function.
        case: The case.
        faults: The faults, each with when it applies.
        planted: The name of the fault to plant, which must apply to the case,
            or `None` to draw one of those that apply.

    Returns:
        The name of the fault.
    """
    names = sorted(name for name, (applies, _, _) in faults.items() if applies(case))
    if planted is None:
        return draw(st.sampled_from(names))
    assert planted in names, f"{planted} does not apply to {case}"
    return planted


def plant_fault(
    draw: st.DrawFn,
    case: Case,
    faults: dict[str, RecordFault],
    planted: str | None = None,
) -> tuple[Record, str]:
    """Plant one fault in a case's record.

    Args:
        draw: Hypothesis's draw function.
        case: The case.
        faults: The faults to draw from; one that applies is planted.
        planted: The name of the fault to plant, or `None` to draw one.

    Returns:
        The record with the fault, and the condition that it gives.
    """
    _, plant, code = faults[fault_name(draw, case, faults, planted)]
    return plant(draw, case), code


@st.composite
def typed_record_cases(draw: st.DrawFn) -> tuple[Description, Record, str]:
    """Draw a schema and a typed record for it, with at most one fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The description, the record, and the condition that its fault gives,
        or `ACCEPTED`.
    """
    case = draw(cases())
    if draw(st.booleans()):
        return case.description, case.record, ACCEPTED
    return case.description, *plant_fault(draw, case, TYPED_FAULTS)


@given(typed_record_cases())
def test_record_hashes_agree(case: tuple[Description, Record, str]) -> None:
    """Both give a typed record one record hash, or reject it alike."""
    description, record, code = case
    agree(
        lambda: record_sha256(parse_schema(description), record),
        lambda: oracle_record_sha256(check_schema(description), record),
        code,
    )


type Members = list[tuple[str, str]]
"""The members of a carrier line: each key, and its value as JSON text."""


def write_value(draw: st.DrawFn, column: Column | None, value: object) -> str:
    """Write a typed value in its carrier form.

    Args:
        draw: Hypothesis's draw function.
        column: The value's column, or `None` for a reserved column that
            the description does not hold.
        value: The typed value.

    Returns:
        The JSON text of the value.
    """
    if value is None or column is None:
        return write_json(draw, untyped(value), LINE_SPACE)
    item_type = LIST_ITEM_TYPES.get(column.type_name)
    if item_type is not None and isinstance(value, list):
        item = Column(column.name, item_type, nullable=False, role=None)
        return (
            "[" + ",".join(write_value(draw, item, element) for element in value) + "]"
        )
    if column.type_name == "int" and type(value) is int:
        return str(value)
    if column.type_name == "date32" and type(value) is int:
        return write_string(draw, date_string(value))
    if column.type_name == "float64" and type(value) is float:
        return spell_float(draw, value)
    return write_json(draw, untyped(value), LINE_SPACE)


def carrier_members(
    draw: st.DrawFn, case: Case, record: Record, license_id: object
) -> Members:
    """Write a record as the members of a carrier line, in random order.

    Args:
        draw: Hypothesis's draw function.
        case: The schema of the record.
        record: The typed record.
        license_id: The value of `_license`.

    Returns:
        The members, `_license` among them.
    """
    by_name = {column.name: column for column in case.columns}
    members = [
        (name, write_value(draw, by_name.get(name), value))
        for name, value in record.items()
    ]
    members.append(("_license", write_json(draw, untyped(license_id), LINE_SPACE)))
    return draw(st.permutations(members))


def join_line(draw: st.DrawFn, members: Members) -> bytes:
    """Write members as one carrier line, with JSON whitespace around them.

    Args:
        draw: Hypothesis's draw function.
        members: The members.

    Returns:
        The line in UTF-8, without its linefeed. A lone surrogate in a key
        or a value is written as an escape.
    """
    space = st.text(" \t", max_size=2)
    body = ",".join(
        f"{draw(space)}{write_string(draw, key)}{draw(space)}:{value}"
        for key, value in members
    )
    end = draw(st.sampled_from(("", " ", "\r")))
    return (draw(space) + "{" + body + draw(space) + "}" + end).encode()


def _set_member(members: Members, name: str, text: str) -> Members:
    return [(key, text if key == name else value) for key, value in members]


type LineFault = tuple[
    Callable[[Case], bool], Callable[[st.DrawFn, Case, Members], bytes], str
]


def _member_text(
    kinds: tuple[str, ...], texts: tuple[str, ...]
) -> Callable[[st.DrawFn, Case, Members], bytes]:
    # A fault that writes one column of those types as text of another form.
    def plant(draw: st.DrawFn, case: Case, members: Members) -> bytes:
        column = draw(st.sampled_from(case.having(*kinds)))
        return join_line(
            draw, _set_member(members, column.name, draw(st.sampled_from(texts)))
        )

    return plant


def _license_member(
    values: st.SearchStrategy[JsonValue],
) -> Callable[[st.DrawFn, Case, Members], bytes]:
    # A fault that writes `_license` as one of the values.
    def plant(draw: st.DrawFn, _: Case, members: Members) -> bytes:
        text = write_json(draw, draw(values), LINE_SPACE)
        return join_line(draw, _set_member(members, "_license", text))

    return plant


def _insert(draw: st.DrawFn, line: bytes, bad: bytes) -> bytes:
    at = draw(st.integers(0, len(line)))
    return line[:at] + bad + line[at:]


LINE_FAULTS: dict[str, LineFault] = {
    "license absent": (
        lambda _: True,
        lambda draw, _, members: join_line(
            draw, [m for m in members if m[0] != "_license"]
        ),
        COLUMN_MISMATCH,
    ),
    "member twice": (
        lambda _: True,
        lambda draw, _, members: join_line(
            draw, [*members, draw(st.sampled_from(members))]
        ),
        COLUMN_MISMATCH,
    ),
    "not an object": (
        lambda _: True,
        lambda draw, *_: draw(
            st.sampled_from(
                (b"[]", b'"x"', b"1", b"true", b"false", b"null", b"[{}]", b"-0.5")
            )
        ),
        COLUMN_MISMATCH,
    ),
    "not JSON": (
        lambda _: True,
        lambda draw, _, members: draw(
            st.sampled_from(
                (
                    join_line(draw, members).rstrip(b" \r")[:-1],
                    join_line(draw, members) + b",",
                    b"{" + join_line(draw, members),
                    join_line(draw, members).replace(b":", b"=", 1),
                    b"{'a': 1}",
                    b"NaN",
                )
            )
        ),
        TYPE_MISMATCH,
    ),
    "license not a string": (
        lambda _: True,
        _license_member(st.none() | st.just(1) | st.just(1.5)),
        INVALID_VALUE,
    ),
    "bad license": (lambda _: True, _license_member(BAD_LICENSE_IDS), INVALID_VALUE),
    "byte-order mark": (
        lambda _: True,
        lambda draw, _, members: b"\xef\xbb\xbf" + join_line(draw, members),
        INVALID_UNICODE,
    ),
    "not UTF-8": (
        lambda _: True,
        lambda draw, _, members: _insert(
            draw,
            join_line(draw, members),
            draw(
                st.sampled_from(
                    (b"\xff", b"\xc0\xaf", b"\xed\xa0\x80", b"\xe2\x82", b"\x80")
                )
            ),
        ),
        INVALID_UNICODE,
    ),
    "number for text": (
        lambda case: bool(case.having("string", "date32", "bool")),
        _member_text(("string", "date32", "bool"), ("1", "0", "-2.5", "1e3")),
        TYPE_MISMATCH,
    ),
    "text for number": (
        lambda case: bool(case.having("int", "float64", "bool")),
        _member_text(("int", "float64", "bool"), ('"1"', '"1.5"', '"true"', '""')),
        TYPE_MISMATCH,
    ),
    "integer form": (
        lambda case: bool(case.having("int")),
        _member_text(("int",), ("5.0", "1e2", "-0", "1E0", "0.0", "-0.0")),
        TYPE_MISMATCH,
    ),
    "integer out of domain": (
        lambda case: bool(case.having("int")),
        _member_text(
            ("int",),
            (
                "9007199254740992",
                "-9007199254740992",
                "18446744073709551615",
                "9" * 5000,
            ),
        ),
        "canonical.integer_out_of_domain",
    ),
    "float overflow": (
        lambda case: bool(case.having("float64")),
        _member_text(("float64",), ("1e400", "-1e309", "9" * 400)),
        "canonical.float_not_finite",
    ),
    "bad date": (
        lambda case: bool(case.having("date32")),
        _member_text(
            ("date32",),
            (
                '"2021-02-30"',
                '"2021-9-29"',
                '"2021-09-29T00:00:00Z"',
                '"0000-01-01"',
                '""',
                '"10000-01-01"',
            ),
        ),
        "date.invalid",
    ),
    "object for value": (
        lambda _: True,
        _member_text(tuple(TYPE_NAMES), ("{}", '{"a":1}')),
        TYPE_MISMATCH,
    ),
    "null element": (
        lambda case: bool(case.having(*LIST_ITEM_TYPES)),
        _member_text(tuple(LIST_ITEM_TYPES), ("[null]",)),
        NULL_NOT_ALLOWED,
    ),
}
"""Each fault of the carrier itself, with when it applies and the condition
that it gives."""


def faulty_line(
    draw: st.DrawFn, case: Case, planted: str | None = None
) -> tuple[bytes, str]:
    """Write a case's record as a carrier line with one fault.

    The fault is one of the record (`RECORD_FAULTS`) or one of the line
    itself (`LINE_FAULTS`).

    Args:
        draw: Hypothesis's draw function.
        case: The case.
        planted: The name of the fault to plant, from either table, or `None`
            to draw one.

    Returns:
        The line without its linefeed, and the condition that its fault
        gives.
    """
    license_id = draw(LICENSE_IDS)
    of_record = draw(st.booleans()) if planted is None else planted in RECORD_FAULTS
    if of_record:
        record, code = plant_fault(draw, case, RECORD_FAULTS, planted)
        return join_line(draw, carrier_members(draw, case, record, license_id)), code
    members = carrier_members(draw, case, case.record, license_id)
    _, plant, code = LINE_FAULTS[fault_name(draw, case, LINE_FAULTS, planted)]
    return plant(draw, case, members), code


PLANTED = (pytest.param(None, id="drawn"), "bad id", "bad ref", "bad license")
"""The cases of the carrier tests, each with examples of its own. `None` draws
at most one fault of any kind; a name plants that fault of `RECORD_FAULTS` or
`LINE_FAULTS` in every example. So each run checks the `_id` grammar on `_id`
and on a `ref` column, and the license-ID grammar on `_license`, whatever
examples it draws."""

FILE_PLANTED = (*PLANTED, "duplicate id")
"""The cases of `PLANTED`, and one more for the test of whole files, which puts
two records with the same `_id` in every file: a fault that no single line can
hold."""


@st.composite
def carrier_line_cases(
    draw: st.DrawFn, planted: str | None = None
) -> tuple[Description, bytes, str]:
    """Draw a schema and one carrier line for it, with at most one fault.

    Args:
        draw: Hypothesis's draw function.
        planted: The name of a fault to plant, as `PLANTED` gives it, or
            `None` to draw at most one fault.

    Returns:
        The description, the line without its linefeed, and the condition
        that its fault gives, or `ACCEPTED`.
    """
    case = draw(cases(ref=planted == "bad ref"))
    if planted is not None or draw(st.booleans()):
        return case.description, *faulty_line(draw, case, planted)
    members = carrier_members(draw, case, case.record, draw(LICENSE_IDS))
    return case.description, join_line(draw, members), ACCEPTED


def product_line(
    description: Description, line: bytes
) -> tuple[dict[str, JsonValue], str, str]:
    """Read one carrier line through provsnap.

    Args:
        description: The schema description.
        line: The line, without its linefeed.

    Returns:
        The record object, the record hash, and `_license`.
    """
    schema = parse_schema(description)
    record = parse_carrier_line(schema, line)
    return (
        record_object(schema, record),
        record_sha256(schema, record),
        str(record["_license"]),
    )


def oracle_line(
    description: Description, line: bytes
) -> tuple[dict[str, object], str, str]:
    """Read one carrier line through the verifier.

    Args:
        description: The schema description.
        line: The line, without its linefeed.

    Returns:
        The record object, the record hash, and `_license`.
    """
    carrier = load_carrier(text_from_file(line))
    hashed = carrier_record(check_schema(description), carrier)
    return (
        hashed,
        digest(jcs(hashed)),
        str(cast("dict[str, object]", carrier)["_license"]),
    )


@pytest.mark.parametrize("planted", PLANTED)
@given(data=st.data())
def test_carrier_lines_agree(planted: str | None, data: st.DataObject) -> None:
    """Both read a carrier line as one record, or reject it alike."""
    description, line, code = data.draw(carrier_line_cases(planted))
    agree(
        lambda: product_line(description, line),
        lambda: oracle_line(description, line),
        code,
    )


@st.composite
def carrier_files(
    draw: st.DrawFn, planted: str | None = None
) -> tuple[Description, bytes, str]:
    """Draw a schema and a whole carrier file for it, with at most one fault.

    Args:
        draw: Hypothesis's draw function.
        planted: The name of a fault to plant, as `FILE_PLANTED` gives it:
            `duplicate id` gives two records one `_id`, and any other name
            is planted in one line. `None` draws at most one fault.

    Returns:
        The description, the file, and the condition that its fault gives, or
        `ACCEPTED`.
    """
    description = draw(descriptions(ref=planted == "bad ref"))
    columns = columns_of(description)
    kinds = ("none", "line", "line", "duplicate id", "no final line feed", "blank line")
    if planted is None:
        fault = draw(st.sampled_from(kinds))
    else:
        fault = "duplicate id" if planted == "duplicate id" else "line"
    least = {"line": 1, "duplicate id": 2, "no final line feed": 1}.get(fault, 0)
    records = draw(
        st.lists(
            typed_records(columns),
            min_size=least,
            max_size=6,
            unique_by=lambda record: record["_id"],
        )
    )
    lines = [
        join_line(
            draw,
            carrier_members(
                draw, Case(description, columns, record), record, draw(LICENSE_IDS)
            ),
        )
        for record in records
    ]
    code = ACCEPTED
    if fault == "line":
        at = draw(st.integers(0, len(records) - 1))
        case = Case(description, columns, records[at])
        lines[at], code = faulty_line(draw, case, planted)
    elif fault == "duplicate id":
        twin = records[0] | {"_id": records[1]["_id"]}
        lines[0] = join_line(
            draw,
            carrier_members(
                draw, Case(description, columns, twin), twin, draw(LICENSE_IDS)
            ),
        )
        code = "record.duplicate_id"
    elif fault == "blank line":
        lines.insert(
            draw(st.integers(0, len(lines))),
            draw(st.sampled_from((b"", b" ", b"\t\r", b"\r"))),
        )
        code = TYPE_MISMATCH
    data = b"".join(line + b"\n" for line in lines)
    if fault == "no final line feed":
        return description, data[:-1], TYPE_MISMATCH
    return description, data, code


def product_file(description: Description, data: bytes) -> dict[str, object]:
    """Recompute a carrier file's record set through provsnap.

    Args:
        description: The schema description.
        data: The carrier file.

    Returns:
        The record count, the schema hash, both roots, the license counts,
        and the record-set digest.
    """
    schema = parse_schema(description)
    records = parse_carrier_file(schema, data)
    root = data_root(
        [(record["_id"], record_sha256(schema, record)) for record in records]
    )
    licenses = license_root([(record["_id"], record["_license"]) for record in records])
    counts = Counter(str(record["_license"]) for record in records)
    return {
        "records": len(records),
        "schema_sha256": schema.sha256,
        "root_sha256": root,
        "license_root_sha256": licenses,
        "licenses": dict(sorted(counts.items())),
        "record_set_digest": record_set_digest(root, schema.sha256, licenses),
    }


def oracle_file(description: Description, data: bytes) -> dict[str, object]:
    """Recompute a carrier file's record set through the verifier.

    Args:
        description: The schema description.
        data: The carrier file.

    Returns:
        What `product_file` returns.
    """
    found = recompute_record_set(RecordSetInput(description, read_json_lines(data)))
    return {
        key: value
        for key, value in found.items()
        if key not in {"described", "problems"}
    }


@pytest.mark.parametrize("planted", FILE_PLANTED)
@given(data=st.data())
def test_carrier_files_agree(planted: str | None, data: st.DataObject) -> None:
    """Both give a carrier file one count, both roots, and one digest."""
    description, carrier, code = data.draw(carrier_files(planted))
    agree(
        lambda: product_file(description, carrier),
        lambda: oracle_file(description, carrier),
        code,
    )
