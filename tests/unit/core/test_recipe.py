# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for recipes and their normalization.

Covers "Recipe Normalization" in the lock specification (`docs/spec/lock-v1.md`),
and ADR 0014.
"""

import string
import tomllib
from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

from provsnap._core.dates import Excluded, Outcome
from provsnap._core.errors import (
    DuplicateSourceError,
    InternalError,
    InvalidColumnNameError,
    InvalidDateError,
    InvalidPinError,
    InvalidRecipeError,
    InvalidRecipeNameError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    InvalidWindowError,
    RecipeTooLargeError,
    UnknownSourceError,
)
from provsnap._core.model import freeze_object, thaw_object, validation_message
from provsnap._core.reader import MAX_LOCK_SIZE
from provsnap._core.recipe import (
    COLUMN_DEFAULTS,
    MAX_RECIPE_SIZE,
    SELECTION_BESIDE,
    SELECTION_NEEDS,
    SELECTION_PARTS,
    SELECTION_TAKES,
    Bounds,
    NormalizedSource,
    Recipe,
    RecipeQuery,
    RecipeSelect,
    Release,
    check_public_year,
    check_query_name,
    check_recipe_identity,
    check_selection_parts,
    normalize_query,
    normalize_query_key,
    normalize_recipe,
    parse_recipe,
    query_columns,
    query_text,
    rcsb_selection,
    recipe_files,
    resolve_pin,
    select_value,
    sort_query_names,
    sort_source_ids,
    sql_from_file,
    stated_parts,
)
from provsnap._core.selection import Missing, RcsbSelect, account_selection

RECIPE = """\
name = "egfr-affinity"
version = "0.1.0"

[[source]]
id = "rcsb"
as_of = 2026-11-25

[source.select]
ids_file = "pdb_ids.txt"
files = ["mmcif"]
public = { since = 2019-01-01, before = 2021-10-01 }

[[source]]
id = "pubchem"

[source.select]
headings = ["Melting Point"]

[source.select.compounds]
ids = ["2244", "002244", "10"]

[[source]]
id = "chembl"
release = "37"

[[source.select.query]]
name = "egfr_activities"
sql_file = "queries/egfr_activities.sql"
id_prefix = "chembl.activity"
key = ["activity_id"]
public_year = "year"
columns = [
  { name = "activity_id", type = "int", nullable = false },
  { name = "year", type = "int" },
]
"""

FILES = {
    "pdb_ids.txt": b"PDB_00006OAV\r\npdb_00001hhb  PDB_00004HHB\n",
    "queries/egfr_activities.sql": b"SELECT activity_id, year FROM activities\n",
}


def _recipe(text: str) -> Recipe:
    return parse_recipe(text)


def _source(table: str) -> Recipe:
    return parse_recipe(f'name = "r"\nversion = "1"\n{table}')


def test_a_recipe_is_parsed_from_text_or_bytes() -> None:
    """Bytes are decoded as UTF-8; both give one recipe."""
    assert parse_recipe(RECIPE) == parse_recipe(RECIPE.encode())
    recipe = parse_recipe(RECIPE)
    assert [source.id for source in recipe.source] == ["rcsb", "pubchem", "chembl"]


def test_a_recipe_is_text() -> None:
    """Anything but text or bytes is a defect in the caller."""
    with raises_exactly(InternalError, "expected the text of a recipe, not int"):
        parse_recipe(untyped(1))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (b"\xef\xbb\xbfname = 'r'", "the text starts with a byte-order mark"),
        ("\ufeffname = 'r'", "the recipe starts with a byte-order mark"),
        (b"name = '\xff'", "the bytes are not well-formed UTF-8 at offset 8"),
        (
            "name = '\ud800'",
            "U+D800 is a surrogate code point, not a Unicode scalar value",
        ),
    ],
)
def test_a_recipe_is_unicode_text(text: str | bytes, message: str) -> None:
    """A byte-order mark is refused, never dropped."""
    with raises_exactly(InvalidUnicodeError, message):
        parse_recipe(text)


TOO_LARGE = "the recipe file has 67108865 bytes, and the cap is 67108864"


def test_the_size_cap_of_a_recipe_is_that_of_a_lockfile() -> None:
    """64 MiB, since a recipe's ID lists end up in its lock."""
    assert MAX_RECIPE_SIZE == MAX_LOCK_SIZE == 67_108_864


@pytest.mark.parametrize("byte", [b"\xff", b"\xef"])
def test_a_recipe_file_of_the_cap_is_decoded(byte: bytes) -> None:
    """A file of exactly the cap is within it, so its encoding is checked."""
    with raises_exactly(
        InvalidUnicodeError, "the bytes are not well-formed UTF-8 at offset 0"
    ):
        parse_recipe(byte * MAX_RECIPE_SIZE)


@pytest.mark.parametrize("byte", [b" ", b"\xff", b"\x00"])
def test_a_recipe_file_over_the_cap_is_too_large(byte: bytes) -> None:
    """The size is tested on the bytes, before anything is decoded."""
    with raises_exactly(RecipeTooLargeError, TOO_LARGE):
        parse_recipe(byte * (MAX_RECIPE_SIZE + 1))
    with raises_exactly(RecipeTooLargeError, TOO_LARGE):
        parse_recipe(b"\xef\xbb\xbf" + byte * (MAX_RECIPE_SIZE - 2))


@pytest.mark.parametrize(
    ("start", "message"),
    [
        ("\ufeff", "the recipe starts with a byte-order mark"),
        ("\ud800", "U+D800 is a surrogate code point, not a Unicode scalar value"),
    ],
)
def test_a_recipe_text_is_measured_by_its_utf_8_form(start: str, message: str) -> None:
    """A text is as large as the file that holds it, three bytes for these."""
    padding = "x" * (MAX_RECIPE_SIZE - 3)
    with raises_exactly(InvalidUnicodeError, message):
        parse_recipe(start + padding)
    with raises_exactly(RecipeTooLargeError, TOO_LARGE):
        parse_recipe(start + padding + "x")
    with raises_exactly(
        RecipeTooLargeError,
        "the recipe file has 67108866 bytes, and the cap is 67108864",
    ):
        parse_recipe(start + padding + "xx")


@pytest.mark.parametrize("character", ["x", "\ud800", "\xe9"])
def test_a_recipe_text_of_more_characters_than_the_cap_is_too_large(
    character: str,
) -> None:
    """Every character takes a byte at least, so the text is not encoded."""
    with raises_exactly(
        RecipeTooLargeError,
        "the recipe has 67108865 characters, so more bytes than the cap, 67108864",
    ):
        parse_recipe(character * (MAX_RECIPE_SIZE + 1))


def test_a_recipe_text_of_as_many_characters_as_the_cap_is_measured() -> None:
    """A text of exactly the cap's length is encoded, and measured in bytes."""
    with raises_exactly(
        RecipeTooLargeError,
        "the recipe file has 67108866 bytes, and the cap is 67108864",
    ):
        parse_recipe("\ud800" + "x" * (MAX_RECIPE_SIZE - 1))


