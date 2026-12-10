# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of what a recipe can reach: files, the messages about them, and hosts.

A recipe names files only inside its own directory, and its model checks each
path before any file is read. A message about an ID names where the ID stands
and never quotes it, so that a file of secrets that a recipe names by mistake
does not reach a log. And no field of the recipe model names a host or a URL,
so that a recipe cannot send provsnap to a server of its choosing. The recipe
model is that of ADR 0014, strict and closed as ADR 0010 sets out.
"""

import datetime as dt
import ipaddress
import tomllib
import types
import typing
from collections.abc import Callable, Iterator
from typing import Annotated, Any

import pytest
from exact_errors import raises_exactly
from pydantic import AnyUrl, BaseModel, ConfigDict, ValidationError

from provsnap._core.errors import (
    InvalidFieldError,
    InvalidRecipeError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    ProvsnapError,
)
from provsnap._core.model import Model, validation_message
from provsnap._core.recipe import (
    Recipe,
    RecipeQuery,
    RecipeSelect,
    normalize_recipe,
    parse_recipe,
    recipe_files,
    recipe_path_problem,
)
from provsnap._core.schema import _BASE_MEMBERS, ROLES

IN_THE_DIRECTORY = "a path leads from the recipe's directory to a file in it"
EMPTY = "a path is not the empty string"
NUL = "holds a null character, which no path can hold"
BACKSLASH = (
    "holds a backslash, which Windows reads as a separator: write / between the"
    " parts of a path"
)
ABSOLUTE = f"is absolute: {IN_THE_DIRECTORY}"
DRIVE = f"starts with a drive: {IN_THE_DIRECTORY}"
HOME = f"starts with ~, which a shell expands to a home directory: {IN_THE_DIRECTORY}"
PARENT = "has .. as a part, which could leave the recipe's directory"
DIRECTORY = f"ends in a directory: {IN_THE_DIRECTORY}"

QUERY = (
    '[[source]]\nid = "chembl"\nrelease = "37"\n[[source.select.query]]'
    '\nname = "q"\nid_prefix = "demo.x"\nkey = ["k"]'
    '\ncolumns = [{{ name = "k", type = "int", nullable = false }}]\n{member}\n'
)


def _recipe(tables: str) -> Recipe:
    return parse_recipe(f'name = "r"\nversion = "1"\n{tables}')


def _paths(cases: list[tuple[str, str]]) -> pytest.MarkDecorator:
    # Cases of a path and its problem, each named by the path.
    return pytest.mark.parametrize(
        ("path", "problem"), cases, ids=[repr(path) for path, _ in cases]
    )


@pytest.mark.parametrize(
    "path",
    [
        "ids.txt",
        "ids/pdb.txt",
        "./ids.txt",
        "a/./b.txt",
        "a//b.txt",
        ".env",
        "...",
        "a..b/c..d.txt",
        "a/~/b.txt",
        "./~",
        "1:ids.txt",
        "ab:c.txt",
        "ids .txt",
        "ids/\u00e9t\u00e9.txt",
    ],
    ids=repr,
)
def test_a_path_inside_the_recipes_directory_passes(path: str) -> None:
    """A relative path whose parts stay in the directory, `.` among them."""
    assert recipe_path_problem(path) is None


@_paths(
    [
        ("", EMPTY),
        ("ids\x00.txt", NUL),
        ("\x00", NUL),
        ("..\\..\\secret.txt", BACKSLASH),
        ("ids\\pdb.txt", BACKSLASH),
        ("/etc/passwd", ABSOLUTE),
        ("//server/share/ids.txt", ABSOLUTE),
        ("/", ABSOLUTE),
        ("C:/ids.txt", DRIVE),
        ("c:ids.txt", DRIVE),
        ("Z:", DRIVE),
        ("~/.aws/credentials", HOME),
        ("~root/ids.txt", HOME),
        ("~", HOME),
        ("../../.ssh/id_ed25519", PARENT),
        ("a/../../b", PARENT),
        ("a/../b.txt", PARENT),
        ("ids/..", PARENT),
        ("..", PARENT),
        (".", DIRECTORY),
        ("./", DIRECTORY),
        ("ids/", DIRECTORY),
        ("ids/.", DIRECTORY),
        ("a//", DIRECTORY),
    ]
)
def test_a_path_that_could_leave_the_recipes_directory_is_refused(
    path: str, problem: str
) -> None:
    """Each lexical form that could leave the directory, or names none."""
    expected = problem if path == "" else f"{path!r} {problem}"
    assert recipe_path_problem(path) == expected


@_paths(
    [
        ("/..\x00", NUL),
        ("/a\\b", BACKSLASH),
        ("C:\\x", BACKSLASH),
        ("/../", ABSOLUTE),
        ("C:/../", DRIVE),
        ("~/../", HOME),
        ("../", PARENT),
    ]
)
def test_a_path_that_breaks_two_rules_has_the_first(path: str, problem: str) -> None:
    """The rules are checked in the order that the docstring gives."""
    assert recipe_path_problem(path) == f"{path!r} {problem}"


PATH_MEMBERS = [
    (
        '[[source]]\nid = "rcsb"\n[source.select]\nids_file = {path}',
        "source[0].select.ids_file",
    ),
    (
        '[[source]]\nid = "pubchem"\n[source.select.compounds]\nids_file = {path}',
        "source[0].select.compounds.ids_file",
    ),
    (
        '[[source]]\nid = "pubchem"\n[source.select.assays]\nids_file = {path}',
        "source[0].select.assays.ids_file",
    ),
    (
        QUERY.replace("{member}", "sql_file = {path}"),
        "source[0].select.query[0].sql_file",
    ),
]
"""Each member of the recipe model that names a file, and where it stands."""


BY_MEMBER = pytest.mark.parametrize(
    ("table", "where"), PATH_MEMBERS, ids=[where for _, where in PATH_MEMBERS]
)


@BY_MEMBER
@_paths(
    [
        ("../../.ssh/id_ed25519", PARENT),
        ("/etc/passwd", ABSOLUTE),
        ("a/../../b", PARENT),
        ("~/.env", HOME),
    ]
)
def test_a_recipe_that_names_a_file_outside_its_directory_is_refused(
    table: str, where: str, path: str, problem: str
) -> None:
    """Every file member, when the recipe is parsed and before a file is read."""
    with raises_exactly(InvalidRecipeError, f"{where}: {path!r} {problem}"):
        _recipe(table.format(path=f"'{path}'"))


@BY_MEMBER
def test_a_recipe_path_is_checked_on_its_toml_string(table: str, where: str) -> None:
    """A null character or a backslash written as a TOML escape is itself."""
    with raises_exactly(
        InvalidRecipeError,
        f"{where}: 'ids\\x00.txt' holds a null character, which no path can hold",
    ):
        _recipe(table.format(path='"ids\\u0000.txt"'))
    with raises_exactly(
        InvalidRecipeError,
        f"{where}: '..\\\\x.txt' holds a backslash, which Windows reads as a"
        " separator: write / between the parts of a path",
    ):
        _recipe(table.format(path='"..\\\\x.txt"'))


@BY_MEMBER
def test_a_recipe_lists_a_file_inside_its_directory(table: str, where: str) -> None:
    """Such a path passes, and is listed as the recipe writes it."""
    del where
    assert recipe_files(_recipe(table.format(path="'./ids/a.txt'"))) == ("./ids/a.txt",)


def test_the_recipe_model_itself_refuses_a_path_outside_the_directory() -> None:
    """No recipe can hold one, however it is built, so none is ever listed."""
    with pytest.raises(ValidationError) as caught:
        RecipeSelect(ids_file="/etc/passwd")
    assert validation_message(caught.value, "select") == (
        f"ids_file: '/etc/passwd' is absolute: {IN_THE_DIRECTORY}"
    )
    with pytest.raises(ValidationError) as caught:
        RecipeQuery.model_validate(
            {
                "name": "q",
                "sql_file": "../q.sql",
                "id_prefix": "demo.x",
                "key": ("k",),
                "columns": (),
            }
        )
    assert validation_message(caught.value, "query") == (
        "sql_file: '../q.sql' has .. as a part, which could leave the recipe's"
        " directory"
    )


CANARY_LINE = "AWS_SECRET_ACCESS_KEY=canary-7f3a9c2e51d84b06"
"""A line of a secret, as a `.env` file beside a recipe would hold it."""

CANARY_DIGITS = "40128888888818817350"
"""A secret of digits alone, too large for a compound ID or a TOML integer."""

CANARY_NUMBER = "4012888888881881"
"""A secret of digits alone that a TOML integer holds."""

CANARIES = (
    "AWS_SECRET_ACCESS_KEY",
    "canary-7f3a9c2e51d84b06",
    "7f3a9c2e51d84b06",
    "AKIACANARY7F3A9C2E",
    CANARY_DIGITS,
    CANARY_NUMBER,
)
"""Every part of the canaries that no error may show."""

DOTENV = f"# settings\nAWS_ACCESS_KEY_ID=AKIACANARY7F3A9C2E\n{CANARY_LINE}\n"
"""A whole `.env` file that a recipe names as an ID file by mistake."""

PDB_RULE = (
    "is not an RCSB ID: extended PDB ID (pdb_ and eight characters) or"
    " Computed Structure Model ID (AF_/MA_)"
)
CID_RULE = "is not a compound ID: ASCII digits, not all 0"
AID_RULE = "is not an assay ID: ASCII digits, not all 0"

COMPOUNDS = '[[source]]\nid = "pubchem"\n[source.select.compounds]\n'
"""The start of a recipe's `pubchem` source, up to its named compounds."""


