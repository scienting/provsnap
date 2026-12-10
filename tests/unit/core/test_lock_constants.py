# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The constants of the lock and recipe models, against lock-v1.

Covers the patterns and enumerations of "The Lock Document" and
"Recipe Normalization" in the lock specification (`docs/spec/lock-v1.md`).
The mutation tester changes code inside functions only, so a constant at the
top of a module is checked here. Each grammar is probed with every ASCII
character at each place and at each end of its length range, through the
pydantic type that uses it. Each enumeration is compared with its list in
the specification, with one more member that must be refused.
"""

import string
from typing import Annotated, Any, Literal, get_args

import pytest
from pydantic import Field, TypeAdapter, ValidationError

from provsnap._core import (
    canonical,
    dates,
    derivation,
    ids,
    license_ids,
    licensing,
    lock,
    model,
    queries,
    reader,
    recipe,
    schema,
    selection,
)
from provsnap._core.errors import InvalidDateError, UnsafeNameError
from provsnap._core.model import validation_message

LOWER = set(string.ascii_lowercase)
UPPER = set(string.ascii_uppercase)
DIGITS = set(string.digits)
ASCII = [chr(code) for code in range(128)]
PRINTABLE = {chr(code) for code in range(0x21, 0x7F)}


def _type(pattern: str, max_length: int | None = None) -> TypeAdapter[Any]:
    return TypeAdapter(Annotated[str, Field(pattern=pattern, max_length=max_length)])


def _accepts(adapter: TypeAdapter[Any], text: str) -> bool:
    try:
        adapter.validate_python(text, strict=True)
    except ValidationError:
        return False
    return True


def _alphabet(adapter: TypeAdapter[Any], template: str) -> set[str]:
    return {c for c in ASCII if _accepts(adapter, template.replace("#", c, 1))}


GRAMMARS = [
    (model.DIGEST_PATTERN, "^sha256:[0-9a-f]{64}$"),
    (model.DATE_PATTERN, "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
    (
        model.TIMESTAMP_PATTERN,
        "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$",
    ),
    (model.SOURCE_ID_PATTERN, "^[a-z][a-z0-9_]{0,31}$"),
    (model.SHORT_NAME_PATTERN, "^[a-z][a-z0-9_]{0,63}$"),
    (model.RECORD_SET_NAME_PATTERN, r"^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}$"),
    (model.PRINTABLE_PATTERN, r"^[\x21-\x7e]{1,255}$"),
    (model.FILE_NAME_PATTERN, r"^[\x21-\x2e\x30-\x5b\x5d-\x7e]{1,255}$"),
    (model.LICENSE_ID_PATTERN, "^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$"),
    (model.COLUMN_NAME_PATTERN, "^[a-z_][a-z0-9_]{0,63}$"),
    (selection.RELEASE_PATTERN, "^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$"),
    (selection.PDB_ID_PATTERN, "^(pdb_[0-9a-z]{8}|(AF|MA)_[0-9A-Z_-]{4,64})$"),
    (selection.CID_PATTERN, "^[1-9][0-9]{0,15}$"),
    (selection.REGISTRY_VERSION_PATTERN, "^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$"),
    (derivation.TRANSFORM_ID_PATTERN, r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"),
    (lock.NAME_PATTERN, "^[a-z0-9][a-z0-9._-]{0,63}$"),
    (lock.VERSION_PATTERN, "^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$"),
    (lock.UPSTREAM_STATE_PATTERN, r"^[\x20-\x7e]{1,255}$"),
    (queries.ID_PREFIX_PATTERN, "^[a-z0-9][a-z0-9._-]{0,63}$"),
]
"""Each pattern of the models, with its text in "The Lock Document" and
"Columns and Names" in the lock specification."""


@pytest.mark.parametrize(("pattern", "expected"), GRAMMARS)
def test_each_pattern_is_the_one_the_specification_writes(
    pattern: str, expected: str
) -> None:
    """The text of the pattern, anchored at both ends."""
    assert pattern == expected


def test_the_patterns_that_the_core_already_has_agree() -> None:
    """A pattern of a model and its regex in the core are one grammar."""
    assert f"^{schema.RECORD_SET_NAME.pattern}$" == model.RECORD_SET_NAME_PATTERN
    assert f"^{schema.COLUMN_NAME.pattern}$" == model.COLUMN_NAME_PATTERN
    assert f"^{license_ids.LICENSE_ID.pattern}$" == model.LICENSE_ID_PATTERN
    assert f"^{canonical._DIGEST_STRING.pattern}$" == model.DIGEST_PATTERN  # noqa: SLF001 - a pattern under test
    assert f"^{licensing.REGISTRY_VERSION.pattern}$" == (
        selection.REGISTRY_VERSION_PATTERN
    )


@pytest.mark.parametrize(("pattern", "expected"), GRAMMARS)
def test_no_pattern_takes_a_final_line_feed(pattern: str, expected: str) -> None:
    """`$` is the very end, never before a final linefeed."""
    adapter = _type(pattern)
    valid = {
        model.DIGEST_PATTERN: "sha256:" + "0" * 64,
        model.DATE_PATTERN: "2021-09-29",
        model.TIMESTAMP_PATTERN: "2021-09-29T03:14:15Z",
        selection.PDB_ID_PATTERN: "pdb_00006oav",
        selection.CID_PATTERN: "2244",
        model.RECORD_SET_NAME_PATTERN: "a.b",
        derivation.TRANSFORM_ID_PATTERN: "a.b",
    }.get(pattern, "a")
    assert pattern == expected
    assert _accepts(adapter, valid)
    assert not _accepts(adapter, valid + "\n")
    assert not _accepts(adapter, "\n" + valid)


def test_the_source_id_grammar() -> None:
    """1 to 32 characters: a-z, then a-z, 0-9, _."""
    adapter = _type(model.SOURCE_ID_PATTERN)
    assert _alphabet(adapter, "#") == LOWER
    assert _alphabet(adapter, "a#") == LOWER | DIGITS | {"_"}
    assert _accepts(adapter, "a" * 32)
    assert not _accepts(adapter, "a" * 33)
    assert not _accepts(adapter, "")


def test_the_short_name_grammar() -> None:
    """1 to 64 characters: a-z, then a-z, 0-9, _."""
    adapter = _type(model.SHORT_NAME_PATTERN)
    assert _alphabet(adapter, "#") == LOWER
    assert _alphabet(adapter, "a#") == LOWER | DIGITS | {"_"}
    assert _accepts(adapter, "a" * 64)
    assert not _accepts(adapter, "a" * 65)


def test_the_record_set_name_grammar() -> None:
    """A source ID, a full stop, and a short name."""
    adapter = _type(model.RECORD_SET_NAME_PATTERN)
    assert _alphabet(adapter, "#.b") == LOWER
    assert _alphabet(adapter, "a#.b") == LOWER | DIGITS | {"_"}
    assert _alphabet(adapter, "a.#") == LOWER
    assert _alphabet(adapter, "a#b") == {"."}
    assert _accepts(adapter, "a" * 32 + "." + "b" * 64)
    assert not _accepts(adapter, "a" * 33 + ".b")
    assert not _accepts(adapter, "a." + "b" * 65)


def test_the_printable_grammar() -> None:
    """1 to 255 printable ASCII characters with no space."""
    adapter = _type(model.PRINTABLE_PATTERN)
    assert _alphabet(adapter, "#") == PRINTABLE
    assert _accepts(adapter, "x" * 255)
    assert not _accepts(adapter, "x" * 256)
    assert not _accepts(adapter, "")
    assert not _accepts(adapter, "\u00e9")


def test_the_file_name_grammar() -> None:
    """A printable token with no `/` and no backslash."""
    adapter = _type(model.FILE_NAME_PATTERN)
    assert _alphabet(adapter, "#") == PRINTABLE - {"/", "\\"}
    assert _accepts(adapter, "x" * 255)
    assert not _accepts(adapter, "x" * 256)


def test_the_upstream_state_grammar() -> None:
    """1 to 255 printable ASCII characters, the space included."""
    adapter = _type(lock.UPSTREAM_STATE_PATTERN)
    assert _alphabet(adapter, "#") == PRINTABLE | {" "}
    assert _accepts(adapter, " " * 255)
    assert not _accepts(adapter, " " * 256)
    assert not _accepts(adapter, "")


def test_the_digest_grammar() -> None:
    """`sha256:` and 64 lowercase hexadecimal digits."""
    adapter = _type(model.DIGEST_PATTERN)
    for position in (0, 63):
        template = "sha256:" + "0" * position + "#" + "0" * (63 - position)
        assert _alphabet(adapter, template) == DIGITS | set("abcdef")
    assert _alphabet(adapter, "#ha256:" + "0" * 64) == {"s"}
    assert not _accepts(adapter, "sha256:" + "0" * 63)
    assert not _accepts(adapter, "sha256:" + "0" * 65)


def test_the_date_and_timestamp_forms() -> None:
    """ASCII digits in every place, and the literal separators."""
    date = _type(model.DATE_PATTERN)
    for position in (0, 3, 5, 6, 8, 9):
        template = "2021-09-29"[:position] + "#" + "2021-09-29"[position + 1 :]
        assert _alphabet(date, template) == DIGITS
    assert _alphabet(date, "2021#09-29") == {"-"}
    assert _alphabet(date, "2021-09#29") == {"-"}
    stamp = _type(model.TIMESTAMP_PATTERN)
    text = "2021-09-29T03:14:15Z"
    for position, literal in ((4, "-"), (10, "T"), (13, ":"), (16, ":"), (19, "Z")):
        template = text[:position] + "#" + text[position + 1 :]
        assert _alphabet(stamp, template) == {literal}
    for position in (11, 12, 14, 15, 17, 18):
        template = text[:position] + "#" + text[position + 1 :]
        assert _alphabet(stamp, template) == DIGITS


def test_the_license_id_grammar() -> None:
    """Up to 128 characters: alphanumeric, then also `.`, `+`, `-`."""
    adapter = _type(model.LICENSE_ID_PATTERN)
    alphanumeric = LOWER | UPPER | DIGITS
    assert _alphabet(adapter, "#") == alphanumeric
    assert _alphabet(adapter, "A#") == alphanumeric | {".", "+", "-"}
    assert _accepts(adapter, "A" * 128)
    assert not _accepts(adapter, "A" * 129)


def test_the_column_name_grammar() -> None:
    """Up to 64 characters: a-z or _, then a-z, 0-9, _."""
    adapter = _type(model.COLUMN_NAME_PATTERN)
    assert _alphabet(adapter, "#") == LOWER | {"_"}
    assert _alphabet(adapter, "a#") == LOWER | DIGITS | {"_"}
    assert _accepts(adapter, "a" * 64)
    assert not _accepts(adapter, "a" * 65)


def test_the_release_grammar() -> None:
    """Up to 64 characters: alphanumeric, then also `.`, `_`, `-`."""
    adapter = _type(selection.RELEASE_PATTERN)
    alphanumeric = LOWER | UPPER | DIGITS
    assert _alphabet(adapter, "#") == alphanumeric
    assert _alphabet(adapter, "A#") == alphanumeric | {".", "_", "-"}
    assert _accepts(adapter, "A" * 64)
    assert not _accepts(adapter, "A" * 65)


def test_the_selection_id_grammars_of_the_built_in_sources() -> None:
    """An extended PDB ID, and a CID of up to 16 digits with no leading zero."""
    pdb = _type(selection.PDB_ID_PATTERN)
    for position in range(4, 12):
        template = "pdb_00006oav"[:position] + "#" + "pdb_00006oav"[position + 1 :]
        assert _alphabet(pdb, template) == LOWER | DIGITS
    assert _alphabet(pdb, "#db_00006oav") == {"p"}
    assert _alphabet(pdb, "pdb#00006oav") == {"_"}
    assert not _accepts(pdb, "pdb_0006oav")
    cid = _type(selection.CID_PATTERN)
    assert _alphabet(cid, "#") == DIGITS - {"0"}
    assert _alphabet(cid, "1#") == DIGITS
    assert _accepts(cid, "1" * 16)
    assert not _accepts(cid, "1" * 17)


def test_the_transform_id_grammar() -> None:
    """Two or more dotted lowercase names, up to 128 characters."""
    adapter = _type(
        derivation.TRANSFORM_ID_PATTERN,
        max_length=derivation.MAX_TRANSFORM_ID_LENGTH,
    )
    assert derivation.MAX_TRANSFORM_ID_LENGTH == 128
    assert _alphabet(adapter, "#.b") == LOWER
    assert _alphabet(adapter, "a#.b") == LOWER | DIGITS | {"_"}
    assert _alphabet(adapter, "a.#") == LOWER
    assert _accepts(adapter, "a.b.c")
    assert not _accepts(adapter, "a")
    assert not _accepts(adapter, "a..b")
    assert not _accepts(adapter, "a.b.")
    assert _accepts(adapter, "a." + "b" * 126)
    assert not _accepts(adapter, "a." + "b" * 127)


def test_the_name_version_and_prefix_grammars() -> None:
    """The recipe's name and an `_id` prefix share one grammar."""
    for pattern in (lock.NAME_PATTERN, queries.ID_PREFIX_PATTERN):
        adapter = _type(pattern)
        assert _alphabet(adapter, "#") == LOWER | DIGITS
        assert _alphabet(adapter, "a#") == LOWER | DIGITS | {".", "_", "-"}
        assert _accepts(adapter, "a" * 64)
        assert not _accepts(adapter, "a" * 65)
    version = _type(lock.VERSION_PATTERN)
    alphanumeric = LOWER | UPPER | DIGITS
    assert _alphabet(version, "#") == alphanumeric
    assert _alphabet(version, "1#") == alphanumeric | {".", "+", "_", "-"}
    assert _accepts(version, "1" * 64)
    assert not _accepts(version, "1" * 65)