def test_a_recipe_is_toml() -> None:
    """The message of `tomllib` itself says where."""
    text = 'name = "r"\nversion = '
    with pytest.raises(tomllib.TOMLDecodeError) as caught:
        tomllib.loads(text)
    with raises_exactly(InvalidRecipeError, f"the recipe is not TOML: {caught.value}"):
        parse_recipe(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('version = "1"\n[[source]]\nid = "rcsb"', "name: Field required"),
        ('name = "r"\nversion = "1"', "source: Field required"),
        (
            'name = "r"\nversion = "1"\nsource = []',
            "source: the array needs at least 1 element(s), and has 0",
        ),
        (
            'name = "r"\nversion = 1\n[[source]]\nid = "rcsb"',
            "version: Input should be a valid string",
        ),
        (
            'name = "r"\nversion = "1"\nseed = 1\n[[source]]\nid = "rcsb"',
            "seed: Extra inputs are not permitted",
        ),
        (
            'name = "r"\nversion = "1"\n[[source]]\nid = "chembl"\nrelease = 37',
            (
                'source[0].release: a release is a string: write release = "37",'
                " with quotes"
            ),
        ),
        (
            'name = "r"\nversion = "1"\n[[source]]\nid = "chembl"\nrelease = 3.7',
            (
                'source[0].release: a release is a string: write release = "3.7",'
                " with quotes"
            ),
        ),
        (
            'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\nas_of = "2026-11-25"',
            "source[0].as_of: Input should be a valid date",
        ),
        (
            (
                'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\n'
                "[source.select]\nid = ['6OAV']"
            ),
            "source[0].select.id: Extra inputs are not permitted",
        ),
        (
            (
                'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\n'
                "[source.select]\nids = '6OAV'"
            ),
            "source[0].select.ids: Input should be a valid tuple",
        ),
        (
            (
                'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\n'
                "[source.select]\npublic = { after = 2019-01-01 }"
            ),
            "source[0].select.public.after: Extra inputs are not permitted",
        ),
    ],
)
def test_a_recipe_follows_the_recipe_model(text: str, message: str) -> None:
    """A key is known and present, and a value has its TOML type."""
    with raises_exactly(InvalidRecipeError, message):
        parse_recipe(text)


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("2026-11-25T00:00:00Z", "2026-11-25 00:00:00+00:00"),
        ("2026-11-25T00:00:00", "2026-11-25 00:00:00"),
        ("07:00:00", "07:00:00"),
    ],
)
@pytest.mark.parametrize("key", ["as_of", "public_since"])
def test_a_date_time_is_not_a_date(value: str, shown: str, key: str) -> None:
    """A date-time or a time of day where a date is expected."""
    if key == "as_of":
        table = f'[[source]]\nid = "rcsb"\nas_of = {value}'
        where = "source[0].as_of"
    else:
        table = (
            f'[[source]]\nid = "rcsb"\n[source.select]\npublic = {{ since = {value} }}'
        )
        where = "source[0].select.public.since"
    with raises_exactly(
        InvalidDateError,
        f"{where}: {shown} is not a date: write a date as YYYY-MM-DD, with no time",
    ):
        _source(table)


def test_the_recipe_model_holds_its_defaults() -> None:
    """Omitted keys are null; a source with no select table has defaults."""
    recipe = _source('[[source]]\nid = "rcsb"')
    (source,) = recipe.source
    assert (source.as_of, source.release, source.select) == (None, None, None)


@pytest.mark.parametrize(
    ("name", "version", "message"),
    [
        (
            "EGFR",
            "1",
            (
                "the recipe name 'EGFR' is not a-z or 0-9, then up to 63 of a-z, 0-9,"
                " ., _, -"
            ),
        ),
        (
            "-egfr",
            "1",
            (
                "the recipe name '-egfr' is not a-z or 0-9, then up to 63 of a-z, 0-9,"
                " ., _, -"
            ),
        ),
        (
            "egfr",
            "1 beta",
            (
                "the recipe version '1 beta' is not A-Z, a-z, or 0-9, then up to 63 of"
                " A-Z, a-z, 0-9, ., +, _, -"
            ),
        ),
        (
            "egfr",
            "",
            (
                "the recipe version '' is not A-Z, a-z, or 0-9, then up to 63 of A-Z,"
                " a-z, 0-9, ., +, _, -"
            ),
        ),
    ],
)
def test_a_name_and_a_version_have_their_patterns(
    name: str, version: str, message: str
) -> None:
    """Both enter content unchanged, or the recipe is refused."""
    with raises_exactly(InvalidRecipeNameError, message):
        check_recipe_identity(name, version)


@pytest.mark.parametrize(
    "name",
    ["../../x", "/tmp/x", "..", ".", ".hidden", "a/b", "a\\b", "x\x00"],  # noqa: S108 - names under test, never opened
)
def test_a_recipe_name_never_names_a_path(name: str) -> None:
    """The name of a recipe may become a filename, so it holds no path."""
    with raises_exactly(
        InvalidRecipeNameError,
        f"the recipe name {name!r} is not a-z or 0-9, then up to 63 of a-z, 0-9,"
        " ., _, -",
    ):
        check_recipe_identity(name, "1")


NAME_FIRST = frozenset(string.ascii_lowercase + string.digits)
"""The characters that start a recipe's name, written out here apart from the
grammar that provsnap holds."""

NAME_REST = NAME_FIRST | {".", "_", "-"}
"""The characters that may follow the first one."""

NAME_CHARACTERS = [
    *(chr(code) for code in range(128)),
    "\x80",
    "\xa0",
    "\xe9",
    "\u0130",
    "\u212a",
    "\ud800",
    "\U0001f600",
]
"""Every ASCII character, and some outside ASCII: a control character, a
no-break space, two letters, the Kelvin sign, which the Unicode tables
lowercase to `k`, a lone surrogate, and a character outside the Basic
Multilingual Plane."""


@pytest.mark.parametrize(
    ("template", "allowed"),
    [("#", NAME_FIRST), ("#a", NAME_FIRST), ("a#", NAME_REST), ("a#b", NAME_REST)],
    ids=["alone", "first", "last", "inside"],
)
@pytest.mark.parametrize(
    "character", NAME_CHARACTERS, ids=[f"U+{ord(c):04X}" for c in NAME_CHARACTERS]
)
def test_the_alphabet_of_a_recipe_name(
    template: str, allowed: frozenset[str], character: str
) -> None:
    """A to z and 0 to 9 first, then those and `.`, `_`, and `-`, and no other."""
    name = template.replace("#", character)
    if character in allowed:
        assert check_recipe_identity(name, "1") == (name, "1")
    else:
        with raises_exactly(
            InvalidRecipeNameError,
            f"the recipe name {name!r} is not a-z or 0-9, then up to 63 of a-z,"
            " 0-9, ., _, -",
        ):
            check_recipe_identity(name, "1")


def test_a_name_and_a_version_enter_unchanged() -> None:
    """Uppercase is allowed in a version, and `+` too."""
    assert check_recipe_identity("egfr-affinity", "0.1.0+B2") == (
        "egfr-affinity",
        "0.1.0+B2",
    )
    assert check_recipe_identity("a" * 64, "V" * 64) == ("a" * 64, "V" * 64)


