# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for column names, schema descriptions, roles, and the schema hash.

Covers "Columns and Names" and "Schema Description and the `schema_sha256` Digest"
in the lock specification (`docs/spec/lock-v1.md`), and ADR 0021.
"""

import pytest
from exact_errors import raises_exactly

from provsnap._core.canonical import JsonValue, canonical_json, digest
from provsnap._core.errors import (
    DuplicateColumnNameError,
    InvalidColumnNameError,
    InvalidFieldError,
    InvalidUnicodeError,
    MissingSchemaError,
    RoleRuleError,
)
from provsnap._core.schema import (
    ROLES,
    DigestPointers,
    Field,
    check_column_name,
    check_unique_names,
    parse_schema,
    schema_sha256,
)

FieldObject = dict[str, JsonValue]


def _field(
    name: str,
    type_name: str = "string",
    *,
    nullable: bool = True,
    hashed: bool = True,
    role: str | None = None,
    **members: JsonValue,
) -> FieldObject:
    return {
        "name": name,
        "type": type_name,
        "nullable": nullable,
        "hashed": hashed,
        "role": role,
        **members,
    }


def _id() -> FieldObject:
    return _field("_id", nullable=False, role="key")


def _public_on() -> FieldObject:
    return _field(
        "_public_on",
        "date32",
        role="date.public",
        basis="release date",
        bound="exact",
        accession=True,
    )


def _precision() -> FieldObject:
    return _field("_public_precision", nullable=False)


def _description(*extra: FieldObject) -> dict[str, JsonValue]:
    return {"fields": [_id(), _public_on(), _precision(), *extra]}


def _sequence_columns() -> list[FieldObject]:
    return [
        _field("sequence", nullable=False, role="sequence.protein"),
        _field(
            "sequence_sha256",
            nullable=False,
            role="sequence.digest",
            digest_of="sequence",
            molecule_type_column="molecule_type",
        ),
        _field("length", "int", nullable=False, hashed=False),
        _field("molecule_type", nullable=False),
        _field("taxon_ids", "list<int>", role="taxon"),
    ]


def _replaced(
    columns: list[FieldObject], name: str, **changes: JsonValue
) -> list[FieldObject]:
    return [
        {**column, **changes} if column["name"] == name else column
        for column in columns
    ]


@pytest.mark.parametrize("name", ["a", "_", "_id", "a1_b", "a" * 64, "_license"])
def test_a_column_name_matches_the_grammar(name: str) -> None:
    """Lowercase ASCII, digits, and underscores, up to 64 characters."""
    assert check_column_name(name) is name


@pytest.mark.parametrize(
    "name", ["", "a" * 65, "A", "Title2", "1a", "a-b", "a b", "a\n", "caf\xe9", 1]
)
def test_a_name_outside_the_grammar_is_invalid(name: object) -> None:
    """Anything else, a non-string included, is not a column name."""
    message = f"{name!r} is not a column name: a-z or _, then up to 63 of a-z, 0-9, _"
    with raises_exactly(InvalidColumnNameError, message):
        check_column_name(name)


def test_column_names_are_unique() -> None:
    """A repeated name fails, wherever it repeats."""
    check_unique_names(["a", "b", "c"])
    check_unique_names([])
    with raises_exactly(DuplicateColumnNameError, "two columns are named 'b'"):
        check_unique_names(["a", "b", "c", "b"])


def test_a_description_is_sorted_and_hashed() -> None:
    """The fields sort by name, and the hash is that of the sorted form."""
    title = _field("title")
    schema = parse_schema({"fields": [title, _precision(), _public_on(), _id()]})
    assert [field.name for field in schema.fields] == [
        "_id",
        "_public_on",
        "_public_precision",
        "title",
    ]
    description = schema.description
    assert description == {"fields": [_id(), _public_on(), _precision(), title]}
    assert schema.sha256 == digest(canonical_json(description))
    assert schema_sha256(_description(title)) == schema.sha256


def test_the_fields_are_checked_values() -> None:
    """Each field keeps its name, type, flags, and role."""
    schema = parse_schema(_description(_field("n", "list<int>", hashed=False)))
    assert schema.fields[3] == Field("n", "list<int>", True, False, None)  # noqa: FBT003 - a dataclass's fields, in order
    assert schema.fields[0] == Field("_id", "string", False, True, "key")  # noqa: FBT003 - a dataclass's fields, in order


def test_the_description_is_a_copy() -> None:
    """A later change to the input changes neither the description nor the hash."""
    given = _description(_field("title"))
    schema = parse_schema(given)
    before = canonical_json(schema.description)
    fields = given["fields"]
    assert isinstance(fields, list)
    fields.append(_field("extra"))
    first = fields[0]
    assert isinstance(first, dict)
    first["name"] = "_changed"
    assert canonical_json(schema.description) == before


def test_the_description_cannot_be_changed_through_the_schema() -> None:
    """Each read is a fresh copy of the canonical bytes, which the hash covers."""
    schema = parse_schema(_description(_field("title")))
    description = schema.description
    description["fields"] = []
    assert schema.description != description
    assert schema.canonical == canonical_json(schema.description)
    assert schema.sha256 == digest(schema.canonical)


def test_a_missing_description_is_never_guessed() -> None:
    """No description is its own error."""
    with raises_exactly(MissingSchemaError, "the record set has no schema description"):
        parse_schema(None)


@pytest.mark.parametrize(
    "description",
    [[], "fields", {}, {"fields": [], "extra": 1}, {"Fields": []}],
)
def test_a_description_is_an_object_with_one_member(description: JsonValue) -> None:
    """Exactly the member fields."""
    message = "a schema description is an object whose one member is fields"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(description)


def test_the_fields_are_an_array() -> None:
    """An object of fields is not a description."""
    with raises_exactly(
        InvalidFieldError, "the fields of a schema description are an array"
    ):
        parse_schema({"fields": {"_id": _id()}})


@pytest.mark.parametrize("member", ["name", "type", "nullable", "hashed", "role"])
def test_a_field_has_the_five_base_members(member: str) -> None:
    """Each of the five is required."""
    field = _field("title")
    del field[member]
    message = "a field is an object with name, type, nullable, hashed, and role"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(field))


def test_a_field_is_an_object() -> None:
    """A name alone is not a field."""
    message = "a field is an object with name, type, nullable, hashed, and role"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(["title"]))  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("name", ["_score", "_license", "_record_sha256", "_"])
def test_a_reserved_name_is_never_described(name: str) -> None:
    """Only _id, _public_on, and _public_precision start with an underscore."""
    message = (
        f"{name} is reserved: a description holds no column that starts with _"
        " except _id, _public_on, and _public_precision"
    )
    with raises_exactly(InvalidColumnNameError, message):
        parse_schema(_description(_field(name)))


def test_a_field_name_follows_the_grammar() -> None:
    """The name is checked as a column name."""
    message = (
        "'mol-weight' is not a column name: a-z or _, then up to 63 of a-z, 0-9, _"
    )
    with raises_exactly(InvalidColumnNameError, message):
        parse_schema(_description(_field("mol-weight")))


@pytest.mark.parametrize(
    ("value", "shown"), [("float32", "'float32'"), ("INT", "'INT'"), (1, "1")]
)
def test_a_field_type_is_one_of_the_ten_names(value: JsonValue, shown: str) -> None:
    """Spelled exactly."""
    message = f"score: {shown} is not one of the ten type names"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description({**_field("score"), "type": value}))


@pytest.mark.parametrize(("member", "value"), [("nullable", "yes"), ("hashed", 1)])
def test_the_flags_are_booleans(member: str, value: JsonValue) -> None:
    """Nullable and hashed take true or false only."""
    message = "score: nullable and hashed are booleans"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description({**_field("score"), member: value}))


@pytest.mark.parametrize(
    ("value", "shown"), [("measurement", "'measurement'"), (1, "1"), ("", "''")]
)
def test_a_role_is_in_the_closed_vocabulary(value: JsonValue, shown: str) -> None:
    """A role is a known string, or null."""
    message = f"score: {shown} is not a role"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description({**_field("score"), "role": value}))


@pytest.mark.parametrize(
    ("field", "role"),
    [
        (_field("score", unit="1"), "None"),
        (_field("score", role="property", method="m"), "'property'"),
        (_field("score", role="property", unit="1", method="m", extra=1), "'property'"),
        (_field("entry", role="ref"), "'ref'"),
    ],
)
def test_a_field_has_exactly_the_members_of_its_role(
    field: FieldObject, role: str
) -> None:
    """Missing and extra members both fail."""
    message = f"{field['name']}: the members of the field do not fit the role {role}"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(field))


def test_each_role_with_its_members_is_accepted() -> None:
    """Every role parses with its members."""
    schema = parse_schema(
        _description(
            _field("entry", role="ref", ref_to="rcsb.entries"),
            _field("entries", "list<string>", role="ref", ref_to="rcsb.entries"),
            _field("smiles", role="molecule.smiles"),
            _field("inchi", role="molecule.inchi"),
            _field("inchikey", role="molecule.inchikey"),
            _field("dna", role="sequence.nucleotide"),
            _field("polymer", role="sequence.polymer"),
            _field("file", role="structure.file"),
            _field(
                "deposited", "date32", role="date.deposited", basis="b", bound="exact"
            ),
            _field(
                "modified",
                "date32",
                role="date.modified",
                basis="b",
                bound="lower_bound",
            ),
            _field("mass", "float64", role="property", unit="Da", method="m"),
            _field("count", "int", role="property", unit="1", method="m"),
            _field("text", role="property", unit="1", method="m"),
            _field("taxon", "int", role="taxon"),
            _field("taxa", "list<int>", role="taxon"),
        )
    )
    assert len(schema.fields) == 18
    assert {field.role for field in schema.fields} == ROLES.keys() - {
        "sequence.digest",
        "sequence.protein",
    }


@pytest.mark.parametrize(
    ("member", "value", "rule"),
    [
        ("accession", "yes", "a boolean"),
        ("accession", None, "a boolean"),
        ("bound", "upper", "exact or lower_bound"),
        ("bound", ["exact"], "exact or lower_bound"),
        ("basis", "", "a non-empty string"),
        ("basis", 1, "a non-empty string"),
    ],
)
def test_the_attributes_of_a_date_are_checked(
    member: str, value: JsonValue, rule: str
) -> None:
    """`basis`, `bound`, and `accession` each have their form."""
    field = {**_public_on(), member: value}
    message = f"_public_on: {member} must be {rule}, not {value!r}"
    with raises_exactly(InvalidFieldError, message):
        parse_schema({"fields": [_id(), field, _precision()]})


@pytest.mark.parametrize(
    ("member", "value"), [("unit", ""), ("method", 0), ("unit", None)]
)
def test_the_attributes_of_a_property_are_non_empty_strings(
    member: str, value: JsonValue
) -> None:
    """Unit and method are text."""
    field = {**_field("mass", "float64", role="property", unit="Da", method="m")}
    field[member] = value
    message = f"mass: {member} must be a non-empty string, not {value!r}"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(field))


@pytest.mark.parametrize("value", ["entries", "rcsb.Entries", "rcsb.", 1])
def test_ref_to_is_a_record_set_name(value: JsonValue) -> None:
    """<source id>.<short name>."""
    message = f"entry: ref_to must be a record-set name, not {value!r}"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(_field("entry", role="ref", ref_to=value)))


def test_an_attribute_string_is_a_valid_string() -> None:
    """A surrogate in an attribute fails as invalid Unicode."""
    field = _field("mass", "float64", role="property", unit="Da", method="\udfff")
    message = "U+DFFF is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, message):
        parse_schema(_description(field))


@pytest.mark.parametrize(
    ("member", "value"),
    [("digest_of", 1), ("molecule_type_column", None), ("digest_of", ["sequence"])],
)
def test_a_pointer_is_the_name_of_a_field(member: str, value: JsonValue) -> None:
    """`digest_of` and `molecule_type_column` are strings."""
    columns = _replaced(_sequence_columns(), "sequence_sha256", **{member: value})
    message = f"sequence_sha256: {member} must be the name of a field, not {value!r}"
    with raises_exactly(InvalidFieldError, message):
        parse_schema(_description(*columns))


def test_a_pointer_is_a_valid_string() -> None:
    """A surrogate in a pointer fails as invalid Unicode."""
    columns = _replaced(_sequence_columns(), "sequence_sha256", digest_of="\ud800")
    message = "U+D800 is a surrogate code point, not a Unicode scalar value"
    with raises_exactly(InvalidUnicodeError, message):
        parse_schema(_description(*columns))


def test_two_fields_may_not_share_a_name() -> None:
    """The duplicate is named."""
    with raises_exactly(DuplicateColumnNameError, "two columns are named 'title'"):
        parse_schema(_description(_field("title"), _field("title", "int")))


KEY_RULE = (
    "the schema needs exactly one field _id, with type string, nullable False,"
    " hashed True, and role key"
)
DATE_RULE = (
    "the schema needs exactly one field _public_on, with type date32, nullable"
    " True, hashed True, and role date.public"
)
PRECISION_RULE = (
    "the schema needs exactly one field _public_precision, with type string,"
    " nullable False, hashed True, and role None"
)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ([_public_on(), _precision()], KEY_RULE),
        ([{**_id(), "role": None}, _public_on(), _precision()], KEY_RULE),
        ([{**_id(), "hashed": False}, _public_on(), _precision()], KEY_RULE),
        ([{**_id(), "nullable": True}, _public_on(), _precision()], KEY_RULE),
        (
            [
                _id(),
                _field("accession", nullable=False, role="key"),
                _public_on(),
                _precision(),
            ],
            KEY_RULE,
        ),
        ([_id(), _precision()], DATE_RULE),
        ([_id(), {**_public_on(), "nullable": False}, _precision()], DATE_RULE),
        ([_id(), {**_public_on(), "hashed": False}, _precision()], DATE_RULE),
        (
            [_id(), _public_on(), _precision(), {**_public_on(), "name": "released"}],
            DATE_RULE,
        ),
        ([_id(), _public_on()], PRECISION_RULE),
        ([_id(), _public_on(), {**_precision(), "nullable": True}], PRECISION_RULE),
        ([_id(), _public_on(), {**_precision(), "hashed": False}], PRECISION_RULE),
        (
            [_id(), _public_on(), {**_precision(), "type": "list<string>"}],
            PRECISION_RULE,
        ),
    ],
)
def test_the_reserved_fields_are_fixed(fields: list[JsonValue], message: str) -> None:
    """`_id`, `_public_on`, and `_public_precision` each have their fixed form."""
    with raises_exactly(RoleRuleError, message):
        parse_schema({"fields": fields})


@pytest.mark.parametrize(
    ("field", "message"),
    [
        (
            _field("mass", "date32", role="property", unit="1", method="m"),
            "mass: the role property allows no date32",
        ),
        (
            _field("smiles", "int", role="molecule.smiles"),
            "smiles: the role molecule.smiles allows no int",
        ),
        (
            _field("taxa", "list<string>", role="taxon"),
            "taxa: the role taxon allows no list<string>",
        ),
        (
            _field("born", "string", role="date.deposited", basis="b", bound="exact"),
            "born: the role date.deposited allows no string",
        ),
        (
            _field("entry", "list<int>", role="ref", ref_to="rcsb.entries"),
            "entry: the role ref allows no list<int>",
        ),
    ],
)
def test_a_role_allows_only_its_types(field: FieldObject, message: str) -> None:
    """A field's type is one that the role table allows for its role."""
    with raises_exactly(RoleRuleError, message):
        parse_schema(_description(field))