def test_the_object_key_grammar_of_a_lock() -> None:
    """A nonempty string of printable ASCII, the space included."""
    keys = {c for c in ASCII if model._KEY.fullmatch(c)}  # noqa: SLF001 - a constant under test
    assert keys == PRINTABLE | {" "}
    assert model._KEY.fullmatch("") is None  # noqa: SLF001 - a constant under test


def test_the_grammars_of_recipe_ids() -> None:
    """A four-character PDB ID, an extended one, and a CID token."""
    four = {c for c in ASCII if ids._PDB_ID_FOUR.fullmatch(c + "OAV")}  # noqa: SLF001 - a constant under test
    assert four == DIGITS
    four = {c for c in ASCII if ids._PDB_ID_FOUR.fullmatch("6" + c + "AV")}  # noqa: SLF001 - a constant under test
    assert four == LOWER | UPPER | DIGITS
    extended = ids._PDB_ID_EXTENDED  # noqa: SLF001 - a constant under test
    assert {c for c in ASCII if extended.fullmatch(c + "db_00006oav")} == {"p", "P"}
    assert {c for c in ASCII if extended.fullmatch("pdb" + c + "00006oav")} == {"_"}
    assert {c for c in ASCII if extended.fullmatch("pdb_0000" + c + "oav")} == (
        LOWER | UPPER | DIGITS
    )
    cid = ids._CID  # noqa: SLF001 - a constant under test
    assert {c for c in ASCII if cid.fullmatch(c)} == DIGITS - {"0"}
    assert {c for c in ASCII if cid.fullmatch("0" + c)} == DIGITS - {"0"}
    assert ids._MAX_CID_DIGITS == 16  # noqa: SLF001 - a constant under test