def test_sources_are_sorted_and_named_once() -> None:
    """The order of the source tables does not matter."""
    assert sort_source_ids(["rcsb", "chembl", "pubchem"]) == [
        "chembl",
        "pubchem",
        "rcsb",
    ]
    assert sort_source_ids([]) == []
    with raises_exactly(DuplicateSourceError, "the recipe names the source rcsb twice"):
        sort_source_ids(["rcsb", "pubchem", "rcsb"])


RELEASES = [
    Release(release="2026_46", date="2026-11-18"),
    Release(release="2026_47", date="2026-11-25"),
]


@pytest.mark.parametrize(
    ("as_of", "release", "releases", "pin"),
    [
        ("2026-11-25", None, RELEASES, ("as_of", "2026-11-25", "2026_47")),
        ("2026-11-24", None, RELEASES, ("as_of", "2026-11-24", "2026_46")),
        ("2026-11-18", None, RELEASES, ("as_of", "2026-11-18", "2026_46")),
        (
            "2026-11-25",
            None,
            list(reversed(RELEASES)),
            ("as_of", "2026-11-25", "2026_47"),
        ),
        (None, "2026_46", RELEASES, ("release", None, "2026_46")),
        (None, None, None, ("rolling", None, None)),
    ],
)
def test_a_pin_resolves(
    as_of: str | None,
    release: str | None,
    releases: list[Release] | None,
    pin: tuple[str, str | None, str | None],
) -> None:
    """The newest release on or before as_of, a listed release, or rolling."""
    kind, pinned_as_of, pinned_release = pin
    assert resolve_pin(as_of, release, releases) == {
        "kind": kind,
        "as_of": pinned_as_of,
        "release": pinned_release,
    }


def test_two_releases_on_one_date_resolve_to_the_last_in_byte_order() -> None:
    """`2026_47b` sorts after `2026_47`; `2026_47B` before both."""
    releases = [
        Release(release="2026_47B", date="2026-11-25"),
        Release(release="2026_47b", date="2026-11-25"),
        Release(release="2026_47", date="2026-11-25"),
    ]
    pin = resolve_pin("2026-11-25", None, releases)
    assert pin["release"] == "2026_47b"
    pin = resolve_pin("2026-11-25", None, [*RELEASES, *reversed(releases)])
    assert pin["release"] == "2026_47b"


@pytest.mark.parametrize(
    ("as_of", "release", "releases", "message"),
    [
        (
            "2026-11-25",
            None,
            None,
            "a source without releases takes neither as_of nor release",
        ),
        (
            None,
            "37",
            None,
            "a source without releases takes neither as_of nor release",
        ),
        (
            "2026-11-25",
            "2026_47",
            RELEASES,
            "a source with releases takes exactly one of as_of and release",
        ),
        (
            None,
            None,
            RELEASES,
            "a source with releases takes exactly one of as_of and release",
        ),
        (
            None,
            "2026_48",
            RELEASES,
            "the release '2026_48' is not one that upstream lists",
        ),
        (
            None,
            "2026/47",
            RELEASES,
            "the release '2026/47' is not one that upstream lists",
        ),
        (
            "2026-11-26",
            None,
            RELEASES,
            "as_of 2026-11-26 is later than the newest release upstream reports",
        ),
        (
            "2026-11-01",
            None,
            [],
            "as_of 2026-11-01 is later than the newest release upstream reports",
        ),
        (
            "2026-11-17",
            None,
            RELEASES,
            "as_of 2026-11-17 is earlier than the first release upstream reports",
        ),
    ],
)
def test_a_pin_that_does_not_fit_is_refused(
    as_of: str | None,
    release: str | None,
    releases: list[Release] | None,
    message: str,
) -> None:
    """Exactly one of the two for a source with releases, neither without."""
    with raises_exactly(InvalidPinError, message):
        resolve_pin(as_of, release, releases)


def test_an_as_of_is_a_date_string() -> None:
    """A date that names no day is not a date."""
    with raises_exactly(
        InvalidDateError, "'2026-02-30' names no day from 0001-01-01 to 9999-12-31"
    ):
        resolve_pin("2026-02-30", None, RELEASES)


def _default_rcsb_options(kinds: list[str]) -> dict[str, object]:
    return {
        "files": kinds,
        "return_type": "entry",
        "results_content_type": ["experimental"],
        "sources": {"exclude": None, "include": None},
        "filters": None,
        "similarity": None,
        "query": None,
    }


@pytest.mark.parametrize(
    ("record_sets", "files", "chosen", "kinds"),
    [
        (None, None, ["entries", "ligands", "polymer_entities"], []),
        (None, [], ["entries", "ligands", "polymer_entities"], []),
        (None, ["bcif"], ["entries", "files", "ligands", "polymer_entities"], ["bcif"]),
        (["files"], None, ["files"], ["mmcif"]),
        (
            ["files", "entries", "files"],
            ["mmcif", "bcif", "mmcif"],
            ["entries", "files"],
            ["bcif", "mmcif"],
        ),
        (["ligands"], [], ["ligands"], []),
    ],
)
def test_an_rcsb_selection_writes_out_its_defaults(
    record_sets: list[str] | None,
    files: list[str] | None,
    chosen: list[str],
    kinds: list[str],
) -> None:
    """Three default record sets, and `files` when kinds are stated; `mmcif`."""
    assert rcsb_selection(record_sets, files) == (chosen, _default_rcsb_options(kinds))


@pytest.mark.parametrize(
    ("record_sets", "files", "message"),
    [
        (
            None,
            ["pdb"],
            (
                "'pdb' is not a file kind of rcsb: assembly_mmcif, bcif, ccd_cif,"
                " mmcif, sf_cif, validation_cif, validation_xml"
            ),
        ),
        (
            None,
            ["MMCIF"],
            (
                "'MMCIF' is not a file kind of rcsb: assembly_mmcif, bcif, ccd_cif,"
                " mmcif, sf_cif, validation_cif, validation_xml"
            ),
        ),
        (
            ["entries", "chains"],
            None,
            (
                "'chains' is not a record set of this source: assemblies,"
                " binding_affinities, citations, entries, files, ligands,"
                " nonpolymer_instances, polymer_entities, polymer_instances"
            ),
        ),
        ([], None, "a stated list of record sets is not empty"),
        (
            ["entries"],
            ["mmcif"],
            "file kinds are stated, but the record set files is not selected",
        ),
    ],
)
def test_a_bad_rcsb_selection_is_refused(
    record_sets: list[str] | None, files: list[str] | None, message: str
) -> None:
    """Unknown members, an empty list, and kinds without files."""
    with raises_exactly(InvalidSelectionError, message):
        rcsb_selection(record_sets, files)


def test_a_query_file_is_recorded_exactly() -> None:
    """Carriage returns, trailing spaces, and the final linefeed all stay."""
    text = sql_from_file(b"SELECT 1 -- \xc2\xb5\r\n  \n")
    assert text == "SELECT 1 -- \u00b5\r\n  \n"
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        sql_from_file(b"\xef\xbb\xbfSELECT 1")


