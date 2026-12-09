# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The constants of the pure core, against the tables of lock version 1.

Covers the tables and grammars of "Encodings", "The Value Mapping", "Record Hash",
"Schema Description and the `schema_sha256` Digest", and "The Sequence Digest" in
the lock specification (`docs/spec/lock-v1.md`).
The mutation tester changes code inside functions only, so a constant at the
top of a module is checked here instead. Each enumeration is compared with
the specification's list, so that a member added or dropped fails. Each
grammar is probed over every ASCII character at every position and at each
end of its length range.
"""

import string
from collections.abc import Callable, Sequence

import pytest
from exact_errors import raises_exactly

from provsnap._core import artifacts, canonical, dates, json_text, sequences, values
from provsnap._core.canonical import JsonValue, is_digest_string
from provsnap._core.errors import (
    InvalidColumnNameError,
    InvalidDateError,
    InvalidFieldError,
    InvalidRecordIdError,
    InvalidUnicodeError,
    NestingTooDeepError,
    ProvsnapError,
    RoleRuleError,
    TypeMismatchError,
)
from provsnap._core.license_ids import LICENSE_ID, is_license_id
from provsnap._core.records import check_record_id, record_id_component
from provsnap._core.schema import (
    _BASE_MEMBERS,
    _BOUNDS,
    _MEMBER_RULES,
    _POINTERS,
    _RESERVED_FIELDS,
    _SEQUENCE_COLUMNS,
    _SEQUENCE_DIGEST,
    COLUMN_NAME,
    DESCRIBED_RESERVED_COLUMNS,
    RECORD_SET_NAME,
    ROLES,
    SEQUENCE_ROLES,
    UNDESCRIBED_RESERVED_COLUMNS,
    DigestPointers,
    Field,
    check_column_name,
    parse_schema,
)
from provsnap._core.sequences import MOLECULE_TYPES, canonical_sequence
from provsnap._core.values import (
    LIST_ITEM_TYPES,
    SCALAR_TYPES,
    TYPE_NAMES,
    check_timestamp_string,
    float64_from_decimal_text,
    int_from_integer_text,
    parse_date_string,
)

ASCII = [chr(code) for code in range(128)]
LOWER = set(string.ascii_lowercase)
UPPER = set(string.ascii_uppercase)
DIGITS = set(string.digits)
PRINTABLE = {chr(code) for code in range(0x21, 0x7F)}


class _RefusedError(Exception):
    """The rejection of a grammar that a test checks with a function of its own."""


def _accepts(
    check: Callable[[str], object],
    text: str,
    refusal: type[Exception] = _RefusedError,
) -> bool:
    # Only the condition of the grammar counts as a rejection: any other error
    # escapes and fails the test.
    try:
        check(text)
    except Exception as error:
        if type(error) is not refusal:
            raise
        return False
    return True


def _alphabet(
    check: Callable[[str], object],
    template: str,
    refusal: type[Exception] = _RefusedError,
) -> set[str]:
    return {
        character
        for character in ASCII
        if _accepts(check, template.replace("#", character, 1), refusal)
    }


def _parses(fields: Sequence[JsonValue], refusal: type[ProvsnapError]) -> bool:
    # Only the condition of the rule under test counts as a rejection.
    description: JsonValue = {"fields": list(fields)}
    try:
        parse_schema(description)
    except ProvsnapError as error:
        if type(error) is not refusal:
            raise
        return False
    return True


def test_the_type_vocabulary_is_closed() -> None:
    """Exactly the ten type names of the lock specification."""
    assert SCALAR_TYPES == ("bool", "int", "float64", "string", "date32")
    assert LIST_ITEM_TYPES == {
        "list<bool>": "bool",
        "list<int>": "int",
        "list<float64>": "float64",
        "list<string>": "string",
        "list<date32>": "date32",
    }
    assert {*SCALAR_TYPES, *LIST_ITEM_TYPES} == TYPE_NAMES


ROLE_TABLE: dict[str | None, tuple[set[str], set[str]]] = {
    None: (set(TYPE_NAMES), set()),
    "key": ({"string"}, set()),
    "ref": ({"string", "list<string>"}, {"ref_to"}),
    "molecule.smiles": ({"string"}, set()),
    "molecule.inchi": ({"string"}, set()),
    "molecule.inchikey": ({"string"}, set()),
    "sequence.protein": ({"string"}, set()),
    "sequence.nucleotide": ({"string"}, set()),
    "sequence.polymer": ({"string"}, set()),
    "sequence.digest": ({"string"}, {"digest_of", "molecule_type_column"}),
    "structure.file": ({"string"}, set()),
    "date.public": ({"date32"}, {"basis", "bound", "accession"}),
    "date.deposited": ({"date32"}, {"basis", "bound"}),
    "date.modified": ({"date32"}, {"basis", "bound"}),
    "property": ({"int", "float64", "string"}, {"unit", "method"}),
    "taxon": ({"int", "list<int>"}, set()),
}
"""The roles with their types and their members, as "Roles" and
"Field Attributes" in the lock specification give them."""


def test_the_roles_are_those_of_the_specification() -> None:
    """Every role, its allowed types, and its additional members."""
    assert {
        role: (set(entry.types), set(entry.members)) for role, entry in ROLES.items()
    } == ROLE_TABLE


MEMBER_VALUES: dict[str, JsonValue] = {
    "ref_to": "rcsb.entries",
    "digest_of": "x",
    "molecule_type_column": "x",
    "basis": "b",
    "bound": "exact",
    "accession": True,
    "unit": "1",
    "method": "m",
}


def _field_with(role: str | None, type_name: str) -> dict[str, JsonValue]:
    members = {member: MEMBER_VALUES[member] for member in ROLE_TABLE[role][1]}
    return {
        "name": "column",
        "type": type_name,
        "nullable": True,
        "hashed": True,
        "role": role,
        **members,
    }


BASE: list[dict[str, JsonValue]] = [
    {"name": "_id", "type": "string", "nullable": False, "hashed": True, "role": "key"},
    {
        "name": "_public_on",
        "type": "date32",
        "nullable": True,
        "hashed": True,
        "role": "date.public",
        "basis": "b",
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
]


@pytest.mark.parametrize(
    "role",
    [
        role
        for role in ROLE_TABLE
        if role not in {"key", "date.public", "sequence.digest"}
    ],
)
@pytest.mark.parametrize("type_name", sorted(TYPE_NAMES))
def test_every_role_against_every_type(role: str | None, type_name: str) -> None:
    """A field parses exactly when its role allows its type."""
    allowed = type_name in ROLE_TABLE[role][0]
    assert _parses([*BASE, _field_with(role, type_name)], RoleRuleError) is allowed


SEQUENCE_FIELDS: list[dict[str, JsonValue]] = [
    *BASE,
    {"name": "length", "type": "int", "nullable": False, "hashed": False, "role": None},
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


@pytest.mark.parametrize("type_name", sorted(TYPE_NAMES))
@pytest.mark.parametrize(
    ("role", "position"),
    [("key", 0), ("date.public", 1), ("sequence.digest", 6)],
)
def test_the_roles_of_fixed_columns_against_every_type(
    role: str, position: int, type_name: str
) -> None:
    """`key`, `date.public`, and `sequence.digest` take one type each.

    Each of them belongs to one column, so the column is given each type in
    turn: `_id`, `_public_on`, and the digest of a sequence record set.
    """
    fields = [dict(field) for field in SEQUENCE_FIELDS]
    assert fields[position]["role"] == role
    fields[position]["type"] = type_name
    assert _parses(fields, RoleRuleError) is (type_name in ROLE_TABLE[role][0])


def test_the_member_sets_are_those_of_the_field_attributes() -> None:
    """The base members, the pointers, the bounds, and each attribute's rule."""
    assert {"name", "type", "nullable", "hashed", "role"} == _BASE_MEMBERS
    assert {"digest_of", "molecule_type_column"} == _POINTERS
    assert _BOUNDS == ("exact", "lower_bound")
    assert set(_MEMBER_RULES) == {
        "unit",
        "method",
        "basis",
        "bound",
        "accession",
        "ref_to",
    }