def test_the_separators_of_an_id_file() -> None:
    """The six ASCII whitespace characters, and nothing else."""
    separators = {c for c in ASCII if ids._ID_SEPARATOR.fullmatch(c)}  # noqa: SLF001 - a constant under test
    assert separators == set(" \t\n\r\f\v")
    assert ids._ID_SEPARATOR.fullmatch("\u00a0") is None  # noqa: SLF001 - a constant under test


def test_ascii_lowercase_changes_only_ascii_letters() -> None:
    """A to Z become a to z, and no other character changes."""
    table = canonical._ASCII_LOWERCASE  # noqa: SLF001 - a constant under test
    changed = {chr(code): chr(value) for code, value in table.items()}
    assert changed == dict(
        zip(string.ascii_uppercase, string.ascii_lowercase, strict=True)
    )
    others = "".join(chr(code) for code in range(0x300) if chr(code) not in changed)
    assert canonical.ascii_lowercase(others) == others
    assert canonical.ascii_lowercase(string.ascii_uppercase) == string.ascii_lowercase
    assert canonical.ascii_lowercase("\u212a\u0130\u0178") == "\u212a\u0130\u0178"


def test_the_integer_tokens_of_a_lock() -> None:
    """`0` or a digit 1 to 9 and more digits, at most 16 of them."""
    token = reader._INTEGER_TOKEN  # noqa: SLF001 - a constant under test
    assert {c for c in ASCII if token.fullmatch(c)} == DIGITS
    assert {c for c in ASCII if token.fullmatch("1" + c)} == DIGITS
    assert token.fullmatch("01") is None
    assert reader._MAX_DIGITS == 16  # noqa: SLF001 - a constant under test
    assert canonical.SHOWN == 40