def _not_toml(tables: str) -> str:
    # The message of a recipe that `tomllib` refuses, as this interpreter's
    # `tomllib` words it.
    try:
        tomllib.loads(f'name = "r"\nversion = "1"\n{tables}')
    except tomllib.TOMLDecodeError as error:
        return f"the recipe is not TOML: {error}"
    return "the text is TOML"


IN_A_LIST = f'{COMPOUNDS}ids = ["2244", {CANARY_LINE}]'
"""A recipe whose inline ID list holds a canary that is not a TOML value."""


@pytest.mark.parametrize(
    ("tables", "files", "error", "message"),
    [
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids_file = "pdb_ids.txt"',
            {
                "pdb_ids.txt": (
                    "pdb_00006oav pdb_00001hhb\npdb_00004hhb\n"
                    f"{CANARY_LINE}\npdb_00007xyz\n"
                ).encode()
            },
            InvalidSelectionIdError,
            f"token 1 on line 3 of the ID file 'pdb_ids.txt' {PDB_RULE}",
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids_file = ".env"',
            {".env": DOTENV.encode()},
            InvalidSelectionIdError,
            f"token 1 on line 1 of the ID file '.env' {PDB_RULE}",
        ),
        (
            f'{COMPOUNDS}ids_file = "c.txt"',
            {"c.txt": f"2244\r\n3672 {CANARY_LINE}\r\n".encode()},
            InvalidSelectionIdError,
            f"token 2 on line 2 of the ID file 'c.txt' {CID_RULE}",
        ),
        (
            '[[source]]\nid = "pubchem"\n[source.select.assays]\nids_file = "a.txt"',
            {"a.txt": f"{CANARY_LINE}\n".encode()},
            InvalidSelectionIdError,
            f"token 1 on line 1 of the ID file 'a.txt' {AID_RULE}",
        ),
        (
            f'{COMPOUNDS}ids_file = "c.txt"',
            {"c.txt": f"2244\n{CANARY_DIGITS}\n".encode()},
            InvalidSelectionIdError,
            (
                "token 1 on line 2 of the ID file 'c.txt' is out of range: a compound"
                " ID is at most 2^53 - 1"
            ),
        ),
        (
            '[[source]]\nid = "rcsb"\n[source.select]\nids_file = "pdb_ids.txt"',
            {"pdb_ids.txt": f"6OAV\n1HHB\n{CANARY_LINE}".encode() + b"\xff\n"},
            InvalidUnicodeError,
            (
                "the ID file 'pdb_ids.txt' is not well-formed UTF-8 at offset"
                f" {len(CANARY_LINE) + 10}, on line 3"
            ),
        ),
        (
            (
                '[[source]]\nid = "rcsb"\n[source.select]\n'
                f'ids = ["pdb_00006oav", "{CANARY_LINE}"]'
            ),
            {},
            InvalidSelectionIdError,
            f"source[0].select.ids[1] {PDB_RULE}",
        ),
        (
            f'[[source]]\nid = "rcsb"\n{COMPOUNDS}ids = ["2244", "{CANARY_LINE}"]',
            {},
            InvalidSelectionIdError,
            f"source[1].select.compounds.ids[1] {CID_RULE}",
        ),
        (
            (
                '[[source]]\nid = "pubchem"\n[source.select.assays]\n'
                f'ids = ["{CANARY_LINE}"]'
            ),
            {},
            InvalidSelectionIdError,
            f"source[0].select.assays.ids[0] {AID_RULE}",
        ),
        (
            f'[[source]]\nid = "rcsb"\n[source.select]\nids = "{CANARY_LINE}"',
            {},
            InvalidRecipeError,
            "source[0].select.ids: Input should be a valid tuple",
        ),
        (
            f'{COMPOUNDS}ids = ["2244", {CANARY_NUMBER}]',
            {},
            InvalidRecipeError,
            "source[0].select.compounds.ids[1]: Input should be a valid string",
        ),
        (
            f'{COMPOUNDS}ids = ["2244", {CANARY_DIGITS}]',
            {},
            InvalidRecipeError,
            (
                "the recipe is outside the TOML limits of the lock specification:"
                " an integer outside the 64-bit range, at line 6"
            ),
        ),
        (IN_A_LIST, {}, InvalidRecipeError, _not_toml(IN_A_LIST)),
    ],
    ids=[
        "pdb-file",
        "dotenv-file",
        "cid-file-crlf",
        "aid-file",
        "cid-file-out-of-range",
        "file-not-utf-8",
        "pdb-list",
        "cid-list-second-source",
        "aid-list",
        "list-of-the-wrong-type",
        "list-element-of-the-wrong-type",
        "list-integer-outside-64-bits",
        "list-not-toml",
    ],
)
def test_an_error_never_shows_what_an_id_file_or_list_holds(
    tables: str, files: dict[str, bytes], error: type[ProvsnapError], message: str
) -> None:
    """A canary yields an error that names its place, and shows no secret.

    No error is chained to another, such as one of `tomllib` or pydantic,
    that could hold the secret.
    """
    raised = _raised(lambda: normalize_recipe(_recipe(tables), files), error, message)
    assert raised.__cause__ is None
    assert raised.__context__ is None
    shown = _shown(raised)
    assert [text for text in shown if any(secret in text for secret in CANARIES)] == []