SEQUENCE_RULE = (
    "string, nullable False, hashed True, and role sequence.nucleotide or"
    " sequence.polymer or sequence.protein"
)


DIGEST_RULE = (
    "a sequence record set has one sequence.digest field, sequence_sha256, with"
    " type string, nullable False, hashed True, digest_of sequence, and"
    " molecule_type_column molecule_type"
)


def test_a_sequence_record_set_has_the_core_columns() -> None:
    """The five core columns, with any role a sequence column may have."""
    for role in ("sequence.protein", "sequence.nucleotide", "sequence.polymer"):
        columns = _replaced(_sequence_columns(), "sequence", role=role)
        schema = parse_schema(_description(*columns))
        (digest_field,) = [f for f in schema.fields if f.name == "sequence_sha256"]
        assert digest_field.digest_pointers == DigestPointers(
            "sequence", "molecule_type"
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "seq_digest"},
        {"digest_of": "other"},
        {"molecule_type_column": "kind"},
        {"nullable": True},
        {"hashed": False},
    ],
)
def test_the_digest_field_is_fixed(changes: dict[str, JsonValue]) -> None:
    """One digest field, named `sequence_sha256`, that names the core columns."""
    columns = [*_sequence_columns(), _field("other", role="sequence.protein")]
    columns.append(_field("kind", nullable=False))
    if "name" in changes:
        columns = [c for c in columns if c["name"] != "sequence_sha256"]
        columns.append({**_sequence_columns()[1], **changes})
    else:
        columns = _replaced(columns, "sequence_sha256", **changes)
    with raises_exactly(RoleRuleError, DIGEST_RULE):
        parse_schema(_description(*columns))