ENUMERATIONS: list[tuple[Any, tuple[str, ...], tuple[str, ...], str]] = [
    (
        selection.PinKind,
        selection.PIN_KINDS,
        ("as_of", "release", "rolling"),
        "latest",
    ),
    (
        selection.MissingReason,
        selection.MISSING_REASONS,
        ("removed", "not_found", "after_pin", "outside_window"),
        "withdrawn",
    ),
    (selection.WindowRole, selection.WINDOW_ROLES, ("date.public",), "date.deposited"),
    (
        selection.RcsbRecordSet,
        selection.RCSB_RECORD_SETS,
        (
            "assemblies",
            "binding_affinities",
            "citations",
            "entries",
            "files",
            "ligands",
            "nonpolymer_instances",
            "polymer_entities",
            "polymer_instances",
        ),
        "chains",
    ),
    (
        selection.RcsbFileKind,
        selection.RCSB_FILE_KINDS,
        (
            "assembly_mmcif",
            "bcif",
            "ccd_cif",
            "mmcif",
            "sf_cif",
            "validation_cif",
            "validation_xml",
        ),
        "pdb",
    ),
    (
        selection.LinkedMissingReason,
        selection.LINKED_MISSING_REASONS,
        ("removed", "not_found"),
        "outside_window",
    ),
    (
        selection.AssayMissingReason,
        selection.ASSAY_MISSING_REASONS,
        ("removed", "not_found", "excluded_source"),
        "after_pin",
    ),
    (
        selection.PubchemRecordSet,
        selection.PUBCHEM_RECORD_SETS,
        (
            "annotation_compound_links",
            "annotations",
            "bioactivities",
            "bioactivity_compound_links",
            "bioactivity_summaries",
            "bioactivity_target_links",
            "compounds",
        ),
        "assays",
    ),
    (selection.HeadingType, selection.HEADING_TYPES, ("Compound",), "compound"),
    (
        selection.Status,
        selection.STATUSES,
        ("returned", "removed", "not_found", "after_pin", "omitted"),
        "failed",
    ),
    (
        derivation.Tier,
        derivation.TIERS,
        ("exact", "membership", "dated", "forward"),
        "rolling",
    ),
    (derivation.Inputs, derivation.INPUTS, ("listed", "observed"), "pinned"),
    (
        derivation.ReferenceKind,
        derivation.REFERENCE_KINDS,
        ("artifact", "license_map", "record_set"),
        "parent",
    ),
    (derivation.Recompute, derivation.RECOMPUTES, ("exact", "pinned"), "approximate"),
]
"""Each enumeration of the models: its type, its tuple, the specification's
list, and one more member that must be refused."""