ID_MEMBERS = [
    ('[[source]]\nid = "rcsb"\n[source.select]\nids_file = "ids/a.txt"', "rcsb"),
    (f'{COMPOUNDS}ids_file = "ids/a.txt"', "compounds"),
    (
        '[[source]]\nid = "pubchem"\n[source.select.assays]\nids_file = "ids/a.txt"',
        "assays",
    ),
]
"""Each member that names an ID file, in a recipe that names `ids/a.txt`."""


@pytest.mark.parametrize(
    ("tables", "member"), ID_MEMBERS, ids=[member for _, member in ID_MEMBERS]
)
@pytest.mark.parametrize(
    ("data", "error", "message"),
    [
        (
            b"\xef\xbb\xbf6OAV",
            InvalidUnicodeError,
            "the ID file 'ids/a.txt' starts with a byte-order mark",
        ),
        (b" \r\n\t", InvalidSelectionError, "the ID file 'ids/a.txt' holds no ID"),
        (
            b"6OAV\n1HHB\n\n7\xffX\n",
            InvalidUnicodeError,
            "the ID file 'ids/a.txt' is not well-formed UTF-8 at offset 12, on line 4",
        ),
    ],
    ids=["byte-order-mark", "no-id", "not-utf-8"],
)
def test_a_fault_of_an_id_file_names_the_file(
    tables: str, member: str, data: bytes, error: type[ProvsnapError], message: str
) -> None:
    """A recipe may name several files, so each message says which one."""
    del member
    raised = _raised(
        lambda: normalize_recipe(_recipe(tables), {"ids/a.txt": data}), error, message
    )
    assert raised.__context__ is None