@pytest.mark.parametrize("bound", ["exact", "lower_bound", "upper_bound", "Exact", ""])
def test_only_the_two_bounds_are_accepted(bound: str) -> None:
    """One extra member of the enumeration would let a third value through."""
    field = {**BASE[1], "bound": bound}
    assert _parses([BASE[0], field, BASE[2]], InvalidFieldError) is (
        bound in {"exact", "lower_bound"}
    )


def test_the_reserved_columns_are_those_of_the_specification() -> None:
    """Three described and six undescribed reserved columns."""
    assert DESCRIBED_RESERVED_COLUMNS == ("_id", "_public_on", "_public_precision")
    assert {
        "_source",
        "_release",
        "_artifact",
        "_license",
        "_license_rule",
        "_record_sha256",
    } == UNDESCRIBED_RESERVED_COLUMNS
    assert [field.name for field in _RESERVED_FIELDS] == list(
        DESCRIBED_RESERVED_COLUMNS
    )
    assert (
        Field("_id", "string", False, True, "key"),  # noqa: FBT003 - the dataclass's fields, in order
        Field("_public_on", "date32", True, True, "date.public"),  # noqa: FBT003 - the dataclass's fields, in order
        Field("_public_precision", "string", False, True, None),  # noqa: FBT003 - the dataclass's fields, in order
    ) == _RESERVED_FIELDS