def test_a_sequence_record_set_has_one_digest_field() -> None:
    """A second digest field fails, even one that names the same columns."""
    second = {**_sequence_columns()[1], "name": "sequence_sha256_2"}
    with raises_exactly(RoleRuleError, DIGEST_RULE):
        parse_schema(_description(*_sequence_columns(), second))


@pytest.mark.parametrize(
    ("name", "changes", "rule"),
    [
        (
            "sequence",
            {"role": None},
            SEQUENCE_RULE,
        ),
        (
            "sequence",
            {"nullable": True},
            SEQUENCE_RULE,
        ),
        (
            "length",
            {"hashed": True},
            "int, nullable False, hashed False, and role None",
        ),
        (
            "length",
            {"type": "float64"},
            "int, nullable False, hashed False, and role None",
        ),
        (
            "length",
            {"nullable": True},
            "int, nullable False, hashed False, and role None",
        ),
        (
            "molecule_type",
            {"hashed": False},
            "string, nullable False, hashed True, and role None",
        ),
        (
            "molecule_type",
            {"role": "property", "unit": "1", "method": "m"},
            "string, nullable False, hashed True, and role None",
        ),
        (
            "taxon_ids",
            {"nullable": False},
            "list<int>, nullable True, hashed True, and role taxon",
        ),
        (
            "taxon_ids",
            {"role": None},
            "list<int>, nullable True, hashed True, and role taxon",
        ),
        (
            "taxon_ids",
            {"type": "int"},
            "list<int>, nullable True, hashed True, and role taxon",
        ),
    ],
)
def test_the_core_columns_are_fixed(
    name: str, changes: dict[str, JsonValue], rule: str
) -> None:
    """Each core column has its type, flags, and role."""
    columns = _replaced(_sequence_columns(), name, **changes)
    message = f"a sequence record set needs the column {name}, with type {rule}"
    with raises_exactly(RoleRuleError, message):
        parse_schema(_description(*columns))


@pytest.mark.parametrize("name", ["sequence", "length", "molecule_type", "taxon_ids"])
def test_a_core_column_is_required(name: str) -> None:
    """None of the five may be left out."""
    columns = [c for c in _sequence_columns() if c["name"] != name]
    with pytest.raises(RoleRuleError) as caught:
        parse_schema(_description(*columns))
    assert str(caught.value).startswith(
        f"a sequence record set needs the column {name},"
    )


def test_a_schema_without_a_digest_needs_no_core_columns() -> None:
    """A sequence column alone does not make a sequence record set."""
    schema = parse_schema(_description(_field("sequence", role="sequence.protein")))
    assert schema.fields[-1].digest_pointers is None