def _raised(
    call: Callable[[], object], error: type[ProvsnapError], message: str
) -> ProvsnapError:
    # As `raises_exactly`, and the error is returned for more checks.
    with pytest.raises(error) as caught:
        call()
    assert type(caught.value) is error
    assert str(caught.value) == message
    return caught.value


def _shown(error: BaseException) -> list[str]:
    # Everything that printing the error, or an error it is chained to, could
    # show: its text, its representation, its arguments, and its notes.
    shown: list[str] = []
    current: BaseException | None = error
    while current is not None:
        shown += [str(current), repr(current), *map(repr, current.args)]
        shown += getattr(current, "__notes__", [])
        current = current.__cause__ or current.__context__
    return shown


def test_the_check_of_what_an_error_shows_finds_a_secret() -> None:
    """The text, the arguments, the notes, and a chained error are all read."""
    inner = ValueError(b"x" + CANARY_DIGITS.encode())
    outer = InvalidSelectionIdError("ids[0] is not a PDB ID")
    outer.add_note(f"in {CANARY_LINE}")
    outer.__context__ = inner
    shown = _shown(outer)
    assert any(CANARY_LINE in text for text in shown)
    assert any(CANARY_DIGITS in text for text in shown)
    assert _shown(InvalidSelectionIdError("ids[0] is not a PDB ID")) == [
        "ids[0] is not a PDB ID",
        "InvalidSelectionIdError('ids[0] is not a PDB ID')",
        "'ids[0] is not a PDB ID'",
    ]