def test_the_sequence_core_shape_is_that_of_sequence_record_sets() -> None:
    """The five core columns, with their types, flags, and roles."""
    assert {"sequence.protein", "sequence.nucleotide", "sequence.polymer"} == (
        SEQUENCE_ROLES
    )
    assert (
        Field(
            "sequence_sha256",
            "string",
            nullable=False,
            hashed=True,
            role="sequence.digest",
            digest_pointers=DigestPointers("sequence", "molecule_type"),
        )
        == _SEQUENCE_DIGEST
    )
    assert (
        ("sequence", "string", False, True, SEQUENCE_ROLES),
        ("length", "int", False, False, frozenset({None})),
        ("molecule_type", "string", False, True, frozenset({None})),
        ("taxon_ids", "list<int>", True, True, frozenset({"taxon"})),
    ) == _SEQUENCE_COLUMNS


def test_the_record_enumerations_are_closed() -> None:
    """The molecule types of the join key. The precisions are in test_dates."""
    assert MOLECULE_TYPES == ("protein", "dna", "rna", "na_hybrid", "other")


def test_the_numeric_constants_are_those_of_the_specification() -> None:
    """The integer domain, the nesting limit, the digest prefix, and the calendar."""
    assert canonical.MAX_INTEGER == 9007199254740991
    assert canonical.MAX_NESTING == 32
    assert canonical.DIGEST_PREFIX == "sha256:"
    assert artifacts.GZIP_MAGIC == b"\x1f\x8b"
    assert values.FIRST_DAY == -719162
    assert values.LAST_DAY == 2932896
    assert dates._DECEMBER == 12  # noqa: SLF001 - a constant under test


def test_the_json_text_constants_are_those_of_rfc_8259() -> None:
    """JSON whitespace inside a line, and the four structural brackets."""
    assert json_text._JSON_WHITESPACE == b" \t\r"  # noqa: SLF001 - a constant under test
    assert {"[", "{"} == json_text._OPENING  # noqa: SLF001 - a constant under test
    assert {"]", "}"} == json_text._CLOSING  # noqa: SLF001 - a constant under test
    assert {"int", "float64"} == json_text._NUMBER_TYPES  # noqa: SLF001 - a constant under test