def test_columns_take_their_defaults_and_are_sorted() -> None:
    """`nullable` and `hashed` true and `role` null, written out."""
    assert dict(COLUMN_DEFAULTS) == {"nullable": True, "hashed": True, "role": None}
    columns = query_columns(
        [
            {"name": "year", "type": "int"},
            {"name": "activity_id", "type": "int", "nullable": False},
            {
                "name": "value",
                "type": "float64",
                "hashed": False,
                "role": "property",
                "unit": "nM",
                "method": "assay",
            },
        ]
    )
    assert columns == [
        {
            "name": "activity_id",
            "type": "int",
            "nullable": False,
            "hashed": True,
            "role": None,
        },
        {
            "name": "value",
            "type": "float64",
            "nullable": True,
            "hashed": False,
            "role": "property",
            "unit": "nM",
            "method": "assay",
        },
        {"name": "year", "type": "int", "nullable": True, "hashed": True, "role": None},
    ]


def test_columns_that_break_the_schema_rules_keep_their_codes() -> None:
    """A reserved name is a schema error, not a selection error."""
    with raises_exactly(
        InvalidColumnNameError,
        "_year is reserved: a description holds no column that starts with _"
        " except _id, _public_on, and _public_precision",
    ):
        query_columns([{"name": "_year", "type": "int"}])


KEYED = query_columns(
    [
        {"name": "molregno", "type": "int", "nullable": False},
        {"name": "target", "type": "string", "nullable": False},
        {"name": "year", "type": "int"},
        {"name": "value", "type": "float64", "nullable": False},
        {"name": "label", "type": "string", "nullable": False, "hashed": False},
    ]
)


def test_a_key_is_sorted_by_column_name() -> None:
    """The order in which the recipe names the key is not kept."""
    assert normalize_query_key(["target", "molregno"], KEYED) == ["molregno", "target"]


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ([], "a key names one or more columns, each once"),
        (["molregno", "molregno"], "a key names one or more columns, each once"),
        (["year"], "'year' is not a hashed, non-null int or string column"),
        (["value"], "'value' is not a hashed, non-null int or string column"),
        (["label"], "'label' is not a hashed, non-null int or string column"),
        (["assay"], "'assay' is not a hashed, non-null int or string column"),
    ],
)
def test_a_bad_key_is_refused(key: list[str], message: str) -> None:
    """Empty, repeated, or unfit."""
    with raises_exactly(InvalidSelectionError, message):
        normalize_query_key(key, KEYED)


def test_the_year_column_is_checked() -> None:
    """Null, or a declared int column."""
    assert check_public_year(None, KEYED) is None
    assert check_public_year("year", KEYED) == "year"
    with raises_exactly(
        InvalidSelectionError, "public_year 'target' is not a declared int column"
    ):
        check_public_year("target", KEYED)


def test_query_names_are_sorted_and_unique() -> None:
    """Two queries never share a name."""
    assert sort_query_names(["b", "a"]) == ["a", "b"]
    with raises_exactly(InvalidSelectionError, "two queries share the name 'a'"):
        sort_query_names(["a", "b", "a"])


def _declaration(**changes: object) -> RecipeQuery:
    value: dict[str, Any] = {
        "name": "pairs",
        "sql": "SELECT 1",
        "id_prefix": "demo.pair",
        "key": ["target", "molregno"],
        "public_year": "year",
        "columns": [
            {"name": "target", "type": "string", "nullable": False},
            {"name": "molregno", "type": "int", "nullable": False},
            {"name": "year", "type": "int"},
        ],
    }
    value.update(changes)
    return RecipeQuery.model_validate(value)


def test_a_query_is_recorded_as_the_lock_lays_it_out() -> None:
    """Complete columns, a sorted key, and the text exactly."""
    query = normalize_query(_declaration(), "SELECT 1\r\n")
    assert query == {
        "name": "pairs",
        "sql": "SELECT 1\r\n",
        "id_prefix": "demo.pair",
        "key": ["molregno", "target"],
        "public_year": "year",
        "source_column": None,
        "sources": {"exclude": None, "include": None},
        "columns": [
            {
                "name": "molregno",
                "type": "int",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "target",
                "type": "string",
                "nullable": False,
                "hashed": True,
                "role": None,
            },
            {
                "name": "year",
                "type": "int",
                "nullable": True,
                "hashed": True,
                "role": None,
            },
        ],
    }


@pytest.mark.parametrize(
    ("changes", "sql", "message"),
    [
        (
            {"name": "Pairs"},
            "x",
            (
                "the query name 'Pairs' is not a-z, then up to 63 of a-z, 0-9, and _:"
                " the short name of a record set"
            ),
        ),
        (
            {"id_prefix": "Demo"},
            "x",
            "the id_prefix 'Demo' is not an _id prefix",
        ),
        ({}, "", "the query pairs has an empty text"),
        (
            {"public_year": "target"},
            "x",
            "public_year 'target' is not a declared int column",
        ),
        (
            {"key": ["year"]},
            "x",
            "'year' is not a hashed, non-null int or string column",
        ),
    ],
)
def test_a_bad_declaration_is_refused(
    changes: dict[str, object], sql: str, message: str
) -> None:
    """The name, the prefix, the text, the year, and the key."""
    with raises_exactly(InvalidSelectionError, message):
        normalize_query(_declaration(**changes), sql)


def test_a_recipe_names_its_files() -> None:
    """ID files and query files, each once, by their paths."""
    assert recipe_files(parse_recipe(RECIPE)) == (
        "pdb_ids.txt",
        "queries/egfr_activities.sql",
    )
    assert recipe_files(_source('[[source]]\nid = "rcsb"')) == ()
    inline = _source(QUERY.format(name="q", text='sql = "SELECT 1"'))
    assert recipe_files(inline) == ()


def test_the_example_recipe_normalizes() -> None:
    """Every default is written out, and the sources sort by ID."""
    recipe = normalize_recipe(parse_recipe(RECIPE), FILES)
    assert (recipe.name, recipe.version) == ("egfr-affinity", "0.1.0")
    chembl, pubchem, rcsb = recipe.sources
    assert (chembl.id, chembl.release, chembl.as_of, chembl.ids) == (
        "chembl",
        "37",
        None,
        None,
    )
    assert chembl.record_sets == ("egfr_activities",)
    assert thaw_object(chembl.options)["queries"] == [
        {
            "name": "egfr_activities",
            "sql": "SELECT activity_id, year FROM activities\n",
            "id_prefix": "chembl.activity",
            "key": ["activity_id"],
            "public_year": "year",
            "source_column": None,
            "sources": {"exclude": None, "include": None},
            "columns": [
                {
                    "name": "activity_id",
                    "type": "int",
                    "nullable": False,
                    "hashed": True,
                    "role": None,
                },
                {
                    "name": "year",
                    "type": "int",
                    "nullable": True,
                    "hashed": True,
                    "role": None,
                },
            ],
        }
    ]
    assert pubchem.ids == ("10", "2244")
    assert pubchem.record_sets == (
        "annotation_compound_links",
        "annotations",
        "compounds",
    )
    assert thaw_object(pubchem.options) == {
        "assays": None,
        "compounds": {"all_headings": False, "headings": []},
        "headings": {
            "entries": [
                {
                    "heading": "Melting Point",
                    "heading_type": "Compound",
                    "sources": {"exclude": None, "include": None},
                    "labels": None,
                }
            ],
            "linked_compounds": True,
        },
        "registry": None,
    }
    assert pubchem.window is None
    assert rcsb.as_of == "2026-11-25"
    assert rcsb.ids == ("pdb_00001hhb", "pdb_00004hhb", "pdb_00006oav")
    assert rcsb.record_sets == ("entries", "files", "ligands", "polymer_entities")
    assert rcsb.window == Bounds(since="2019-01-01", before="2021-10-01")