RECIPE_FIELDS: dict[str, dict[str, str]] = {
    "Recipe": {
        "name": "the recipe's name, of a fixed grammar",
        "version": "the recipe's version, of a fixed grammar",
        "source": "the source tables",
    },
    "RecipeSource": {
        "id": "a source ID, such as rcsb, which names a built-in adapter",
        "as_of": "a date",
        "release": "a release label, which upstream must list",
        "select": "the select table",
    },
    "RecipeSelect": {
        "ids": "ID tokens",
        "ids_file": "the path of an ID file in the recipe's directory",
        "record_sets": "short names of record sets",
        "files": "file kinds, such as mmcif",
        "results_content_type": (
            "RCSB structure content types (experimental, computational)"
        ),
        "search": "the RCSB Search API v2 query table",
        "headings": "heading entries",
        "linked_compounds": "a flag",
        "compounds": "the compounds table",
        "assays": "the assays table",
        "sources": "a source filter",
        "public": "the window",
        "query": "the query tables",
        "options": "adapter-specific options, as OPEN_FIELDS says",
    },
    "RecipeRcsbSearch": {
        "return_type": "RCSB Search API v2 return granularity",
        "filters": "structured RCSB Search API v2 attribute filters",
        "similarity": "RCSB Search API v2 similarity search clauses",
        "query": "inline raw RCSB Search API v2 JSON text",
        "query_file": (
            "the path of a raw RCSB Search API v2 JSON file in the recipe's"
            " directory"
        ),
    },
    "RecipeRcsbFilters": {
        "experimental_methods": "allowed experimental determination methods",
        "resolution_max": "maximum resolution in angstroms",
        "resolution_min": "minimum resolution in angstroms",
        "r_free_max": "maximum R-free value",
        "polymer_types": "allowed polymer entity types",
        "taxon_ids": "allowed NCBI taxonomy IDs",
        "uniprot_ids": "allowed UniProt accessions",
        "comp_ids": "required bound ligand chemical component IDs",
        "has_binding_affinity": "whether curated binding affinity data is required",
        "has_ligand": "whether at least one non-polymer ligand is required",
        "oligomeric_state": "allowed biological assembly oligomeric states",
        "sequence_length_min": "minimum polymer sequence length",
        "sequence_length_max": "maximum polymer sequence length",
        "plddt_min": "minimum global pLDDT score for CSMs",
    },
    "RecipeRcsbSimilarity": {
        "kind": "similarity search kind (sequence, structure, chemical)",
        "value": "target sequence, entry ID, or chemical descriptor",
        "sequence_type": "polymer sequence type (protein, dna, rna)",
        "evalue_cutoff": "sequence similarity E-value cutoff",
        "identity_cutoff": "sequence identity cutoff",
        "operator": "structure similarity match operator",
        "match_type": "chemical similarity match type",
        "descriptor_type": "chemical descriptor type (SMILES, InChI)",
        "assembly_id": "biological assembly identifier for structure similarity",
        "chain_id": "chain identifier (asym_id) for structure similarity",
    },
    "RecipeWindow": {"since": "a date", "before": "a date"},
    "RecipeSourceFilter": {
        "include": "DSNs or display names of PubChem's sources",
        "exclude": "DSNs or display names of PubChem's sources",
    },
    "RecipeSrcIdFilter": {
        "include": "src_id values of ChEMBL",
        "exclude": "src_id values of ChEMBL",
    },
    "RecipeQuery": {
        "name": "the short name of a record set",
        "sql": "query text, which runs in the SQL sandbox of ADR 0036",
        "sql_file": "the path of a query file in the recipe's directory",
        "id_prefix": "an _id prefix",
        "key": "column names",
        "public_year": "a column name",
        "source_column": "a column name",
        "sources": "a source filter",
        "columns": "field objects of a schema, as OPEN_FIELDS says",
    },
    "RecipeHeading": {
        "heading": "a heading of PubChem",
        "heading_type": "a heading type",
        "sources": "a source filter",
        "labels": "license IDs",
    },
    "RecipeCompounds": {
        "ids": "compound ID tokens",
        "ids_file": "the path of an ID file in the recipe's directory",
        "headings": "heading entries",
        "all_headings": "a flag",
    },
    "RecipeAssays": {
        "ids": "assay ID tokens",
        "ids_file": "the path of an ID file in the recipe's directory",
        "sources": "a source filter",
    },
}
"""Every field of every recipe model, in its order, with what it holds.

A recipe's values are TOML strings, numbers, booleans, and dates, so a field
that held a host or a URL would be a string, and only a reviewer can tell
what a string holds. A field that a change adds fails
`test_every_recipe_field_is_known` until a reviewer adds it here, saying what
it holds, which is never a host or a URL.
"""