def test_the_gzip_flags_are_those_of_rfc_1952() -> None:
    """The four optional fields and the three reserved bits."""
    assert (artifacts._FHCRC, artifacts._FEXTRA) == (0x02, 0x04)  # noqa: SLF001 - constants under test
    assert (artifacts._FNAME, artifacts._FCOMMENT) == (0x08, 0x10)  # noqa: SLF001 - constants under test
    assert artifacts._RESERVED_FLAGS == 0xE0  # noqa: SLF001 - a constant under test
    assert (artifacts._HEADER_SIZE, artifacts._TRAILER_SIZE) == (10, 8)  # noqa: SLF001 - constants under test
    assert artifacts._DEFLATE == 8  # noqa: SLF001 - a constant under test


def test_the_column_name_grammar() -> None:
    """`^[a-z_][a-z0-9_]{0,63}$`: its two alphabets and its length."""
    name = InvalidColumnNameError
    assert _alphabet(check_column_name, "#", name) == LOWER | {"_"}
    assert _alphabet(check_column_name, "a#", name) == LOWER | DIGITS | {"_"}
    assert _accepts(check_column_name, "a" * 64, name)
    assert not _accepts(check_column_name, "a" * 65, name)
    assert not _accepts(check_column_name, "", name)
    assert COLUMN_NAME.pattern == "[a-z_][a-z0-9_]{0,63}"


def test_the_record_set_name_grammar() -> None:
    """`<source id>.<short name>`: 1 to 32, then 1 to 64 characters."""

    def check(text: str) -> None:
        if RECORD_SET_NAME.fullmatch(text) is None:
            raise _RefusedError(text)

    assert _alphabet(check, "#.b") == LOWER
    assert _alphabet(check, "a#.b") == LOWER | DIGITS | {"_"}
    assert _alphabet(check, "a.#") == LOWER
    assert _alphabet(check, "a.b#") == LOWER | DIGITS | {"_"}
    assert _accepts(check, "a" * 32 + "." + "b" * 64)
    assert not _accepts(check, "a" * 33 + ".b")
    assert not _accepts(check, "a." + "b" * 65)


def test_the_license_id_grammar() -> None:
    """`^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$`, up to 128 characters."""

    def check(text: str) -> None:
        if not is_license_id(text):
            raise _RefusedError(text)

    alphanumeric = LOWER | UPPER | DIGITS
    assert _alphabet(check, "#") == alphanumeric
    assert _alphabet(check, "A#") == alphanumeric | {".", "+", "-"}
    assert _accepts(check, "A" * 128)
    assert not _accepts(check, "A" * 129)
    assert LICENSE_ID.pattern == "[A-Za-z0-9][A-Za-z0-9.+-]{0,127}"


def test_the_record_id_grammar() -> None:
    """A prefix, the first colon, and printable ASCII, up to 255 bytes."""
    bad = InvalidRecordIdError
    assert _alphabet(check_record_id, "#:x", bad) == LOWER | DIGITS
    assert _alphabet(check_record_id, "a#:x", bad) == (
        LOWER | DIGITS | {".", "_", "-", ":"}
    )
    assert _alphabet(check_record_id, "a:#", bad) == PRINTABLE
    assert _accepts(check_record_id, "a:" + "x" * 253, bad)
    assert not _accepts(check_record_id, "a:" + "x" * 254, bad)


def test_the_digest_string_grammar() -> None:
    """`sha256:` and exactly 64 lowercase hexadecimal digits."""

    def check(text: str) -> None:
        if not is_digest_string(text):
            raise _RefusedError(text)

    hexdigits = DIGITS | set("abcdef")
    for position in (0, 63):
        template = "sha256:" + "0" * position + "#" + "0" * (63 - position)
        assert _alphabet(check, template) == hexdigits
    assert not _accepts(check, "sha256:" + "0" * 63)
    assert not _accepts(check, "sha256:" + "0" * 65)