def test_a_recipe_without_a_select_table_takes_every_default() -> None:
    """`rcsb` with no ID list and no window."""
    (source,) = normalize_recipe(_source('[[source]]\nid = "rcsb"'), {}).sources
    assert source.ids is None
    assert source.window is None
    assert source.record_sets == ("entries", "ligands", "polymer_entities")
    assert thaw_object(source.options) == _default_rcsb_options([])


@pytest.mark.parametrize(
    ("public", "message"),
    [
        ("{}", "a window needs at least one bound: since, before, or both"),
        (
            "{ since = 2021-10-01, before = 2021-10-01 }",
            "a window's since, 2021-10-01, must be earlier than its before, 2021-10-01",
        ),
        (
            "{ since = 2022-01-01, before = 2021-10-01 }",
            "a window's since, 2022-01-01, must be earlier than its before, 2021-10-01",
        ),
    ],
)
def test_a_bad_window_is_refused(public: str, message: str) -> None:
    """A window has a bound, and its bounds in order."""
    recipe = _source(f'[[source]]\nid = "rcsb"\n[source.select]\npublic = {public}')
    with raises_exactly(InvalidWindowError, message):
        normalize_recipe(recipe, {})


def test_bounds_make_a_window() -> None:
    """Bounds built directly are checked, and give their window."""
    window = Bounds(since="2019-01-01", before=None).window()
    assert (window.since, window.before) == (17897, None)
    with pytest.raises(ValidationError) as caught:
        Bounds(since=None, before=None)
    assert validation_message(caught.value, "bounds") == (
        "bounds: a window needs at least one bound: since, before, or both"
    )


def test_a_window_with_one_bound() -> None:
    """The absent bound is null."""
    recipe = _source(
        '[[source]]\nid = "rcsb"\n[source.select]\npublic = { before = 2021-10-01 }'
    )
    (source,) = normalize_recipe(recipe, {}).sources
    assert source.window == Bounds(since=None, before="2021-10-01")


@pytest.mark.parametrize(
    ("table", "error", "message"),
    [
        (
            '[[source]]\nid = "rcsb"\n[[source]]\nid = "rcsb"',
            DuplicateSourceError,
            "the recipe names the source rcsb twice",
        ),
        (
            '[[source]]\nid = "uniprot"',
            UnknownSourceError,
            "provsnap has no adapter for the source 'uniprot'",
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nheadings = ["x"]',
            InvalidSelectionError,
            "a rcsb selection takes no headings",
        ),
        (
            (
                '[[source]]\nid = "rcsb"\n[[source.select.query]]\nname = "q"'
                '\nid_prefix = "x"'
                "\nkey = []\ncolumns = []"
            ),
            InvalidSelectionError,
            "a rcsb selection takes no query",
        ),
        (
            '[[source]]\nid = "pubchem"',
            InvalidSelectionError,
            "a pubchem selection needs headings, compounds.ids, or assays.ids",
        ),
        (
            (
                '[[source]]\nid = "pubchem"\n[source.select]\nids = ["1"]'
                '\nfiles = ["bcif"]'
            ),
            InvalidSelectionError,
            "a pubchem selection takes no files",
        ),
        (
            '[[source]]\nid = "chembl"\nrelease = "37"',
            InvalidSelectionError,
            "a chembl selection needs query",
        ),
        (
            '[[source]]\nid = "chembl"\n[source.select]\nids = ["1"]',
            InvalidSelectionError,
            "a chembl selection takes no ids or ids_file",
        ),
        (
            '[[source]]\nid = "chembl"\n[source.select]\nrecord_sets = ["a"]',
            InvalidSelectionError,
            "a chembl selection takes no record_sets",
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids = ["6OAV"]\nids_file = "x"',
            InvalidSelectionError,
            "a selection gives its IDs by ids or by ids_file, not both",
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids = ["6OA"]',
            InvalidSelectionIdError,
            (
                "source[0].select.ids[0] is not an RCSB ID: extended PDB ID"
                " (pdb_ and eight characters) or Computed Structure Model ID"
                " (AF_/MA_)"
            ),
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids_file = "ids.txt"',
            InternalError,
            "the caller did not read 'ids.txt', which the recipe names",
        ),
    ],
)
def test_a_recipe_that_breaks_a_rule_is_refused(
    table: str, error: type[Exception], message: str
) -> None:
    """Each rule of recipe normalization has its condition."""
    with raises_exactly(untyped(error), message):
        normalize_recipe(_source(table), {})


def test_a_recipe_name_is_checked_first() -> None:
    """The identity comes before the sources."""
    recipe = parse_recipe('name = "R"\nversion = "1"\n[[source]]\nid = "uniprot"')
    with raises_exactly(
        InvalidRecipeNameError,
        "the recipe name 'R' is not a-z or 0-9, then up to 63 of a-z, 0-9, ., _, -",
    ):
        normalize_recipe(recipe, {})


QUERY = (
    '[[source]]\nid = "chembl"\nrelease = "37"\n[[source.select.query]]'
    '\nname = "{name}"'
    '\nid_prefix = "demo.x"\nkey = ["k"]\ncolumns = [{{ name = "k", type = "int",'
    " nullable = false }}]\n{text}\n"
)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "the query q gives exactly one of its text, sql, and a file, sql_file"),
        (
            'sql = "x"\nsql_file = "q.sql"',
            "the query q gives exactly one of its text, sql, and a file, sql_file",
        ),
    ],
)
def test_a_query_gives_its_text_once(text: str, message: str) -> None:
    """Inline text or a file, never both and never neither."""
    recipe = _source(QUERY.format(name="q", text=text))
    with raises_exactly(InvalidSelectionError, message):
        normalize_recipe(recipe, {"q.sql": b"x"})


def test_queries_are_sorted_by_name() -> None:
    """The order of the query tables does not matter."""
    first = QUERY.format(name="b", text='sql = "SELECT b"')
    second = "[[source.select.query]]" + first.split("[[source.select.query]]")[1]
    second = second.replace('"b"', '"a"').replace("SELECT b", "SELECT a")
    (source,) = normalize_recipe(_source(first + second), {}).sources
    assert source.record_sets == ("a", "b")
    queries = untyped(thaw_object(source.options)["queries"])
    assert [query["sql"] for query in queries] == ["SELECT a", "SELECT b"]


def test_two_queries_with_one_name_are_refused() -> None:
    """Even with the same text."""
    first = QUERY.format(name="a", text='sql = "SELECT a"')
    second = "[[source.select.query]]" + first.split("[[source.select.query]]")[1]
    with raises_exactly(InvalidSelectionError, "two queries share the name 'a'"):
        normalize_recipe(_source(first + second), {})