HOST_WORDS = frozenset(
    {
        "addr",
        "address",
        "authority",
        "base",
        "domain",
        "dsn",
        "endpoint",
        "fqdn",
        "host",
        "hostname",
        "href",
        "ip",
        "link",
        "mirror",
        "netloc",
        "origin",
        "port",
        "proxy",
        "remote",
        "server",
        "site",
        "socket",
        "uri",
        "url",
        "website",
    }
)
"""Words that name a host or a URL, as a part of a field's name or its plural."""

VALUE_TYPES: tuple[object, ...] = (str, int, float, bool, dt.date, type(None))
"""The types of a recipe's values, TOML's own, none of which is a URL type."""

OPEN_FIELDS = {
    "RecipeQuery.columns": (
        "each column is a field object, which `parse_schema` refuses unless its"
        " members are exactly the base members and those of its role, and no such"
        " member names a host"
    ),
    "RecipeSelect.options": (
        "free-form options for a plugin adapter that declares `options` in its"
        " `SelectionRule`, checked by `check_json_native`; built-in sources refuse"
        " it, and a plugin's bound `AdapterContext` never accepts hosts from"
        " recipe options"
    ),
}
"""The fields that hold values of any type, each with what checks them."""


def _singulars(word: str) -> set[str]:
    # A word, and what it is if it is a plural: `mirrors`, `addresses`, and
    # `proxies` give `mirror`, `address`, and `proxy`.
    forms = {word}
    if word.endswith("s"):
        forms.add(word[:-1])
    if word.endswith("es"):
        forms.add(word[:-2])
    if word.endswith("ies"):
        forms.add(word[:-3] + "y")
    return forms


def _names_a_host(name: str) -> bool:
    lowered = name.lower()
    forms = {form for part in lowered.split("_") for form in _singulars(part)}
    return bool(HOST_WORDS & forms) or any(word in lowered for word in ("url", "host"))