@pytest.mark.parametrize(
    ("literal", "values", "expected", "extra"),
    ENUMERATIONS,
    ids=[values[0] for _, values, _, _ in ENUMERATIONS],
)
def test_each_enumeration_is_the_specifications_list(
    literal: Any,  # noqa: ANN401 - a Literal type
    values: tuple[str, ...],
    expected: tuple[str, ...],
    extra: str,
) -> None:
    """The type, its tuple, and the list agree; one more member is refused."""
    assert get_args(literal) == values == expected
    adapter: TypeAdapter[Any] = TypeAdapter(literal)
    for value in values:
        assert adapter.validate_python(value, strict=True) == value
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python(extra, strict=True)
    (failure,) = caught.value.errors(include_url=False)
    assert (failure["type"], failure["input"]) == ("literal_error", extra)


def test_the_enumerations_shared_with_the_date_rules_agree() -> None:
    """The pin kinds and the window role of a lock are those of the date rules."""
    assert tuple(kind.value for kind in dates.PinKind) == selection.PIN_KINDS
    assert selection.WINDOW_ROLES == (dates.WINDOW_ROLE,)


def test_the_built_in_sources_and_transforms() -> None:
    """The three sources and the two derivations of provsnap 0.1."""
    assert selection.BUILT_IN_SOURCES == ("chembl", "pubchem", "rcsb")
    assert derivation.DERIVATION_TRANSFORMS == (
        "provsnap.license_filter",
        "provsnap.window",
    )
    assert derivation.WINDOW_TRANSFORM == "provsnap.window"
    assert derivation.LICENSE_FILTER_TRANSFORM == "provsnap.license_filter"
    assert lock.FILES_RECORD_SET == "rcsb.files"
    assert dict(lock.BIOACTIVITY_TIERS) == {
        "pubchem.bioactivities": ("exact", "forward"),
        "pubchem.bioactivity_compound_links": ("forward",),
        "pubchem.bioactivity_summaries": ("dated", "forward"),
        "pubchem.bioactivity_target_links": ("forward",),
    }
    assert selection.ANNOTATION_RECORD_SETS == (
        "annotation_compound_links",
        "annotations",
    )
    assert selection.BIOACTIVITY_RECORD_SETS == (
        "bioactivities",
        "bioactivity_compound_links",
        "bioactivity_summaries",
        "bioactivity_target_links",
    )
    assert selection.COMPLETE_SUFFIX == " (Complete)"
    assert recipe.PUBCHEM_ANNOTATIONS == "pubchem.annotations"