def _normalized(window: Bounds | None) -> NormalizedSource:
    return NormalizedSource(
        id="rcsb",
        as_of="2026-11-25",
        release=None,
        ids=("pdb_00001abc", "pdb_00002def"),
        record_sets=("entries",),
        window=window,
        options=freeze_object(_default_rcsb_options([])),
    )


def test_a_select_object_with_a_window() -> None:
    """The window's role, bounds, closure, and counts are written out."""
    source = _normalized(Bounds(since="2019-01-01", before="2021-10-01"))
    value = select_value(
        source,
        missing=[Missing(id="pdb_00002def", reason="outside_window")],
        excluded=Excluded(imprecise=0, undated=1),
        closed=True,
    )
    assert value == {
        "ids": ["pdb_00001abc", "pdb_00002def"],
        "missing": [{"id": "pdb_00002def", "reason": "outside_window"}],
        "record_sets": ["entries"],
        "window": {
            "role": "date.public",
            "since": "2019-01-01",
            "before": "2021-10-01",
            "closed": True,
            "excluded": {"imprecise": 0, "undated": 1},
        },
        "options": _default_rcsb_options([]),
    }


def test_the_accounting_of_a_run_fills_the_select_object_as_it_is() -> None:
    """`account_selection` gives `select_value` its counts and its missing IDs.

    No conversion stands between them, and the lock's own model reads the
    result.
    """
    source = _normalized(Bounds(since="2019-01-01", before="2021-10-01"))
    assert source.ids is not None
    answers = dict.fromkeys(source.ids, "returned")
    outcomes = {"pdb_00001abc": Outcome.PASS, "pdb_00002def": Outcome.UNDATED}
    accounting = account_selection(source.ids, answers, outcomes)
    assert accounting.excluded == Excluded(imprecise=0, undated=1)
    value = select_value(
        source, missing=accounting.missing, excluded=accounting.excluded, closed=True
    )
    window = untyped(value["window"])
    assert window["excluded"] == {"imprecise": 0, "undated": 1}
    assert value["missing"] == [{"id": "pdb_00002def", "reason": "outside_window"}]
    select = RcsbSelect.model_validate(value)
    assert select.window is not None
    assert select.window.excluded.undated == 1
    unwindowed = account_selection(source.ids, answers, None)
    assert unwindowed.excluded is None
    assert (
        select_value(
            source.model_copy(update={"window": None}),
            missing=unwindowed.missing,
            excluded=unwindowed.excluded,
            closed=None,
        )["window"]
        is None
    )


def test_a_select_object_with_no_window_or_ids() -> None:
    """Null for an absent window and an absent ID list."""
    source = NormalizedSource(
        id="chembl",
        as_of=None,
        release="37",
        ids=None,
        record_sets=("a",),
        window=None,
        options=freeze_object({"queries": []}),
    )
    assert select_value(source, missing=[], excluded=None, closed=None) == {
        "ids": None,
        "missing": [],
        "record_sets": ["a"],
        "window": None,
        "options": {"queries": []},
    }


@pytest.mark.parametrize(
    ("window", "excluded", "closed", "message"),
    [
        (
            None,
            Excluded(imprecise=0, undated=0),
            None,
            "a selection with no window has no excluded counts and no closed",
        ),
        (
            None,
            None,
            False,
            "a selection with no window has no excluded counts and no closed",
        ),
        (
            Bounds(since=None, before="2021-10-01"),
            None,
            None,
            "a selection with a window has its excluded counts",
        ),
    ],
)
def test_a_select_object_needs_the_parts_of_its_window(
    window: Bounds | None,
    excluded: Excluded | None,
    closed: bool | None,  # noqa: FBT001 - a test parameter
    message: str,
) -> None:
    """Counts exactly when there is a window."""
    with raises_exactly(InternalError, message):
        select_value(_normalized(window), missing=[], excluded=excluded, closed=closed)


def test_a_pin_resolves_among_three_releases() -> None:
    """The newest release is the last one, however many there are."""
    releases = [
        Release(release="2026_45", date="2026-11-11"),
        *RELEASES,
    ]
    assert resolve_pin("2026-11-20", None, releases)["release"] == "2026_46"
    single = [Release(release="37", date="2026-05-12")]
    assert resolve_pin("2026-05-12", None, single)["release"] == "37"


def test_bounds_give_both_of_their_bounds() -> None:
    """`since` and `before` both reach the window."""
    window = Bounds(since="2019-01-01", before="2021-10-01").window()
    assert (window.since, window.before) == (17897, 18901)


def test_stated_record_sets_reach_the_selection() -> None:
    """A stated list replaces the default of each source."""
    recipe = _source(
        '[[source]]\nid = "rcsb"\n[source.select]\nrecord_sets = ["ligands"]\n'
        '[[source]]\nid = "pubchem"\n[source.select]\n'
        'record_sets = ["annotations"]\nheadings = ["LogP"]'
    )
    pubchem, rcsb = normalize_recipe(recipe, {}).sources
    assert rcsb.record_sets == ("ligands",)
    assert pubchem.record_sets == ("annotations",)


@pytest.mark.parametrize(
    ("source", "member", "value", "part"),
    [
        ("rcsb", "headings", '["x"]', "headings"),
        ("rcsb", "query", "[]", "query"),
        ("pubchem", "files", '["mmcif"]', "files"),
        ("pubchem", "query", "[]", "query"),
        ("chembl", "ids", '["1"]', "ids or ids_file"),
        ("chembl", "ids", "[]", "ids or ids_file"),
        ("chembl", "ids_file", '"ids.txt"', "ids or ids_file"),
        ("chembl", "record_sets", '["a"]', "record_sets"),
        ("chembl", "files", '["mmcif"]', "files"),
        ("chembl", "headings", '["x"]', "headings"),
    ],
)
def test_a_source_refuses_the_members_it_does_not_have(
    source: str, member: str, value: str, part: str
) -> None:
    """Each built-in source takes only its own parts."""
    ids = 'ids = ["1"]\n' if source == "pubchem" else ""
    recipe = _source(
        f'[[source]]\nid = "{source}"\n[source.select]\n{ids}{member} = {value}'
    )
    with raises_exactly(InvalidSelectionError, f"a {source} selection takes no {part}"):
        normalize_recipe(recipe, {})


@pytest.mark.parametrize(
    ("source", "member"),
    [("rcsb", "headings"), ("pubchem", "files")],
)
def test_an_empty_list_of_file_kinds_or_headings_is_none_stated(
    source: str, member: str
) -> None:
    """Such a list states nothing, so it is no part that the source does not take."""
    stated = 'ids = ["pdb_00001abc"]' if source == "rcsb" else 'headings = ["LogP"]'
    recipe = _source(
        f'[[source]]\nid = "{source}"\n[source.select]\n{stated}\n{member} = []'
    )
    (normalized,) = normalize_recipe(recipe, {}).sources
    assert normalized.id == source


def test_an_empty_list_of_file_kinds_or_headings_states_nothing_on_chembl() -> None:
    """This holds on every source, also on one that takes neither part."""
    text = QUERY.format(name="q", text='sql = "SELECT 1"')
    select = "[source.select]\nfiles = []\nheadings = []\n"
    recipe = _source(
        text.replace("[[source.select.query]]", select + "[[source.select.query]]")
    )
    (normalized,) = normalize_recipe(recipe, {}).sources
    assert normalized.record_sets == ("q",)