def _types(annotation: object) -> Iterator[object]:
    # The types that a field's values may have, through `Annotated`, unions,
    # containers, and literals; a model is a type of its own, walked in turn.
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        yield from _types(typing.get_args(annotation)[0])
    elif origin is typing.Literal:
        yield from (type(value) for value in typing.get_args(annotation))
    elif origin in {typing.Union, types.UnionType, tuple, list, dict, set, frozenset}:
        for argument in typing.get_args(annotation):
            if argument is not Ellipsis:
                yield from _types(argument)
    else:
        yield annotation


def _models(root: type[BaseModel]) -> dict[str, type[BaseModel]]:
    # The model and every model that its fields hold, at any depth, by name.
    walked: dict[str, type[BaseModel]] = {}
    waiting = [root]
    while waiting:
        model = waiting.pop()
        if model.__name__ not in walked:
            walked[model.__name__] = model
            waiting += [
                kind
                for field in model.model_fields.values()
                for kind in _types(field.annotation)
                if isinstance(kind, type) and issubclass(kind, BaseModel)
            ]
    return walked


def _host_problems(root: type[BaseModel]) -> list[str]:
    # Each model, at any depth, that takes unknown keys, and each field that
    # could name a host or a URL, by its name or by its type; sorted.
    problems: list[str] = []
    for model in _models(root).values():
        if model.model_config.get("extra") != "forbid":
            problems.append(f"{model.__name__} takes unknown keys")
        for name, field in model.model_fields.items():
            where = f"{model.__name__}.{name}"
            spellings = {name, field.alias, field.validation_alias}
            if any(isinstance(s, str) and _names_a_host(s) for s in spellings):
                problems.append(f"{where} is named for a host or a URL")
            for kind in _types(field.annotation):
                problem = _type_problem(where, kind)
                if problem is not None:
                    problems.append(problem)
    return sorted(problems)


def _type_problem(where: str, kind: object) -> str | None:
    # A model is walked as a model of its own, and a value type of TOML holds
    # no host by its type; an open value is a problem unless it is one of the
    # fields that another model checks.
    if kind in VALUE_TYPES or (isinstance(kind, type) and issubclass(kind, BaseModel)):
        return None
    if kind is Any:
        return None if where in OPEN_FIELDS else f"{where} holds a value of any type"
    return f"{where} holds a {kind!r}"


def test_every_recipe_field_is_known() -> None:
    """Each field of each recipe model is one that a reviewer has listed."""
    assert {
        name: tuple(model.model_fields) for name, model in _models(Recipe).items()
    } == {name: tuple(fields) for name, fields in RECIPE_FIELDS.items()}


def test_no_recipe_field_names_a_host_or_a_url() -> None:
    """By name or by type, in every model that a recipe is read into."""
    assert _host_problems(Recipe) == []
    assert set(_models(Recipe)) == {
        "Recipe",
        "RecipeAssays",
        "RecipeCompounds",
        "RecipeHeading",
        "RecipeQuery",
        "RecipeRcsbFilters",
        "RecipeRcsbSearch",
        "RecipeRcsbSimilarity",
        "RecipeSelect",
        "RecipeSource",
        "RecipeSourceFilter",
        "RecipeSrcIdFilter",
        "RecipeWindow",
    }


def test_every_recipe_model_is_strict_frozen_and_closed() -> None:
    """The configuration that ADR 0010 sets, which mutation testing cannot reach."""
    for name, model in _models(Recipe).items():
        config = model.model_config
        assert (config.get("strict"), config.get("frozen"), config.get("extra")) == (
            True,
            True,
            "forbid",
        ), name


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    endpoint: str


class _Served(Model):
    base_url: str
    link: AnyUrl
    peer: ipaddress.IPv4Address
    open: _Open | None = None
    anything: dict[str, Any]
    name: str
    kind: typing.Literal["a", 1] = "a"
    sizes: Annotated[tuple[int, ...], "a note"] = ()
    hostName: str  # noqa: N815 - a name in the camel case of some APIs
    mirrors: tuple[str, ...] = ()
    proxies: tuple[str, ...] = ()
    ip_addresses: tuple[str, ...] = ()
    website: str = ""
    linked_ids: bool = False
    sources: tuple[str, ...] = ()