def test_the_frozen_defaults_of_the_built_in_sources() -> None:
    """The defaults of the built-in sources, frozen for lock version 1."""
    assert recipe.RCSB_DEFAULT_RECORD_SETS == ("entries", "ligands", "polymer_entities")
    assert recipe.RCSB_DEFAULT_FILE_KIND == "mmcif"
    assert recipe.PUBCHEM_DEFAULT_RECORD_SETS == {
        "headings": ("annotation_compound_links", "annotations", "compounds"),
        "compounds": ("compounds",),
        "compound_headings": ("annotation_compound_links", "annotations"),
        "assays": (
            "bioactivities",
            "bioactivity_compound_links",
            "bioactivity_target_links",
        ),
    }
    assert "bioactivity_summaries" not in {
        name for names in recipe.PUBCHEM_DEFAULT_RECORD_SETS.values() for name in names
    }
    assert dict(recipe.COLUMN_DEFAULTS) == {
        "nullable": True,
        "hashed": True,
        "role": None,
    }


def test_the_limits_of_the_reader_and_the_queries() -> None:
    """64 MiB, lock version 1, and the years 1 to 9999."""
    assert reader.MAX_LOCK_SIZE == 64 * 1024 * 1024
    assert lock.LOCK_VERSION == 1
    assert (queries.FIRST_YEAR, queries.LAST_YEAR) == (1, 9999)
    assert queries.KEY_TYPES == ("int", "string")


def test_the_marks_of_the_models() -> None:
    """The rule type, the tag mark, the date code, and the schema dialect."""
    assert model.RULE == "provsnap_rule"
    assert model.TAG_MARK == "@"
    assert InvalidDateError.code == recipe.DATE_INVALID
    assert UnsafeNameError.code == lock.UNSAFE_NAME
    assert lock.SCHEMA_DIALECT == "https://json-schema.org/draft/2020-12/schema"


def test_a_literal_is_never_its_boolean() -> None:
    """`One` takes the integer 1, never `true`."""
    adapter: TypeAdapter[Any] = TypeAdapter(model.One)
    assert adapter.validate_python(1) == 1
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python(True)  # noqa: FBT003 - the value under test
    assert validation_message(caught.value, "one") == (
        "one: expected an integer, not bool"
    )
    assert get_args(get_args(model.One)[0]) == (1,)
    assert get_args(model.One)[0] == Literal[1]