@pytest.mark.parametrize(
    ("source", "member", "message"),
    [
        ("rcsb", "ids", "an ID list holds at least one ID"),
        ("rcsb", "record_sets", "a stated list of record sets is not empty"),
        ("pubchem", "record_sets", "a stated list of record sets is not empty"),
        ("rcsb", "query", "a rcsb selection takes no query"),
        ("pubchem", "query", "a pubchem selection takes no query"),
        ("chembl", "ids", "a chembl selection takes no ids or ids_file"),
        ("chembl", "record_sets", "a chembl selection takes no record_sets"),
    ],
)
def test_no_other_list_of_a_selection_may_be_empty(
    source: str, member: str, message: str
) -> None:
    """Leaving the list out means discovery, the defaults, or no such part."""
    stated = 'headings = ["LogP"]\n' if source == "pubchem" else ""
    recipe = _source(
        f'[[source]]\nid = "{source}"\n[source.select]\n{stated}{member} = []'
    )
    with raises_exactly(InvalidSelectionError, message):
        normalize_recipe(recipe, {})


def test_a_chembl_query_list_holds_a_query() -> None:
    """An empty list of queries is stated, and lacks the query it needs."""
    recipe = _source(
        '[[source]]\nid = "chembl"\nrelease = "37"\nselect = { query = [] }'
    )
    with raises_exactly(
        InvalidSelectionError, "a chembl selection declares at least one query"
    ):
        normalize_recipe(recipe, {})


def test_a_recipe_that_nests_too_deep_is_refused() -> None:
    """32 deep at most, decided before tomllib reads."""
    text = 'name = "r"\nversion = "1"\nx = ' + "[" * 1000 + "]" * 1000
    with raises_exactly(
        InvalidRecipeError,
        "the recipe is outside the TOML limits of the lock specification: arrays and"
        " inline tables nested deeper than 32, at line 3",
    ):
        parse_recipe(text)


def test_a_recipe_with_an_integer_of_5000_digits_is_refused() -> None:
    """The integer is beyond 64 bits, whatever the interpreter's digit limit."""
    text = 'name = "r"\nversion = "1"\nx = 1' + "0" * 5000
    with raises_exactly(
        InvalidRecipeError,
        "the recipe is outside the TOML limits of the lock specification: an integer"
        " outside the 64-bit range, at line 3",
    ):
        parse_recipe(text)


def test_the_table_of_parts_is_that_of_the_specification() -> None:
    """What each built-in source takes, and what it needs."""
    assert SELECTION_PARTS == (
        "all_headings",
        "assay_sources",
        "assays",
        "compound_headings",
        "files",
        "headings",
        "ids",
        "linked_compounds",
        "options",
        "queries",
        "record_sets",
        "results_content_type",
        "search",
        "sources",
        "window",
    )
    assert SELECTION_TAKES == {
        "rcsb": (
            "files",
            "ids",
            "record_sets",
            "results_content_type",
            "search",
            "sources",
            "window",
        ),
        "pubchem": (
            "all_headings",
            "assay_sources",
            "assays",
            "compound_headings",
            "headings",
            "ids",
            "linked_compounds",
            "record_sets",
            "window",
        ),
        "chembl": ("queries", "window"),
    }
    assert SELECTION_NEEDS == {
        "rcsb": (),
        "pubchem": (("headings", "ids", "assays"),),
        "chembl": (("queries",),),
    }
    assert SELECTION_BESIDE == {
        "pubchem": {
            "all_headings": "ids",
            "assay_sources": "assays",
            "compound_headings": "ids",
            "linked_compounds": "headings",
            "window": "ids",
        }
    }


@pytest.mark.parametrize("source_id", ["rcsb", "pubchem", "chembl"])
def test_a_selection_of_every_part_its_source_takes_holds(source_id: str) -> None:
    """Each part taken, in any order, and each needed part alone."""
    check_selection_parts(source_id, reversed(SELECTION_TAKES[source_id]))
    for group in SELECTION_NEEDS[source_id]:
        for part in group:
            check_selection_parts(source_id, iter([part]))


@pytest.mark.parametrize(
    ("source_id", "states", "message"),
    [
        ("rcsb", ["queries", "ids"], "a rcsb selection takes no query"),
        ("rcsb", ["window", "headings"], "a rcsb selection takes no headings"),
        ("pubchem", ["ids", "files"], "a pubchem selection takes no files"),
        (
            "pubchem",
            ["window"],
            "a pubchem selection needs headings, compounds.ids, or assays.ids",
        ),
        (
            "pubchem",
            ["headings", "window"],
            (
                "a pubchem selection that states public needs compounds.ids or"
                " compounds.ids_file"
            ),
        ),
        (
            "pubchem",
            ["assay_sources", "ids"],
            (
                "a pubchem selection that states assays.sources needs assays.ids or"
                " assays.ids_file"
            ),
        ),
        (
            "pubchem",
            ["sources", "ids"],
            (
                "a pubchem selection takes no sources; a source filter goes on"
                " a heading entry or in the assays table"
            ),
        ),
        (
            "chembl",
            ["queries", "sources"],
            "a chembl selection takes no sources; a source filter goes on a query",
        ),
        (
            "pubchem",
            ["all_headings", "headings"],
            (
                "a pubchem selection that states compounds.all_headings needs"
                " compounds.ids or compounds.ids_file"
            ),
        ),
        (
            "pubchem",
            ["compound_headings", "headings"],
            (
                "a pubchem selection that states compounds.headings needs"
                " compounds.ids or compounds.ids_file"
            ),
        ),
        (
            "pubchem",
            ["ids", "linked_compounds"],
            "a pubchem selection that states linked_compounds needs headings",
        ),
        (
            "chembl",
            ["queries", "record_sets"],
            "a chembl selection takes no record_sets",
        ),
        ("chembl", ["window"], "a chembl selection needs query"),
        ("chembl", ["ids"], "a chembl selection takes no ids or ids_file"),
    ],
)
def test_a_selection_states_only_what_its_source_takes_and_all_it_needs(
    source_id: str, states: list[str], message: str
) -> None:
    """A part taken by no source, or a needed part missing, is refused."""
    with raises_exactly(InvalidSelectionError, message):
        check_selection_parts(source_id, states)


def test_a_selection_of_a_source_with_no_adapter_is_refused() -> None:
    """The condition of an unknown source."""
    with raises_exactly(
        UnknownSourceError, "provsnap has no adapter for the source 'uniprot'"
    ):
        check_selection_parts("uniprot", ["ids"])


def test_a_part_that_no_selection_has_is_a_defect() -> None:
    """The caller names parts from `SELECTION_PARTS` only."""
    with raises_exactly(InternalError, "'id_list' is not a part of a selection"):
        check_selection_parts("rcsb", ["id_list"])