def test_the_walk_finds_each_way_to_name_a_host() -> None:
    """By name, by type, in a nested model, an open value, or an open model.

    A plural or a synonym counts. A name, a literal, an annotated tuple of
    numbers, a flag on linked IDs, and a list of sources are none of them.
    """
    assert set(_models(_Served)) == {"_Served", "_Open"}
    assert _host_problems(_Served) == [
        "_Open takes unknown keys",
        "_Open.endpoint is named for a host or a URL",
        "_Served.anything holds a value of any type",
        "_Served.base_url is named for a host or a URL",
        "_Served.hostName is named for a host or a URL",
        "_Served.ip_addresses is named for a host or a URL",
        f"_Served.link holds a {AnyUrl!r}",
        "_Served.link is named for a host or a URL",
        "_Served.mirrors is named for a host or a URL",
        f"_Served.peer holds a {ipaddress.IPv4Address!r}",
        "_Served.proxies is named for a host or a URL",
        "_Served.website is named for a host or a URL",
    ]


URL = 'url = "https://example.org"'


@pytest.mark.parametrize(
    ("tables", "where"),
    [
        (f'{URL}\n[[source]]\nid = "rcsb"', "url"),
        (f'[[source]]\nid = "rcsb"\n{URL}', "source[0].url"),
        (f'[[source]]\nid = "rcsb"\n[source.select]\n{URL}', "source[0].select.url"),
        (
            (
                '[[source]]\nid = "rcsb"\n[source.select]\n'
                'public = { since = 2020-01-01, url = "https://example.org" }'
            ),
            "source[0].select.public.url",
        ),
        (
            (
                '[[source]]\nid = "pubchem"\n[source.select.compounds]\n'
                f'ids = ["1"]\n{URL}'
            ),
            "source[0].select.compounds.url",
        ),
        (
            f'[[source]]\nid = "pubchem"\n[source.select.assays]\nids = ["1"]\n{URL}',
            "source[0].select.assays.url",
        ),
        (
            (
                '[[source]]\nid = "pubchem"\n[source.select.assays]\nids = ["1"]\n'
                'sources = { include = ["x"], url = "https://example.org" }'
            ),
            "source[0].select.assays.sources.url",
        ),
        (
            (
                '[[source]]\nid = "pubchem"\n[source.select]\n'
                'headings = [{ heading = "LogP", url = "https://example.org" }]'
            ),
            "source[0].select.headings[0].url",
        ),
        (QUERY.format(member=URL), "source[0].select.query[0].url"),
        (
            QUERY.format(member='sources = { include = [1], url = "https://x.org" }'),
            "source[0].select.query[0].sources.url",
        ),
    ],
    ids=[
        "recipe",
        "source",
        "select",
        "window",
        "compounds",
        "assays",
        "assay-sources",
        "heading",
        "query",
        "query-sources",
    ],
)
def test_a_url_key_is_refused_in_every_table_of_a_recipe(
    tables: str, where: str
) -> None:
    """Each model forbids unknown keys, so a `url` is reported, with exit 2."""
    with pytest.raises(InvalidRecipeError) as caught:
        _recipe(tables)
    assert type(caught.value) is InvalidRecipeError
    assert str(caught.value) == f"{where}: Extra inputs are not permitted"
    assert caught.value.exit_code == 2


def test_a_column_of_a_query_takes_no_url() -> None:
    """The one open field: the schema's rules of a field object close it.

    A column takes exactly the base members and those of its role, so no
    member of any role may name a host, and a `url` member is refused.
    """
    members = _BASE_MEMBERS.union(*(role.members for role in ROLES.values()))
    assert "role" in members
    assert "ref_to" in members
    assert sorted(member for member in members if _names_a_host(member)) == []
    member = 'sql = "SELECT 1"'
    tables = QUERY.format(member=member).replace(
        "nullable = false }", 'nullable = false, url = "https://example.org" }'
    )
    with raises_exactly(
        InvalidFieldError, "k: the members of the field do not fit the role None"
    ):
        normalize_recipe(_recipe(tables), {})