def test_the_date_and_timestamp_grammars() -> None:
    """ASCII digits in every place, and the literal separators."""
    for position in (0, 3, 5, 6, 8, 9):
        template = "2021-09-29"[:position] + "#" + "2021-09-29"[position + 1 :]
        accepted = _alphabet(parse_date_string, template, InvalidDateError)
        assert accepted <= DIGITS
        assert "2021-09-29"[position] in accepted
    assert _alphabet(parse_date_string, "2021#09-29", InvalidDateError) == {"-"}
    stamp = "2021-09-29T03:14:15Z"
    for position, literal in ((10, "T"), (13, ":"), (16, ":"), (19, "Z")):
        template = stamp[:position] + "#" + stamp[position + 1 :]
        assert _alphabet(check_timestamp_string, template, InvalidDateError) == {
            literal
        }
    for position in (11, 12, 14, 15, 17, 18):
        template = stamp[:position] + "#" + stamp[position + 1 :]
        assert _alphabet(check_timestamp_string, template, InvalidDateError) <= DIGITS


def test_the_decimal_and_integer_text_grammars() -> None:
    """Decimal text and integer text, sign, point, and exponent included."""
    decimal = float64_from_decimal_text
    bad = TypeMismatchError
    assert _alphabet(decimal, "#1", bad) == {"-"} | (DIGITS - {"0"})
    assert _alphabet(decimal, "1#5", bad) == DIGITS | {".", "e", "E"}
    assert _alphabet(decimal, "1e#5", bad) == DIGITS | {"+", "-"}
    assert _alphabet(int_from_integer_text, "#1", bad) == {"-"} | (DIGITS - {"0"})
    assert _alphabet(int_from_integer_text, "1#", bad) == DIGITS


def test_the_sequence_alphabet_of_the_digest() -> None:
    """Every byte: letters pass, six whitespace bytes vanish, all else fails."""
    passing = set()
    vanishing = set()
    for code in range(256):
        character = chr(code)
        try:
            letters = canonical_sequence("A" + character + "A")
        except ProvsnapError:
            continue
        if letters == b"AA":
            vanishing.add(character)
        else:
            passing.add(character)
            assert letters == b"A" + character.encode().upper() + b"A"
    assert passing == LOWER | UPPER
    assert vanishing == set(" \t\n\r\f\v")
    assert sequences._ASCII_WHITESPACE == b" \t\n\r\f\v"  # noqa: SLF001 - a constant under test


def test_the_unreserved_characters_of_rfc_3986() -> None:
    """Every byte but A-Z, a-z, 0-9, -, ., _, and ~ is percent-encoded."""
    kept = {
        character
        for character in (chr(code) for code in range(128))
        if record_id_component(character) == character
    }
    assert kept == LOWER | UPPER | DIGITS | set("-._~")
    assert record_id_component(chr(0x80)) == "%C2%80"


def test_the_surrogate_range() -> None:
    """`U+D800` to `U+DFFF` are refused, and their neighbors kept."""
    for code, valid in (
        (0xD7FF, True),
        (0xD800, False),
        (0xDFFF, False),
        (0xE000, True),
    ):
        assert _accepts(canonical.check_string, chr(code), InvalidUnicodeError) is (
            valid
        )


def test_the_structure_of_json_text() -> None:
    """Brackets and braces open levels; parentheses and quoted ones do not."""
    json_text.check_text_depth("(" * 40)
    json_text.check_text_depth('"' + "[" * 40 + '"')
    json_text.check_text_depth('["\\"' + "[" * 40 + '"]')
    with raises_exactly(NestingTooDeepError, "the JSON text nests more than 32 deep"):
        json_text.check_text_depth("{" * 33)
    with raises_exactly(NestingTooDeepError, "the JSON text nests more than 32 deep"):
        json_text.check_text_depth('"\\\\"' + "[" * 33)