@pytest.mark.parametrize(
    ("members", "parts"),
    [
        ({}, []),
        ({"files": [], "headings": []}, []),
        ({"files": ["mmcif"], "headings": ["x"]}, ["files", "headings"]),
        ({"ids": []}, ["ids"]),
        ({"ids_file": "ids.txt"}, ["ids"]),
        ({"compounds": {"ids_file": "ids.txt"}}, ["ids"]),
        ({"compounds": {"ids": [], "headings": []}}, ["ids"]),
        (
            {"compounds": {"headings": ["x"], "all_headings": False}},
            ["all_headings", "compound_headings"],
        ),
        ({"compounds": {}, "assays": {}}, []),
        ({"assays": {"ids": []}}, ["assays"]),
        ({"assays": {"ids_file": "aids.txt"}}, ["assays"]),
        ({"assays": {"sources": {"include": []}}}, ["assay_sources"]),
        ({"assays": {"sources": {"exclude": ["x"]}}}, ["assay_sources"]),
        ({"sources": {"exclude": ["x"]}}, ["sources"]),
        ({"linked_compounds": False}, ["linked_compounds"]),
        ({"query": []}, ["queries"]),
        ({"record_sets": []}, ["record_sets"]),
        ({"public": {}}, ["window"]),
    ],
)
def test_the_parts_a_recipe_states(members: dict[str, Any], parts: list[str]) -> None:
    """Empty lists of file kinds or headings are none; an empty ID list is one."""
    assert stated_parts(RecipeSelect.model_validate(members)) == parts


@pytest.mark.parametrize("name", ["a", "egfr_activities", "a" + "b" * 63])
def test_a_query_name_is_a_record_set_short_name(name: str) -> None:
    """Lowercase letters, digits, and underscores, starting with a letter."""
    assert check_query_name(name) == name


@pytest.mark.parametrize("name", ["egfr-activities", "Egfr", "_a", "1a", "", "a" * 65])
def test_a_query_name_that_breaks_its_pattern_is_refused(name: str) -> None:
    """The condition of a bad selection."""
    with raises_exactly(
        InvalidSelectionError,
        f"the query name {name!r} is not a-z, then up to 63 of a-z, 0-9, and _:"
        " the short name of a record set",
    ):
        check_query_name(name)


def test_a_query_text_is_recorded_exactly() -> None:
    """From the recipe or from a file, nothing trimmed."""
    assert query_text(" SELECT 1\r\n", None) == " SELECT 1\r\n"
    assert query_text(None, b"SELECT 1\n") == "SELECT 1\n"


@pytest.mark.parametrize(
    ("sql", "file", "message"),
    [
        ("x", b"x", "a query gives exactly one of its text, sql, and a file, sql_file"),
        (
            None,
            None,
            "a query gives exactly one of its text, sql, and a file, sql_file",
        ),
        ("", None, "a query has an empty text"),
        (None, b"", "a query has an empty text"),
    ],
)
def test_a_query_gives_exactly_one_text_and_it_is_not_empty(
    sql: str | None, file: bytes | None, message: str
) -> None:
    """Both, neither, and an empty text are refused."""
    with raises_exactly(InvalidSelectionError, message):
        query_text(sql, file)


def test_a_query_text_is_unicode_text() -> None:
    """A surrogate in the text, or a byte-order mark in the file, is refused."""
    with raises_exactly(
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ):
        query_text("\ud800", None)
    with raises_exactly(InvalidUnicodeError, "the text starts with a byte-order mark"):
        query_text(None, b"\xef\xbb\xbfSELECT 1")


def test_rcsb_search_filters_similarity_csm_and_sources_normalize() -> None:
    """RCSB filters, similarity, CSM opt-in, and sources normalize canonically."""
    recipe = _source(
        """
[[source]]
id = "rcsb"
as_of = 2026-12-09

[source.select]
ids = ["af_afp00533f1", "PDB_00004HHB"]
record_sets = ["entries", "assemblies", "binding_affinities", "files"]
files = ["validation_cif", "mmcif", "assembly_mmcif"]
results_content_type = ["experimental", "computational"]
sources = { include = ["AlphaFoldDB", "PDB"] }

[source.select.search]
return_type = "polymer_entity"

[source.select.search.filters]
experimental_methods = ["X-RAY DIFFRACTION"]
resolution_max = 2.50
taxon_ids = [9606, 9606]
has_binding_affinity = true

[[source.select.search.similarity]]
kind = "sequence"
value = "MKTIIALSYIFCLVFADYKDDDDK"
sequence_type = "protein"
evalue_cutoff = 1e-5
identity_cutoff = 0.90

[[source.select.search.similarity]]
kind = "chemical"
value = "CCO"
descriptor_type = "SMILES"
match_type = "graph-relaxed"
"""
    )
    (source,) = normalize_recipe(recipe, {}).sources
    assert source.ids == ("AF_AFP00533F1", "pdb_00004hhb")
    assert source.record_sets == (
        "assemblies",
        "binding_affinities",
        "entries",
        "files",
    )
    assert thaw_object(source.options) == {
        "files": ["assembly_mmcif", "mmcif", "validation_cif"],
        "return_type": "polymer_entity",
        "results_content_type": ["computational", "experimental"],
        "sources": {"exclude": None, "include": ["AlphaFoldDB", "PDB"]},
        "filters": {
            "experimental_methods": ["X-RAY DIFFRACTION"],
            "has_binding_affinity": True,
            "resolution_max": "2.5",
            "taxon_ids": [9606],
        },
        "similarity": [
            {
                "descriptor_type": "SMILES",
                "kind": "chemical",
                "match_type": "graph-relaxed",
                "value": "CCO",
            },
            {
                "evalue_cutoff": "0.00001",
                "identity_cutoff": "0.9",
                "kind": "sequence",
                "sequence_type": "protein",
                "value": "MKTIIALSYIFCLVFADYKDDDDK",
            },
        ],
        "query": None,
    }


def test_rcsb_search_raw_query_and_query_file_canonicalize() -> None:
    """Raw Search API v2 JSON from query or query_file canonicalizes with RFC 8785."""
    inline = _source(
        '[[source]]\nid = "rcsb"\n[source.select.search]\n'
        'query = \'{"b": 1.0, "a": "x"}\'\n'
    )
    (src_inline,) = normalize_recipe(inline, {}).sources
    assert thaw_object(src_inline.options)["query"] == '{"a":"x","b":1}'

    from_file = _source(
        '[[source]]\nid = "rcsb"\n[source.select.search]\n'
        'query_file = "queries/rcsb.json"\n'
    )
    assert recipe_files(from_file) == ("queries/rcsb.json",)
    (src_file,) = normalize_recipe(
        from_file, {"queries/rcsb.json": b'{"b": 1.0, "a": "x"}\n'}
    ).sources
    assert thaw_object(src_file.options)["query"] == '{"a":"x","b":1}'


def test_rcsb_csm_ids_require_computational_opt_in() -> None:
    """CSM IDs are rejected unless computational is in results_content_type."""
    recipe = _source(
        '[[source]]\nid = "rcsb"\n[source.select]\nids = ["AF_AFP00533F1"]\n'
    )
    with raises_exactly(
        InvalidSelectionError,
        "Computed Structure Model IDs require computational in results_content_type",
    ):
        normalize_recipe(recipe, {})
