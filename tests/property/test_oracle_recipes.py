# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier normalize a recipe into one `content`.

Covers "Recipe Normalization", "`closed`", and "`snapshot_id`" in the lock
specification (`docs/spec/lock-v1.md`): a recipe's identity, sources, IDs, pins,
windows, record sets, file kinds, and ChEMBL queries, the `closed` of its
window, and its `snapshot_id`. A recipe is drawn as a logical selection and
written as TOML text in one of many spellings. Its ID tokens come in any form,
case, and order, and with repeats; its lists come with repeats; its defaults
are spelled out or left out; and ID files and query files lie beside it.

A `pubchem` selection is drawn by the parts that "Window, Record Sets, and
Options" and the `pubchem` rules of "Options of the Built-in Sources" in the
lock specification define, and that ADR 0058 records. Those are whole
headings, named compounds with heading entries of their own or all headings,
and assays with a source filter, in any mix. Its heading entries restrict
to sources, to labels, or to both, and are written as headings, inline
tables, or arrays of tables. A source is named by its DSN or its display
name, resolved through PubChem's source table, and a label is checked against
the license registry of the run; both sides are given both. A ChEMBL query may
filter its rows by `src_id`, and an `rcsb` selection takes no source filter.
Each `pubchem` fault breaks one rule of those sections and gets examples of its
own. The answers of upstream for the compounds and the assays then fill the
`missing` lists, which each side accounts for with its own function.

The recipe model, with the TOML spelling of its members, belongs to provsnap,
as "Recipe Normalization" in the lock specification states. So the verifier's
side here is the verifier's own functions for each of its rules, called in turn
over the parsed TOML. That is the only glue, and the faults planted are those
that lock-v1 itself states, never a fault of the model's shape. Both sides then
assemble the same `content` around the normalized sources, with one placeholder
entry for each requested record set, and compare its canonical bytes and
`snapshot_id`.
"""

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping
from typing import NamedTuple, cast

import pytest
from exact_errors import untyped
from hypothesis import event, given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    AID_POOL,
    ANNOTATION_LABELS,
    ANNOTATION_SETS,
    BIOACTIVITY_SETS,
    CID_POOL,
    LINKED_POOL,
    OTHER_LICENSES,
    SOURCE_TABLE,
    Answers,
    agree,
    assay_answers,
    compound_answers,
    heading_entries,
    source_filters,
    window_outcomes,
)

from oracle.lockv1 import (
    PubChemRequest,
    account_pubchem,
    check_id_file,
    check_schema,
    check_selection_parts,
    check_window,
    closed,
    jcs,
    normalize_ids,
    pubchem_selection,
    query_key,
    query_names,
    query_public_year,
    query_sources,
    rcsb_selection,
    read_recipe_file,
    read_toml_1_0,
    recipe_query_text,
    resolve_pin,
    source_order,
    text_from_file,
)
from oracle.lockv1 import snapshot_id as oracle_snapshot_id
from oracle.lockv1.errors import fail
from oracle.lockv1.lock import STANDARD_FIELDS
from oracle.lockv1.records import ID_PREFIX
from provsnap._core.canonical import JsonValue, canonical_json, snapshot_id
from provsnap._core.dates import Excluded, closed_value
from provsnap._core.filters import SourceFilter
from provsnap._core.lock import validate_content
from provsnap._core.model import thaw_object
from provsnap._core.pubchem import AssayAnswer, PubchemAccounting, PubchemRequest
from provsnap._core.pubchem import account_pubchem as product_account_pubchem
from provsnap._core.queries import query_schema
from provsnap._core.recipe import (
    AnnotationLabels,
    Listed,
    NormalizedSource,
    Release,
    normalize_recipe,
    parse_recipe,
    recipe_files,
    select_value,
)
from provsnap._core.recipe import resolve_pin as product_resolve_pin
from provsnap._core.selection import LabelRegistry

type Json = dict[str, object]

RELEASES: dict[str, list[dict[str, str]] | None] = {
    "rcsb": [
        {"release": "2026_45", "date": "2026-11-11"},
        {"release": "2026_46", "date": "2026-11-18"},
        {"release": "2026_47", "date": "2026-11-25"},
        {"release": "2026_47a", "date": "2026-11-25"},
    ],
    "chembl": [
        {"release": "35", "date": "2025-01-01"},
        {"release": "36", "date": "2025-07-01"},
        {"release": "37", "date": "2026-05-01"},
    ],
    "pubchem": None,
}
"""The releases upstream reports: weekly RCSB updates, two on one date, and
ChEMBL releases. PubChem has none, so it is rolling."""

AS_OF_DAYS = (
    "2024-12-31",
    "2025-01-01",
    "2025-06-30",
    "2026-05-01",
    "2026-11-10",
    "2026-11-11",
    "2026-11-17",
    "2026-11-18",
    "2026-11-25",
    "2026-11-26",
)
"""As-of dates on, between, before, and after those releases."""

EMPTY_ROOT = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
PLACEHOLDER = "sha256:" + "11" * 32

REGISTRY = {"version": "2026.11.0", "sha256": "sha256:" + "7b" * 32}
"""The version and the digest of the license registry of the run."""

PRODUCT_LABELS = AnnotationLabels(
    registry=LabelRegistry.model_validate(REGISTRY),
    labels=tuple(sorted(ANNOTATION_LABELS)),
)
"""The registry of the run as provsnap takes it, for the labels of `pubchem`."""

ORACLE_REGISTRY = {**REGISTRY, "annotation_license_ids": list(ANNOTATION_LABELS)}
"""The registry of the run as the verifier takes it: its version, its digest,
and the license IDs that its rules assign to `pubchem.annotations`."""


RELEASE_SRC_IDS = ("0", "1", "9", "37", "38", "9007199254740991")
"""The `src_id` values that the source table of the pinned ChEMBL release holds."""

PRODUCT_LISTED = Listed.model_validate(
    {"pubchem_sources": list(SOURCE_TABLE), "chembl_src_ids": RELEASE_SRC_IDS}
)
"""What upstream lists for the source filters, as provsnap takes it: PubChem's
source table and the `src_id` values of the ChEMBL release."""

ORACLE_SOURCE_TABLE = [dict(row) for row in SOURCE_TABLE]
"""PubChem's source table, as the verifier takes it."""


def _resolves_to(name: str) -> set[str]:
    # The DSNs that a name of a source resolves to, for drawing names that
    # resolve to one source. An empty display name names no source.
    return {
        row["dsn"]
        for row in SOURCE_TABLE
        if name == row["dsn"] or (row["name"] and name == row["name"])
    }


NAMES_OF = {
    dsn: [name for name in (dsn, row["name"]) if _resolves_to(name) == {dsn}]
    for row in SOURCE_TABLE
    for dsn in (row["dsn"],)
}
"""The names by which a recipe can write each DSN: the DSN, the display name,
or both, where the name names that source alone."""


class Written(dict[str, object]):
    """A source filter that the recipe writes exactly as given, such as a faulty one."""


class Upstream(NamedTuple):
    """What upstream answered in the run, for a `pubchem` source.

    Attributes:
        compounds: The answer for each named or linked compound.
        linked: The compounds that the annotations of whole headings link.
        assays: The answer for each requested assay.
    """

    compounds: Answers
    linked: list[str]
    assays: Answers


@st.composite
def upstreams(draw: st.DrawFn) -> Upstream:
    """Draw what upstream answered for every ID that a selection may ask about.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The answers, and the compounds that annotations link.
    """
    linked = draw(st.lists(st.sampled_from(LINKED_POOL), max_size=5))
    return Upstream(draw(compound_answers()), linked, draw(assay_answers()))


class Table(dict[str, object]):
    """A table that the recipe writes under a header of its own."""


class TableArray(list[dict[str, object]]):
    """An array of tables, which the recipe writes as one header for each table."""


def toml_string(text: str) -> str:
    """Write a TOML basic string.

    Args:
        text: The string.

    Returns:
        The quoted string, every character that must be escaped escaped.
    """
    out = []
    for char in text:
        if char in '"\\':
            out.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def toml_value(value: object) -> str:  # noqa: PLR0911 - one return for each kind of TOML value
    """Write a TOML value: a string, a boolean, an integer, a date, a list, or a table.

    Args:
        value: The value. A `Literal` is written as its text.

    Returns:
        The TOML text, on one line.
    """
    if isinstance(value, Literal):
        return value.text
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    table = cast("dict[str, object]", value)
    return (
        "{ "
        + ", ".join(f"{key} = {toml_value(item)}" for key, item in table.items())
        + " }"
    )


class Literal:
    """TOML text written as it is, such as a date-time where a date belongs.

    Attributes:
        text: The text.
    """

    def __init__(self, text: str) -> None:
        """Hold the text.

        Args:
            text: The TOML text.
        """
        self.text = text


def write_recipe(recipe: Json) -> str:
    """Write a recipe as TOML text.

    Args:
        recipe: The recipe, in provsnap's spelling of its members.

    Returns:
        The text.
    """
    lines = [f"{key} = {toml_value(recipe[key])}" for key in recipe if key != "source"]
    for source in cast("list[Json]", recipe.get("source", [])):
        lines += ["", "[[source]]"]
        lines += [
            f"{key} = {toml_value(value)}"
            for key, value in source.items()
            if key != "select"
        ]
        select = cast("Json | None", source.get("select"))
        if select is not None:
            lines += table_lines("source.select", select)
    return "\n".join(lines) + "\n"


def table_lines(path: str, table: Json) -> list[str]:
    """Write a table under its header, and the tables that it holds after it.

    TOML puts every plain key of a table before the first header that follows.

    Args:
        path: The table's dotted key.
        table: Its members. A `Table` member is a table of its own, and a
            `TableArray` member an array of tables.

    Returns:
        The lines.
    """
    lines = [f"[{path}]"]
    nested: list[str] = []
    for key, value in table.items():
        if isinstance(value, Table):
            nested += table_lines(f"{path}.{key}", value)
        elif isinstance(value, TableArray):
            for item in value:
                nested.append(f"[[{path}.{key}]]")
                nested += [f"{name} = {toml_value(v)}" for name, v in item.items()]
        else:
            lines.append(f"{key} = {toml_value(value)}")
    return lines + nested


PDB_IDS = ("6oav", "1abc", "4hhb", "9xyz")


@st.composite
def pdb_tokens(draw: st.DrawFn) -> str:
    """Draw a PDB ID token, in either form and any letter case.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The token.
    """
    short = draw(st.sampled_from(PDB_IDS))
    token = short if draw(st.booleans()) else "pdb_0000" + short
    return "".join(char.upper() if draw(st.booleans()) else char for char in token)


def _with_repeats(draw: st.DrawFn, items: list[str]) -> list[str]:
    # The list in random order, some items twice: normalization deduplicates
    # and sorts it.
    if not items:
        return items
    return draw(
        st.permutations(items + draw(st.lists(st.sampled_from(items), max_size=2)))
    )


@st.composite
def windows(draw: st.DrawFn) -> dict[str, object]:
    """Draw a recipe's window on the public date.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        `public`: one or both bounds, as TOML local dates.
    """
    since = dt.date(2019, 1, 1) + dt.timedelta(days=draw(st.integers(0, 900)))
    before = since + dt.timedelta(days=draw(st.integers(1, 900)))
    bounds = draw(st.sampled_from(("both", "since", "before")))
    return {
        key: day
        for key, day in (("since", since), ("before", before))
        if bounds in {"both", key}
    }


def id_member(
    draw: st.DrawFn, tokens: list[str], path: str, files: dict[str, bytes]
) -> Json:
    """Write an ID list, in the recipe or in an ID file.

    Args:
        draw: Hypothesis's draw function.
        tokens: The ID tokens.
        path: Where an ID file lies.
        files: The recipe's side files, to which an ID file is added.

    Returns:
        The `ids` or `ids_file` member of the table that names the IDs.
    """
    if draw(st.booleans()):
        return {"ids": tokens}
    separators = st.text(" \t\n\r\x0c\x0b", min_size=1, max_size=3)
    text = draw(st.just("") | separators) + "".join(
        token + draw(separators) for token in tokens
    )
    files[path] = text.encode()
    return {"ids_file": path}


QUERY_COLUMNS = (
    {"name": "activity_id", "type": "int", "nullable": False},
    {"name": "assay_key", "type": "string", "nullable": False},
    {"name": "standard_value", "type": "float64"},
    {"name": "standard_relation", "type": "string", "hashed": True},
    {"name": "year", "type": "int", "nullable": True},
    {"name": "src_id", "type": "int"},
    {"name": "flags", "type": "list<string>", "hashed": False},
    {
        "name": "units",
        "type": "string",
        "role": "property",
        "unit": "1",
        "method": "as given",
    },
)
"""Declared columns of a query, some attributes left to their defaults."""


@st.composite
def queries(draw: st.DrawFn, name: str, files: dict[str, bytes]) -> dict[str, object]:
    """Draw one ChEMBL query declaration.

    Args:
        draw: Hypothesis's draw function.
        name: The query's name.
        files: The recipe's side files, to which a query file may be added.

    Returns:
        The `[[source.select.query]]` table.
    """
    columns = draw(st.permutations([dict(column) for column in QUERY_COLUMNS]))
    columns = columns[: draw(st.integers(2, len(columns)))]
    keyable = [
        str(c["name"])
        for c in columns
        if c["type"] in {"int", "string"} and c.get("nullable") is False
    ]
    if not keyable:
        columns.append({"name": "activity_id", "type": "int", "nullable": False})
        keyable = ["activity_id"]
    for column in columns:
        if draw(st.integers(0, 3)) == 0:
            # Spell out the defaults of a column that TOML can write.
            column.setdefault("nullable", True)
            column.setdefault("hashed", True)
    query: dict[str, object] = {"name": name}
    sql = draw(
        st.sampled_from(
            (
                "SELECT 1",
                "-- \u00b5 comment\nSELECT a.activity_id\nFROM activities a\n",
                "SELECT *\r\nFROM t\r\n",
            )
        )
    )
    if draw(st.booleans()):
        query["sql"] = sql
    else:
        path = f"queries/{name}.sql"
        files[path] = sql.encode()
        query["sql_file"] = path
    query["id_prefix"] = draw(
        st.sampled_from(("chembl.activity", "chembl.assay", "x9.y_z-w"))
    )
    query["key"] = draw(
        st.permutations(
            draw(st.lists(st.sampled_from(keyable), min_size=1, unique=True))
        )
    )
    years = [str(c["name"]) for c in columns if c["type"] == "int"]
    if years and draw(st.booleans()):
        query["public_year"] = draw(st.sampled_from(years))
    if draw(st.booleans()):
        # A source filter on the `src_id` of each row, of tokens that the
        # release holds, as integers or strings, with leading zeros.
        if not any(column["name"] == "src_id" for column in columns):
            columns.append({"name": "src_id", "type": "int"})
        query["source_column"] = "src_id"
        kind = draw(st.sampled_from(("include", "exclude")))
        query["sources"] = {kind: draw(st.lists(SRC_ID_TOKENS, min_size=1))}
    query["columns"] = columns
    return query


SRC_ID_TOKENS = st.sampled_from(
    (37, "37", "037", "0000000000000000037", 0, "000", 9, 9007199254740991)
)
"""Tokens of `src_id` values that the release holds, as integers and strings."""


def _pin(draw: st.DrawFn, table: Json, source: str) -> None:
    # An as-of date inside the release history, or a listed release.
    releases = RELEASES[source]
    if releases is None:
        return
    if draw(st.booleans()):
        days = [day for day in AS_OF_DAYS if _in_history(day, releases)]
        table["as_of"] = dt.date.fromisoformat(draw(st.sampled_from(days)))
    else:
        table["release"] = draw(
            st.sampled_from([entry["release"] for entry in releases])
        )


def _rcsb_select(draw: st.DrawFn, files: dict[str, bytes]) -> Json:
    # Record sets and file kinds, stated or defaulted.
    select: Json = {}
    if draw(st.booleans()):
        tokens = draw(st.lists(pdb_tokens(), min_size=1, max_size=4))
        select = id_member(draw, _with_repeats(draw, tokens), "ids/rcsb.txt", files)
    record_sets = draw(
        st.none() | st.lists(st.sampled_from(RCSB_RECORD_SETS), min_size=1)
    )
    kinds = draw(st.lists(st.sampled_from(("mmcif", "bcif")), max_size=3))
    if record_sets is not None:
        select["record_sets"] = _with_repeats(draw, record_sets)
        if "files" not in record_sets:
            kinds = []
    # An empty list of kinds is the same as none stated.
    if kinds or draw(st.booleans()):
        select["files"] = _with_repeats(draw, kinds)
    return select


def _chembl_select(draw: st.DrawFn, files: dict[str, bytes]) -> Json:
    # The record sets are the queries.
    names = draw(
        st.lists(st.sampled_from(QUERY_NAMES), min_size=1, max_size=3, unique=True)
    )
    return {"query": TableArray(draw(queries(name, files)) for name in names)}


type Spec = dict[str, object]
"""A `pubchem` selection as a recipe states it, before it is spelled as TOML.

Its heading entries are in the form of a lock and its IDs canonical; the
writer spells them anew. `id_tokens`, `ids_file`, `assay_tokens`, and
`assays_file` hold what a fault writes as it is."""

PUBCHEM_PARTS = ("headings", "ids", "assays")
"""The three parts of a `pubchem` selection: whole headings, named compounds,
and assays."""


@st.composite
def pubchem_specs(draw: st.DrawFn, needs: frozenset[str] = frozenset()) -> Spec:
    """Draw a valid `pubchem` selection.

    Args:
        draw: Hypothesis's draw function.
        needs: What the selection has: a part of `PUBCHEM_PARTS`, or the
            lack of one as `no` and its name; `record sets`, stated record
            sets; `window`; `linked`, linked compounds taken; and
            `compound headings`, heading entries of the named compounds.

    Returns:
        The selection. A window stands beside named compounds only, and beside
        whole headings only with `linked_compounds` false. Stated record sets
        are fed by the parts, and each part feeds one of them.
    """
    stated = {part for part in PUBCHEM_PARTS if part in needs}
    allowed = [part for part in PUBCHEM_PARTS if f"no {part}" not in needs]
    stated |= {part for part in allowed if draw(st.booleans())}
    if not stated:
        stated.add(draw(st.sampled_from(allowed)))
    spec: Spec = {}
    if "headings" in stated:
        spec["headings"] = draw(heading_entries(min_size=1))
    if "ids" in stated:
        spec |= _named_compounds(draw, needs)
    if "assays" in stated:
        spec |= _assays(draw)
    if "headings" in stated:
        linked = draw(st.none() | st.booleans())
        if "window" in spec:
            linked = False
        elif "linked" in needs:
            linked = True
        spec["linked"] = linked
    if "record sets" in needs or draw(st.booleans()):
        spec["record_sets"] = pubchem_record_sets(draw, spec)
    if spec.get("headings") and spec.get("linked") is None and draw(st.booleans()):
        # Spelled out, linked_compounds is true exactly when the record sets
        # hold compounds, which the default record sets of whole headings do.
        record_sets = cast("list[str] | None", spec.get("record_sets"))
        spec["linked"] = record_sets is None or "compounds" in record_sets
    return spec


def _assays(draw: st.DrawFn) -> Spec:
    # Assays, with a source filter on their depositors or none.
    assays: Spec = {
        "assays": draw(
            st.lists(st.sampled_from(AID_POOL), min_size=1, max_size=4, unique=True)
        )
    }
    assays["assay_sources"] = draw(source_filters())
    return assays


def _named_compounds(draw: st.DrawFn, needs: frozenset[str]) -> Spec:
    # Named compounds, with all headings, heading entries, or neither, and
    # perhaps a window.
    named: Spec = {
        "ids": draw(
            st.lists(st.sampled_from(CID_POOL), min_size=1, max_size=4, unique=True)
        )
    }
    every = draw(st.none() | st.booleans())
    if "compound headings" in needs:
        every = draw(st.sampled_from((None, False)))
    named["all_headings"] = every
    named["compound_headings"] = (
        []
        if every is True
        else draw(heading_entries(min_size=int("compound headings" in needs)))
    )
    if "window" in needs or ("no window" not in needs and draw(st.booleans())):
        named["window"] = draw(windows())
    return named


def pubchem_record_sets(draw: st.DrawFn, spec: Spec) -> list[str]:
    """Draw record sets that a `pubchem` selection's parts feed, each part one at least.

    Args:
        draw: Hypothesis's draw function.
        spec: The selection, with its parts and `linked_compounds`.

    Returns:
        The record sets, sorted.
    """

    def some(names: tuple[str, ...]) -> set[str]:
        return set(draw(st.lists(st.sampled_from(names), min_size=1, unique=True)))

    chosen: set[str] = set()
    if spec.get("headings"):
        chosen |= some(ANNOTATION_SETS)
        linked = spec.get("linked")
        if linked is True or (linked is None and draw(st.booleans())):
            chosen.add("compounds")
    if spec.get("ids") is not None:
        if spec.get("all_headings") or spec.get("compound_headings"):
            chosen |= some(ANNOTATION_SETS)
            if draw(st.booleans()):
                chosen.add("compounds")
        else:
            chosen.add("compounds")
    if spec.get("assays") is not None:
        chosen |= some(BIOACTIVITY_SETS)
    return sorted(chosen)


def _entry_value(draw: st.DrawFn, entry: dict[str, object]) -> object:
    # One heading entry, spelled as a recipe may: the heading alone, or a table
    # with the default heading type spelled out or not, and its restrictions
    # in any order and with repeats.
    table: dict[str, object] = {"heading": entry["heading"]}
    if entry["heading_type"] != "Compound" or draw(st.booleans()):
        table["heading_type"] = entry["heading_type"]
    written = _filter_value(draw, entry["sources"])
    if written is not None:
        table["sources"] = written
    labels = cast("list[str] | None", entry["labels"])
    if labels is not None:
        table["labels"] = _with_repeats(draw, list(labels))
    if list(table) == ["heading"] and draw(st.booleans()):
        return table["heading"]
    return {key: table[key] for key in draw(st.permutations(list(table)))}


def _filter_value(draw: st.DrawFn, value: object) -> Json | None:
    # A source filter as a recipe writes it: one list of names, each DSN by
    # any name that names it alone, in any order and with repeats. A filter
    # of a fault is written as it is, and none is not written.
    if isinstance(value, Written):
        return dict(value)
    lists = cast("dict[str, list[str] | None]", value)
    for kind, dsns in lists.items():
        if dsns is not None:
            names = [draw(st.sampled_from(NAMES_OF[dsn])) for dsn in dsns]
            return {kind: _with_repeats(draw, names)}
    return None


def _entries_value(
    draw: st.DrawFn, entries: list[dict[str, object]]
) -> list[object] | TableArray:
    # A list of heading entries: an array of headings and inline tables, or an
    # array of tables. An entry may come twice, spelled anew, and is one entry.
    spelled = [_entry_value(draw, entry) for entry in entries]
    if entries and draw(st.booleans()):
        spelled.append(_entry_value(draw, draw(st.sampled_from(entries))))
    spelled = draw(st.permutations(spelled))
    if spelled and draw(st.booleans()):
        return TableArray(
            {"heading": item} if isinstance(item, str) else cast("Json", item)
            for item in spelled
        )
    return spelled


def _tokens(draw: st.DrawFn, ids: object) -> list[str]:
    # Canonical IDs as tokens, with leading zeros, in any order, some twice.
    tokens = [
        draw(st.sampled_from(("", "0", "00"))) + one for one in cast("list[str]", ids)
    ]
    return _with_repeats(draw, tokens)


def write_pubchem(draw: st.DrawFn, spec: Spec, files: dict[str, bytes]) -> Json:
    """Spell a `pubchem` selection as the `[source.select]` table of a recipe.

    Args:
        draw: Hypothesis's draw function.
        spec: The selection.
        files: The recipe's side files, to which ID files are added.

    Returns:
        The table, with the compounds and the assays as tables of their own.
        An empty list of heading entries, which states nothing, and the
        defaults of `all_headings` and `linked_compounds` are spelled out at
        random.
    """
    select: Json = {}
    if spec.get("headings") is not None:
        select["headings"] = _entries_value(draw, cast("list[Json]", spec["headings"]))
    elif spec.get("linked") is None and draw(st.booleans()):
        select["headings"] = []
    if spec.get("linked") is not None:
        select["linked_compounds"] = spec["linked"]
    if spec.get("record_sets") is not None:
        select["record_sets"] = _with_repeats(
            draw, list(cast("list[str]", spec["record_sets"]))
        )
    if spec.get("window") is not None:
        select["public"] = spec["window"]
    compounds = _compounds_table(draw, spec, files)
    if compounds:
        select["compounds"] = compounds
    assays = Table(
        _id_list(draw, spec, ("assays", "assay_tokens", "assays_file"), files)
    )
    written = _filter_value(draw, spec.get("assay_sources", {"include": None}))
    if written is not None:
        assays["sources"] = written
    if assays:
        select["assays"] = assays
    if "selection_sources" in spec:
        select["sources"] = dict(cast("Written", spec["selection_sources"]))
    return {key: select[key] for key in draw(st.permutations(list(select)))}


_ID_FILES = {"ids": "ids/pubchem.txt", "assays": "ids/aids.txt"}


def _id_list(
    draw: st.DrawFn, spec: Spec, members: tuple[str, str, str], files: dict[str, bytes]
) -> Json:
    # The `ids` or `ids_file` member of the compounds or the assays table:
    # tokens or file bytes that a fault gives, written as they are, or the
    # canonical IDs, spelled anew.
    canonical, tokens, file = members
    path = _ID_FILES[canonical]
    if tokens in spec:
        return {"ids": spec[tokens]}
    if file in spec:
        files[path] = cast("bytes", spec[file])
        return {"ids_file": path}
    if spec.get(canonical) is None:
        return {}
    return id_member(draw, _tokens(draw, spec[canonical]), path, files)


def _compounds_table(draw: st.DrawFn, spec: Spec, files: dict[str, bytes]) -> Table:
    # The named compounds, with the default of `all_headings` spelled out at
    # random, and an empty list of heading entries, which states nothing.
    compounds = Table(_id_list(draw, spec, ("ids", "id_tokens", "ids_file"), files))
    if spec.get("all_headings") is not None:
        compounds["all_headings"] = spec["all_headings"]
    elif spec.get("ids") is not None and draw(st.booleans()):
        compounds["all_headings"] = False
    if spec.get("compound_headings"):
        entries = cast("list[Json]", spec["compound_headings"])
        compounds["headings"] = _entries_value(draw, entries)
    elif compounds and draw(st.booleans()):
        compounds["headings"] = []
    return compounds


def _pubchem_select(draw: st.DrawFn, files: dict[str, bytes]) -> Json:
    return write_pubchem(draw, draw(pubchem_specs()), files)


RCSB_RECORD_SETS = ("entries", "files", "ligands", "polymer_entities")
QUERY_NAMES = ("egfr_activities", "kinase_assays", "q1")
SELECTIONS = {
    "rcsb": _rcsb_select,
    "pubchem": _pubchem_select,
    "chembl": _chembl_select,
}


@st.composite
def sources(draw: st.DrawFn, source: str, files: dict[str, bytes]) -> Json:
    """Draw one valid `[[source]]` table.

    Args:
        draw: Hypothesis's draw function.
        source: `rcsb`, `pubchem`, or `chembl`.
        files: The recipe's side files.

    Returns:
        The table. A `pubchem` selection draws its own window, which needs
        named compounds.
    """
    table: Json = {"id": source}
    _pin(draw, table, source)
    select = SELECTIONS[source](draw, files)
    if source != "pubchem" and draw(st.booleans()):
        select["public"] = draw(windows())
    if select or draw(st.booleans()):
        table["select"] = select
    return table


def _in_history(day: str, releases: list[dict[str, str]]) -> bool:
    dates = [entry["date"] for entry in releases]
    return min(dates) <= day <= max(dates)


@st.composite
def recipes(draw: st.DrawFn, *, pubchem: bool = False) -> tuple[Json, dict[str, bytes]]:
    """Draw a valid recipe and the side files it names.

    Args:
        draw: Hypothesis's draw function.
        pubchem: Whether the recipe must have a `pubchem` source.

    Returns:
        The recipe, in provsnap's spelling, and each side file's bytes.
    """
    files: dict[str, bytes] = {}
    chosen = draw(
        st.lists(
            st.sampled_from(("rcsb", "pubchem", "chembl")), min_size=1, unique=True
        )
    )
    if pubchem and "pubchem" not in chosen:
        chosen.append("pubchem")
    recipe: Json = {
        "name": draw(st.sampled_from(("egfr-affinity", "a", "x.y_z-9"))),
        "version": draw(st.sampled_from(("0.1.0", "1", "2026.11+local_1", "V-2"))),
        "source": [draw(sources(source, files)) for source in chosen],
    }
    return recipe, files


type Planter = Callable[[st.DrawFn, Json, dict[str, bytes]], None]
"""A fault planted in place: in the recipe, or in one of its source tables,
with the recipe's side files beside it."""


def _sources_of(recipe: Json) -> list[Json]:
    return cast("list[Json]", recipe["source"])


def _select_of(table: Json) -> Json:
    return cast("Json", table.setdefault("select", {}))


def _drawn(member: str, choices: tuple[object, ...]) -> Planter:
    def plant(draw: st.DrawFn, table: Json, _: dict[str, bytes]) -> None:
        table[member] = draw(st.sampled_from(choices))

    return plant


def _selected(**members: tuple[object, ...]) -> Planter:
    # An ID list replaces an ID file, so that the selection states one of them.
    def plant(draw: st.DrawFn, table: Json, _: dict[str, bytes]) -> None:
        select = _select_of(table)
        if "ids" in members:
            select.pop("ids_file", None)
        for member, choices in members.items():
            select[member] = draw(st.sampled_from(choices))

    return plant


def _repinned(*choices: Json) -> Planter:
    def plant(draw: st.DrawFn, table: Json, _: dict[str, bytes]) -> None:
        table.pop("as_of", None)
        table.pop("release", None)
        table.update(draw(st.sampled_from(choices)))

    return plant


def _duplicate_source(draw: st.DrawFn, recipe: Json, _: dict[str, bytes]) -> None:
    _sources_of(recipe).append(dict(draw(st.sampled_from(_sources_of(recipe)))))


def _unknown_source(draw: st.DrawFn, recipe: Json, _: dict[str, bytes]) -> None:
    _sources_of(recipe).append(
        {"id": draw(st.sampled_from(("uniprot", "RCSB", "pdb")))}
    )


RECIPE_FAULTS: dict[str, tuple[Planter, str]] = {
    "name": (
        _drawn(
            "name",
            ("Egfr", "-a", "", "a b", "a" * 65, "\u00e9", "../../x", "/tmp/x"),  # noqa: S108 - names under test, never opened
        ),
        "recipe.invalid_name",
    ),
    "version": (
        _drawn("version", ("", ".1", "1 0", "1/2", "v" * 65)),
        "recipe.invalid_name",
    ),
    "duplicate source": (_duplicate_source, "recipe.duplicate_source"),
    "unknown source": (_unknown_source, "lock.unknown_source"),
}
"""Faults of the recipe as a whole: its name and version, a source named twice,
and a source without an adapter."""


def _with_byte_order_mark(text: str) -> bytes:
    return b"\xef\xbb\xbf" + text.encode()


def _with_toml_1_1(text: str) -> bytes:
    # The escape \e, which TOML 1.1.0 added, on the second line.
    return text.replace("\n", '\ncomment = "\\e"\n', 1).encode()


TEXT_FAULTS: dict[str, tuple[Callable[[str], bytes], str]] = {
    "byte-order mark": (_with_byte_order_mark, "canonical.invalid_unicode"),
    "TOML 1.1.0": (_with_toml_1_1, "recipe.invalid_structure"),
}
"""Faults of the recipe file's text: a byte-order mark, and text that is not
TOML 1.0.0."""

_DATE_TIMES = tuple(
    Literal(text)
    for text in ("2021-10-01T00:00:00Z", "2021-10-01T00:00:00", "07:32:00")
)
_DAY = dt.date(2021, 1, 1)
_BAD_WINDOWS = (
    {},
    {"since": _DAY, "before": _DAY},
    {"since": _DAY + dt.timedelta(days=1), "before": _DAY},
)
"""Windows with no bound, or with `since` not earlier than `before`."""

_BAD_WINDOW_BOUNDS = tuple(
    {bound: value} for bound in ("since", "before") for value in _DATE_TIMES
)
"""Windows with a date-time or a time of day where a date belongs."""

_BAD_PDB_IDS = (
    ["6oav", "6oa"],
    ["pdb_6oav"],
    ["PDB-00006oav"],
    [" 6oav"],
    ["6oav "],
    ["\uff16oav"],
    ["6o_v"],
)
_RCSB_PINS: tuple[Json, ...] = (
    {},
    {"as_of": dt.date(2026, 11, 20), "release": "2026_46"},
    {"release": "2026_48"},
    {"release": "2026-47"},
    {"release": ""},
    {"as_of": dt.date(2026, 11, 10)},
    {"as_of": dt.date(2026, 11, 26)},
)
"""Neither, both, a release that is not listed, and as-of dates before the
first release and after the newest one."""

RCSB_FAULTS: dict[str, tuple[Planter, str]] = {
    "PDB ID": (_selected(ids=_BAD_PDB_IDS), "recipe.invalid_id"),
    "empty ID list": (_selected(ids=([],)), "recipe.invalid_selection"),
    "unknown record set": (
        _selected(
            record_sets=(["entry"], ["Entries"], [], ["entries", "assemblies"]),
            files=([],),
        ),
        "recipe.invalid_selection",
    ),
    "kinds without files": (
        _selected(record_sets=(["entries"],), files=(["mmcif"], ["pdb"])),
        "recipe.invalid_selection",
    ),
    "headings": (_selected(headings=(["Toxicity"],)), "recipe.invalid_selection"),
    "linked compounds": (
        _selected(linked_compounds=(True, False)),
        "recipe.invalid_selection",
    ),
    "assays": (
        _selected(assays=(Table(ids=["1000"]), Table(sources={"exclude": ["NCGC"]}))),
        "recipe.invalid_selection",
    ),
    "source filter": (
        _selected(sources=({"include": ["DrugBank"]}, {"exclude": ["x"]})),
        "recipe.invalid_selection",
    ),
    "pin": (_repinned(*_RCSB_PINS), "recipe.invalid_pin"),
    "window": (_selected(public=_BAD_WINDOWS), "date.invalid_window"),
    "window bound": (_selected(public=_BAD_WINDOW_BOUNDS), "date.invalid"),
}
"""Faults of an `rcsb` source: its IDs, pin, window, and selection, which takes
none of the parts that only `pubchem` has."""

type Change = Callable[[st.DrawFn, Spec], None]
"""A fault planted in a `pubchem` selection before it is spelled."""

type EntryChange = Callable[[st.DrawFn, dict[str, object]], None]
"""A fault planted in one heading entry."""


def _pubchem_fault(needs: str, change: Change) -> Planter:
    # A fault that draws a selection with what it needs, and changes it.
    def plant(draw: st.DrawFn, table: Json, files: dict[str, bytes]) -> None:
        spec = draw(pubchem_specs(frozenset(needs.split(", ")) - {""}))
        change(draw, spec)
        table["select"] = write_pubchem(draw, spec, files)

    return plant


def _entry_change(change: EntryChange) -> Change:
    # A change to one heading entry, of either list.
    def apply(draw: st.DrawFn, spec: Spec) -> None:
        lists = [
            cast("list[dict[str, object]]", spec[key])
            for key in ("headings", "compound_headings")
            if spec.get(key)
        ]
        entries = draw(st.sampled_from(lists))
        index = draw(st.integers(0, len(entries) - 1))
        entries[index] = dict(entries[index])
        change(draw, entries[index])

    return apply


def _entry_set(member: str, choices: tuple[object, ...]) -> Change:
    def change(draw: st.DrawFn, entry: dict[str, object]) -> None:
        entry[member] = draw(st.sampled_from(choices))

    return _entry_change(change)


def _entry_add(member: str, choices: tuple[str, ...]) -> Change:
    # A restriction gains a name that breaks a rule.
    def change(draw: st.DrawFn, entry: dict[str, object]) -> None:
        stated = cast("list[str] | None", entry[member]) or []
        entry[member] = [*stated, draw(st.sampled_from(choices))]

    return _entry_change(change)


def _spec_set(member: str, choices: tuple[object, ...]) -> Change:
    def change(draw: st.DrawFn, spec: Spec) -> None:
        spec[member] = draw(st.sampled_from(choices))

    return change


def _no_part(draw: st.DrawFn, spec: Spec) -> None:
    # Record sets alone, or nothing at all.
    record_sets = spec.get("record_sets")
    spec.clear()
    if record_sets is not None and draw(st.booleans()):
        spec["record_sets"] = record_sets


def _differing_entries(draw: st.DrawFn, spec: Spec) -> None:
    # One heading again in one list, with another restriction to sources.
    entries = cast("list[dict[str, object]]", spec["headings"])
    entry = draw(st.sampled_from(entries))
    entries.append({**entry, "sources": _other_filter(entry["sources"])})


def _other_filter(value: object) -> dict[str, list[str] | None]:
    # A filter that differs from a heading entry's own.
    if value == {"exclude": None, "include": ["DrugBank"]}:
        return {"exclude": None, "include": None}
    return {"exclude": None, "include": ["DrugBank"]}


def _all_headings_beside_entries(_: st.DrawFn, spec: Spec) -> None:
    spec["all_headings"] = True


def _named_headings_without_ids(draw: st.DrawFn, spec: Spec) -> None:
    if draw(st.booleans()):
        spec["compound_headings"] = draw(heading_entries(min_size=1))
    else:
        spec["all_headings"] = draw(st.booleans())


def _linked_without_compounds(_: st.DrawFn, spec: Spec) -> None:
    # Without named compounds, only linked compounds fed `compounds`.
    spec["linked"] = True
    record_sets = cast("list[str]", spec["record_sets"])
    spec["record_sets"] = [name for name in record_sets if name != "compounds"]


def _window_without_ids(draw: st.DrawFn, spec: Spec) -> None:
    # Whole headings then take no linked compounds, so that the window breaks
    # one rule.
    spec["window"] = draw(windows())
    if spec.get("headings"):
        spec["linked"] = False
        record_sets = cast("list[str] | None", spec.get("record_sets"))
        if record_sets is not None:
            spec["record_sets"] = [name for name in record_sets if name != "compounds"]


def _window_beside_linked(draw: st.DrawFn, spec: Spec) -> None:
    spec["window"] = draw(windows())
    spec["linked"] = True
    record_sets = cast("list[str] | None", spec.get("record_sets"))
    if record_sets is not None and "compounds" not in record_sets:
        spec["record_sets"] = [*record_sets, "compounds"]


def _record_sets_changed(
    change: Callable[[st.DrawFn, list[str]], list[str]],
) -> Change:
    def apply(draw: st.DrawFn, spec: Spec) -> None:
        spec["record_sets"] = change(draw, cast("list[str]", spec["record_sets"]))

    return apply


def _unfed(draw: st.DrawFn, record_sets: list[str]) -> list[str]:
    # Without assays, nothing feeds a bioactivity record set.
    return [*record_sets, draw(st.sampled_from(BIOACTIVITY_SETS))]


def _without_bioactivities(_: st.DrawFn, record_sets: list[str]) -> list[str]:
    return [name for name in record_sets if name not in BIOACTIVITY_SETS]


def _without_annotations(_: st.DrawFn, record_sets: list[str]) -> list[str]:
    # The named compounds still feed `compounds`.
    kept = {name for name in record_sets if name not in ANNOTATION_SETS}
    return sorted({*kept, "compounds"})


def _unknown_record_set(draw: st.DrawFn, record_sets: list[str]) -> list[str]:
    unknown = ("Compounds", "assays", "entries", "annotation", "bioactivity_summary")
    return [*record_sets, draw(st.sampled_from(unknown))]


def _no_record_sets(_: st.DrawFn, __: list[str]) -> list[str]:
    return []


_BAD_IDS = (
    "0",
    "-1",
    "+2244",
    "22 44",
    "\u0662244",
    "9007199254740992",
    "1e3",
    "1000.2",
    "",
    "0x10",
)
"""Tokens that break the grammar of a compound ID and of an AID, or its range."""

_BLANK_FILES = (b" \t\n\r\x0c\x0b", b"")
_NOT_UTF8 = (b"\xef\xbb\xbf2244\n", b"2244 \xff\n", b"2244\xed\xa0\x80")
_BAD_HEADING_TYPES = ("compound", "COMPOUND", "Substance", "", "Compound ")
_RESERVED_LABELS = (
    "LicenseRef-provsnap-unverified",
    "licenseref-provsnap-CONFLICT",
    "LICENSEREF-PROVSNAP-UNVERIFIED",
)
_NOT_LICENSE_IDS = ("CC BY", "-MIT", "\u00e9", "MIT;GPL", "a" * 129)


_BOTH_LISTS = Written(include=["DrugBank"], exclude=["HSDB"])
_UNKNOWN_SOURCES = (
    Written(include=["DrugBank", "Nobody"]),
    Written(exclude=["drugbank lab "]),
    Written(include=["DRUGBANK"]),
    Written(include=["DrugBank", ""]),
)
"""Filters that name a source that the source table holds by no name, the
empty string among them, which is no display name."""

_AMBIGUOUS_SOURCES = (
    Written(include=["Shared Name"]),
    Written(exclude=["HSDB", "Crossed"]),
)
"""Filters that name a source by a name that the table gives to two sources:
as the display name of both, or as the DSN of one and the display name of
another."""


def _ids(*tokens: str) -> tuple[list[str], ...]:
    return tuple(["52", bad] for bad in tokens)


PUBCHEM_FAULTS: dict[str, tuple[Planter, str]] = {
    "CID": (
        _pubchem_fault("ids", _spec_set("id_tokens", _ids(*_BAD_IDS))),
        "recipe.invalid_id",
    ),
    "AID": (
        _pubchem_fault("assays", _spec_set("assay_tokens", _ids(*_BAD_IDS))),
        "recipe.invalid_id",
    ),
    "blank ID file": (
        _pubchem_fault("ids", _spec_set("ids_file", _BLANK_FILES)),
        "recipe.invalid_selection",
    ),
    "ID file not UTF-8": (
        _pubchem_fault("ids", _spec_set("ids_file", _NOT_UTF8)),
        "canonical.invalid_unicode",
    ),
    "empty AID list": (
        _pubchem_fault("assays", _spec_set("assay_tokens", ([],))),
        "recipe.invalid_selection",
    ),
    "blank AID file": (
        _pubchem_fault("assays", _spec_set("assays_file", _BLANK_FILES)),
        "recipe.invalid_selection",
    ),
    "AID file not UTF-8": (
        _pubchem_fault("assays", _spec_set("assays_file", _NOT_UTF8)),
        "canonical.invalid_unicode",
    ),
    "no part": (_pubchem_fault("", _no_part), "recipe.invalid_selection"),
    "empty heading": (
        _pubchem_fault("headings", _entry_set("heading", ("",))),
        "recipe.invalid_selection",
    ),
    "heading type": (
        _pubchem_fault("headings", _entry_set("heading_type", _BAD_HEADING_TYPES)),
        "recipe.invalid_selection",
    ),
    "empty sources": (
        _pubchem_fault(
            "headings",
            _entry_set("sources", (Written(include=[]), Written(exclude=[]))),
        ),
        "recipe.invalid_selection",
    ),
    "empty labels": (
        _pubchem_fault("headings", _entry_set("labels", ([],))),
        "recipe.invalid_selection",
    ),
    "source filter of both lists, or of none": (
        _pubchem_fault("headings", _entry_set("sources", (_BOTH_LISTS, Written()))),
        "recipe.invalid_selection",
    ),
    "label the registry assigns to no annotation": (
        _pubchem_fault("headings", _entry_add("labels", OTHER_LICENSES)),
        "recipe.invalid_selection",
    ),
    "reserved label": (
        _pubchem_fault("headings", _entry_add("labels", _RESERVED_LABELS)),
        "recipe.invalid_selection",
    ),
    "label that is not a license ID": (
        _pubchem_fault("headings", _entry_add("labels", _NOT_LICENSE_IDS)),
        "recipe.invalid_selection",
    ),
    "entries of one heading that differ": (
        _pubchem_fault("headings", _differing_entries),
        "recipe.invalid_selection",
    ),
    "all_headings beside heading entries": (
        _pubchem_fault("ids, compound headings", _all_headings_beside_entries),
        "recipe.invalid_selection",
    ),
    "named-compound headings without named compounds": (
        _pubchem_fault("no ids", _named_headings_without_ids),
        "recipe.invalid_selection",
    ),
    "linked_compounds without whole headings": (
        _pubchem_fault("no headings", _spec_set("linked", (False,))),
        "recipe.invalid_selection",
    ),
    "linked_compounds without compounds": (
        _pubchem_fault("headings, no ids, record sets", _linked_without_compounds),
        "recipe.invalid_selection",
    ),
    "source unknown to the source table": (
        _pubchem_fault("headings", _entry_set("sources", _UNKNOWN_SOURCES)),
        "recipe.invalid_selection",
    ),
    "assay source unknown to the source table": (
        _pubchem_fault("assays", _spec_set("assay_sources", _UNKNOWN_SOURCES)),
        "recipe.invalid_selection",
    ),
    "source filter of the whole selection": (
        _pubchem_fault(
            "", _spec_set("selection_sources", (Written(include=["DrugBank"]),))
        ),
        "recipe.invalid_selection",
    ),
    "assay sources without assays": (
        _pubchem_fault(
            "no assays",
            _spec_set(
                "assay_sources",
                (
                    {"exclude": None, "include": ["NCGC"]},
                    {"exclude": ["ChEMBL"], "include": None},
                ),
            ),
        ),
        "recipe.invalid_selection",
    ),
    "assay sources of both lists, or of none": (
        _pubchem_fault("assays", _spec_set("assay_sources", (_BOTH_LISTS, Written()))),
        "recipe.invalid_selection",
    ),
    "empty assay sources": (
        _pubchem_fault(
            "assays",
            _spec_set("assay_sources", (Written(include=[]), Written(exclude=[]))),
        ),
        "recipe.invalid_selection",
    ),
    "assay source named by two sources": (
        _pubchem_fault("assays", _spec_set("assay_sources", _AMBIGUOUS_SOURCES)),
        "recipe.invalid_selection",
    ),
    "window without named compounds": (
        _pubchem_fault("no ids", _window_without_ids),
        "recipe.invalid_selection",
    ),
    "window beside linked compounds": (
        _pubchem_fault("ids, headings", _window_beside_linked),
        "recipe.invalid_selection",
    ),
    "record set that no part feeds": (
        _pubchem_fault("no assays, record sets", _record_sets_changed(_unfed)),
        "recipe.invalid_selection",
    ),
    "part that feeds no record set": (
        _pubchem_fault(
            "assays, ids, record sets", _record_sets_changed(_without_bioactivities)
        ),
        "recipe.invalid_selection",
    ),
    "named-compound headings without annotation record sets": (
        _pubchem_fault(
            "ids, compound headings, no headings, record sets",
            _record_sets_changed(_without_annotations),
        ),
        "recipe.invalid_selection",
    ),
    "unknown record set": (
        _pubchem_fault("record sets", _record_sets_changed(_unknown_record_set)),
        "recipe.invalid_selection",
    ),
    "empty record sets": (
        _pubchem_fault("record sets", _record_sets_changed(_no_record_sets)),
        "recipe.invalid_selection",
    ),
    "window": (
        _pubchem_fault("ids, window", _spec_set("window", _BAD_WINDOWS)),
        "date.invalid_window",
    ),
    "window bound": (
        _pubchem_fault("ids, window", _spec_set("window", _BAD_WINDOW_BOUNDS)),
        "date.invalid",
    ),
    "pin": (
        _repinned({"as_of": dt.date(2026, 11, 25)}, {"release": "1"}),
        "recipe.invalid_pin",
    ),
}
"""Faults of a `pubchem` source: its compound IDs, AIDs, and ID files; its
parts and how they combine; its heading entries and their restrictions; its
depositor filter; its window; its record sets; and its pin. Each breaks one
rule."""


def _linked_by_default(*, compounds: bool) -> Change:
    # Whole headings that leave `linked_compounds` to its default, beside
    # stated record sets that hold `compounds` or leave it out.
    def apply(_: st.DrawFn, spec: Spec) -> None:
        spec["linked"] = None
        record_sets = set(cast("list[str]", spec["record_sets"]))
        if compounds:
            record_sets.add("compounds")
        else:
            record_sets.discard("compounds")
        spec["record_sets"] = sorted(record_sets)

    return apply


def _heading_in_both_parts(draw: st.DrawFn, spec: Spec) -> None:
    # One heading in both lists, with other restrictions in each.
    whole = cast("list[dict[str, object]]", spec["headings"])
    named = cast("list[dict[str, object]]", spec["compound_headings"])
    entry = draw(st.sampled_from(whole))
    kept = [other for other in named if other["heading"] != entry["heading"]]
    other_sources = _other_filter(entry["sources"])
    spec["compound_headings"] = [*kept, {**entry, "sources": other_sources}]


PUBCHEM_CORNERS: dict[str, tuple[Planter, str]] = {
    "linked_compounds false by default": (
        _pubchem_fault(
            "headings, no ids, record sets", _linked_by_default(compounds=False)
        ),
        ACCEPTED,
    ),
    "linked_compounds true by default": (
        _pubchem_fault(
            "headings, record sets, no window", _linked_by_default(compounds=True)
        ),
        ACCEPTED,
    ),
    "one heading in both parts": (
        _pubchem_fault("headings, ids, compound headings", _heading_in_both_parts),
        ACCEPTED,
    ),
}
"""Valid `pubchem` selections that a random draw seldom reaches, each with
examples of its own: whole headings whose `linked_compounds` follows stated
record sets, and one heading in both lists of heading entries."""

PUBCHEM_CASES = PUBCHEM_CORNERS | PUBCHEM_FAULTS
"""Every case of a `pubchem` source but the plain draw."""

type QueryChange = Callable[[st.DrawFn, Json, dict[str, bytes], list[Json]], None]


def _query_fault(change: QueryChange) -> Planter:
    def plant(draw: st.DrawFn, table: Json, files: dict[str, bytes]) -> None:
        declared = cast("list[Json]", _select_of(table)["query"])
        change(draw, draw(st.sampled_from(declared)), files, declared)

    return plant


def _bad_name(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    query.pop("sql_file", None)
    query |= {
        "name": draw(st.sampled_from(("Egfr", "9q", "", "a-b", "a" * 65))),
        "sql": "SELECT 1",
    }


def _repeated(
    _: st.DrawFn, query: Json, __: dict[str, bytes], declared: list[Json]
) -> None:
    declared.append(dict(query))


def _bad_key(draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]) -> None:
    key = cast("list[str]", query["key"])
    columns = cast("list[Json]", query["columns"])
    unfit = [
        [str(c["name"])]
        for c in columns
        if c.get("nullable") is not False or c["type"] not in {"int", "string"}
    ]
    query["key"] = draw(
        st.sampled_from(([], [*key, key[0]], ["no_such_column"], *unfit))
    )


def _bad_public_year(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    columns = cast("list[Json]", query["columns"])
    others = [str(c["name"]) for c in columns if c["type"] != "int"]
    query["public_year"] = draw(st.sampled_from(("no_such_column", *others)))


def _text_and_file(
    draw: st.DrawFn, query: Json, files: dict[str, bytes], _: list[Json]
) -> None:
    # A query gives exactly one of its text and a file.
    query.pop("sql", None)
    query.pop("sql_file", None)
    if draw(st.booleans()):
        files["queries/both.sql"] = b"SELECT 2"
        query |= {"sql": "SELECT 1", "sql_file": "queries/both.sql"}


def _empty_text(
    _: st.DrawFn, query: Json, __: dict[str, bytes], ___: list[Json]
) -> None:
    query.pop("sql_file", None)
    query["sql"] = ""


def _bad_query_file(
    draw: st.DrawFn, query: Json, files: dict[str, bytes], _: list[Json]
) -> None:
    query.pop("sql", None)
    query["sql_file"] = "queries/bad.sql"
    files["queries/bad.sql"] = draw(
        st.sampled_from(
            (b"\xef\xbb\xbfSELECT 1", b"SELECT \xff", b"SELECT \xed\xa0\x80")
        )
    )


def _bad_column_type(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    # A column that neither the key nor the publication year names, so that
    # only its type is wrong.
    named = {
        *cast("list[str]", query["key"]),
        query.get("public_year"),
        query.get("source_column"),
    }
    columns = cast("list[Json]", query["columns"])
    free = [column for column in columns if column["name"] not in named]
    bad = draw(st.sampled_from(("float32", "timestamp", "list<list<int>>", "Int")))
    if free:
        draw(st.sampled_from(free))["type"] = bad
    else:
        columns.append({"name": "extra_column", "type": bad})


def _filtered(query: Json, column: Json | None = None) -> None:
    # A source filter on a declared column, `src_id` unless another is given.
    column = column or {"name": "src_id", "type": "int"}
    columns = cast("list[Json]", query["columns"])
    if not any(found["name"] == column["name"] for found in columns):
        columns.append(column)
    query["source_column"] = column["name"]
    query.setdefault("sources", {"include": [37]})


def _filter_without_column(
    _: st.DrawFn, query: Json, __: dict[str, bytes], ___: list[Json]
) -> None:
    _filtered(query)
    query.pop("source_column")


def _column_without_filter(
    _: st.DrawFn, query: Json, __: dict[str, bytes], ___: list[Json]
) -> None:
    _filtered(query)
    query.pop("sources")


def _bad_source_column(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    # A column of type string, an unhashed one, or one not declared.
    choices = (
        {"name": "src_text", "type": "string"},
        {"name": "src_unhashed", "type": "int", "hashed": False},
        None,
    )
    column = draw(st.sampled_from(choices))
    if column is None:
        _filtered(query)
        query["source_column"] = "no_such_column"
    else:
        _filtered(query, dict(column))


def _bad_src_id(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    # A value that is not digits, that is above 2**53 - 1, or that the
    # release lacks.
    _filtered(query)
    ((kind, tokens),) = cast("dict[str, list[object]]", query["sources"]).items()
    bad = draw(st.sampled_from(_BAD_SRC_IDS))
    query["sources"] = {kind: draw(st.permutations([*tokens, bad]))}


def _bad_filter_lists(
    draw: st.DrawFn, query: Json, _: dict[str, bytes], __: list[Json]
) -> None:
    # Both lists, an empty list, or no list.
    _filtered(query)
    choices = ({"include": [37], "exclude": [9]}, {"include": []}, {})
    query["sources"] = draw(st.sampled_from(choices))


_BAD_SRC_IDS: tuple[object, ...] = (
    "3a",
    "-1",
    "",
    " 37",
    -1,
    "9007199254740992",
    9007199254740992,
    2,
    "0002",
    39,
)
"""Values of a `src_id` filter that are not digits, that are above
2**53 - 1, or that the source table of the release lacks."""

CHEMBL_FAULTS: dict[str, tuple[Planter, str]] = {
    "query name": (_query_fault(_bad_name), "recipe.invalid_selection"),
    "repeated query": (_query_fault(_repeated), "recipe.invalid_selection"),
    "key": (_query_fault(_bad_key), "recipe.invalid_selection"),
    "public year": (_query_fault(_bad_public_year), "recipe.invalid_selection"),
    "text and file": (_query_fault(_text_and_file), "recipe.invalid_selection"),
    "empty text": (_query_fault(_empty_text), "recipe.invalid_selection"),
    "query file not UTF-8": (
        _query_fault(_bad_query_file),
        "canonical.invalid_unicode",
    ),
    "column type": (_query_fault(_bad_column_type), "schema.invalid_field"),
    "source filter without its column": (
        _query_fault(_filter_without_column),
        "recipe.invalid_selection",
    ),
    "source column without a filter": (
        _query_fault(_column_without_filter),
        "recipe.invalid_selection",
    ),
    "source column that cannot hold a src_id": (
        _query_fault(_bad_source_column),
        "recipe.invalid_selection",
    ),
    "src_id": (_query_fault(_bad_src_id), "recipe.invalid_selection"),
    "source filter lists": (
        _query_fault(_bad_filter_lists),
        "recipe.invalid_selection",
    ),
    "headings": (_selected(headings=(["Toxicity"],)), "recipe.invalid_selection"),
    "pin": (
        _repinned({}, {"release": "38"}, {"release": "37.0"}, {"release": "chembl_37"}),
        "recipe.invalid_pin",
    ),
}
"""Faults of a `chembl` source: its queries, query files, selection, and pin."""

SOURCE_FAULTS = {
    "rcsb": RCSB_FAULTS,
    "chembl": CHEMBL_FAULTS,
}
"""The faults of the sources other than `pubchem`, whose faults each have
examples of their own."""


@st.composite
def faulty_recipes(draw: st.DrawFn) -> tuple[bytes, dict[str, bytes], str]:
    """Draw a recipe with at most one fault, outside its `pubchem` source.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The recipe file, its side files, and the condition that its fault
        gives, or `ACCEPTED`.
    """
    recipe, files = draw(recipes())
    tables = {str(table["id"]): table for table in _sources_of(recipe)}
    choices = ["none", "none", *RECIPE_FAULTS, *TEXT_FAULTS]
    choices += [
        f"{source}: {fault}"
        for source in tables
        if source in SOURCE_FAULTS
        for fault in SOURCE_FAULTS[source]
    ]
    choice = draw(st.sampled_from(choices))
    if choice == "none":
        return write_recipe(recipe).encode(), files, ACCEPTED
    if choice in TEXT_FAULTS:
        rewrite, code = TEXT_FAULTS[choice]
        return rewrite(write_recipe(recipe)), files, code
    if choice in RECIPE_FAULTS:
        plant, code = RECIPE_FAULTS[choice]
        plant(draw, recipe, files)
    else:
        source, fault = choice.split(": ")
        plant, code = SOURCE_FAULTS[source][fault]
        plant(draw, tables[source], files)
    return write_recipe(recipe).encode(), files, code


@st.composite
def pubchem_recipes(draw: st.DrawFn, fault: str) -> tuple[bytes, dict[str, bytes], str]:
    """Draw a recipe with a `pubchem` source, drawn plain or as one of its cases.

    Args:
        draw: Hypothesis's draw function.
        fault: `none`, or a case of `PUBCHEM_CASES`.

    Returns:
        The recipe file, its side files, and the condition that its fault
        gives, or `ACCEPTED`.
    """
    recipe, files = draw(recipes(pubchem=True))
    if fault == "none":
        return write_recipe(recipe).encode(), files, ACCEPTED
    (table,) = [table for table in _sources_of(recipe) if table["id"] == "pubchem"]
    plant, code = PUBCHEM_CASES[fault]
    plant(draw, table, files)
    return write_recipe(recipe).encode(), files, code


def record_set_entry(name: str, schema_sha256: str) -> Json:
    """Build a placeholder entry of `content.record_sets` for a requested record set.

    Args:
        name: The record set's name.
        schema_sha256: Its schema hash: the hash of its query's description
            for a ChEMBL query, a placeholder otherwise.

    Returns:
        The entry, with no records. A `pubchem` record set is `forward`, a
        tier that each of them may have, and any other `exact`.
    """
    source = name.split(".", 1)[0]
    return {
        "name": name,
        "tier": "forward" if source == "pubchem" else "exact",
        "records": 0,
        "schema_sha256": schema_sha256,
        "root_sha256": EMPTY_ROOT,
        "inputs": "observed",
        "derived_from": [],
        "transform": {
            "id": f"{source}.load",
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        "recompute": "exact",
        "excluded": None,
    }


def content_of(
    name: str, version: str, sources: list[tuple[Json, dict[str, str]]]
) -> Json:
    """Assemble `content` around normalized sources.

    Args:
        name: The recipe's name.
        version: The recipe's version.
        sources: Each source's entry, sorted by ID, and the schema hashes of
            its ChEMBL queries.

    Returns:
        `content`, with one entry for each requested record set.
    """
    entries = [
        record_set_entry(f"{entry['id']}.{short}", hashes.get(short, PLACEHOLDER))
        for entry, hashes in sources
        for short in cast("list[str]", cast("Json", entry["select"])["record_sets"])
    ]
    entries.sort(key=lambda entry: str(entry["name"]).encode())
    return {
        "name": name,
        "version": version,
        "parents": [],
        "sources": [entry for entry, _ in sources],
        "artifacts": [],
        "record_sets": entries,
    }


def product_content(
    data: bytes, files: Mapping[str, bytes], upstream: Upstream
) -> tuple[bytes, str]:
    """Normalize a recipe through provsnap, and assemble its `content`.

    Args:
        data: The recipe file.
        files: Its side files.
        upstream: What upstream answered, for a `pubchem` source.

    Returns:
        The canonical bytes of `content`, and its `snapshot_id`.
    """
    recipe = parse_recipe(data)
    named = {path: files[path] for path in recipe_files(recipe)}
    normalized = normalize_recipe(recipe, named, PRODUCT_LABELS, PRODUCT_LISTED)
    sources: list[tuple[Json, dict[str, str]]] = []
    for source in normalized.sources:
        known = RELEASES[source.id]
        releases = (
            None
            if known is None
            else [Release.model_validate(entry) for entry in known]
        )
        pin = product_resolve_pin(source.as_of, source.release, releases)
        parts = excluded = flag = None
        missing = ()
        if source.id == "pubchem":
            parts = product_accounting(source, upstream)
            if parts.select is not None:
                missing, excluded = parts.select.missing, parts.select.excluded
        elif source.window is not None:
            excluded = Excluded(imprecise=0, undated=0)
        if source.window is not None:
            flag = closed_value(
                str(pin["kind"]),
                cast("str | None", pin["as_of"]),
                source.window.window(),
                accession=source.id == "rcsb",
            )
        select = select_value(
            source, missing=missing, excluded=excluded, closed=flag, parts=parts
        )
        hashes: dict[str, str] = {}
        if source.id == "chembl":
            hashes = _query_hashes(select)
        sources.append(({"id": source.id, "pin": pin, "select": select}, hashes))
    content = content_of(normalized.name, normalized.version, sources)
    validate_content(untyped(content))
    return canonical_json(untyped(content)), snapshot_id(untyped(content))


def product_accounting(
    source: NormalizedSource, upstream: Upstream
) -> PubchemAccounting:
    """Account for the parts of a normalized `pubchem` source through provsnap.

    Args:
        source: The source.
        upstream: What upstream answered.

    Returns:
        The accounting of the named compounds, of the linked compounds that
        whole headings take, and of the assays.
    """
    options = thaw_object(source.options)
    headings, assays = options["headings"], options["assays"]
    linked = None
    if isinstance(headings, dict) and headings["linked_compounds"] is True:
        linked = upstream.linked
    requested: JsonValue = None
    sources: JsonValue = {"exclude": None, "include": None}
    if isinstance(assays, dict):
        requested, sources = assays["requested"], assays["sources"]
    window = None
    if source.window is not None:
        window = {"since": source.window.since, "before": source.window.before}
    request = PubchemRequest.model_validate(
        {
            "ids": source.ids,
            "linked": linked,
            "assays": requested,
            "sources": SourceFilter.model_validate(sources),
        }
    )
    return product_account_pubchem(
        request,
        {unit: str(answer["status"]) for unit, answer in upstream.compounds.items()},
        window_outcomes(upstream.compounds, window),
        {aid: AssayAnswer.model_validate(a) for aid, a in upstream.assays.items()},
    )


def _query_hashes(select: dict[str, JsonValue]) -> dict[str, str]:
    # The schema hash of each query's description, which adds the three
    # standard fields to the declared columns, by provsnap.
    options = select["options"]
    assert isinstance(options, dict)
    declared = options["queries"]
    assert isinstance(declared, list)
    hashes: dict[str, str] = {}
    for query in declared:
        assert isinstance(query, dict)
        columns = query["columns"]
        assert isinstance(columns, list)
        fields = [column for column in columns if isinstance(column, dict)]
        hashes[str(query["name"])] = query_schema(fields).sha256
    return hashes


_ID_SEPARATOR = re.compile("[ \t\n\r\x0c\x0b]+")


def oracle_content(
    data: bytes, files: Mapping[str, bytes], upstream: Upstream
) -> tuple[bytes, str]:
    """Normalize a recipe through the verifier's functions, and assemble `content`.

    Each rule of "Recipe Normalization" in the lock specification is one
    function of the verifier. This function only walks the parsed recipe in
    provsnap's spelling and calls them.

    Args:
        data: The recipe file.
        files: Its side files.
        upstream: What upstream answered, for a `pubchem` source.

    Returns:
        The canonical bytes of `content`, and its `snapshot_id`.
    """
    identity = read_recipe_file(data)
    document = read_toml_1_0(text_from_file(data))
    tables = {str(s["id"]): s for s in cast("list[Json]", document["source"])}
    order = source_order([str(s["id"]) for s in cast("list[Json]", document["source"])])
    sources = [
        _oracle_source(tables[source_id], files, upstream) for source_id in order
    ]
    content = content_of(identity["name"], identity["version"], sources)
    return jcs(content), oracle_snapshot_id(content)


def _date(value: object) -> str | None:
    # A TOML local date means that UTC date; a date-time is no date.
    if value is None:
        return None
    if isinstance(value, dt.datetime | dt.time) or not isinstance(value, dt.date):
        fail("date.invalid", "a window bound is a local date")
    return value.isoformat()


def _stated(select: Json) -> list[str]:
    # The parts that a selection states, by the verifier's names for them. An
    # empty list of file kinds or of heading entries states nothing.
    compounds = cast("Json", select.get("compounds", {}))
    assays = cast("Json", select.get("assays", {}))
    stated = {
        "ids": any(key in select for key in ("ids", "ids_file")),
        "window": "public" in select,
        "record_sets": "record_sets" in select,
        "files": bool(select.get("files")),
        "headings": bool(select.get("headings")),
        "queries": "query" in select,
        "linked_compounds": "linked_compounds" in select,
        "compound_headings": bool(compounds.get("headings")),
        "all_headings": "all_headings" in compounds,
        "assays": any(key in assays for key in ("ids", "ids_file")),
        "assay_sources": "sources" in assays,
        "sources": "sources" in select,
    }
    return [part for part, given in stated.items() if given]


def _oracle_source(
    table: Json, files: Mapping[str, bytes], upstream: Upstream
) -> tuple[Json, dict[str, str]]:
    source_id = str(table["id"])
    select = cast("Json", table.get("select", {}))
    window = None
    if "public" in select:
        bounds = cast("Json", select["public"])
        window = {
            "since": _date(bounds.get("since")),
            "before": _date(bounds.get("before")),
        }
    hashes: dict[str, str] = {}
    missing: object = []
    excluded: object = {"imprecise": 0, "undated": 0}
    if source_id == "pubchem":
        part = pubchem_selection(
            _oracle_parts(select, window, files), ORACLE_REGISTRY, ORACLE_SOURCE_TABLE
        )
        ids = part["ids"]
        options, missing, excluded = _oracle_accounting(part, window, upstream)
    else:
        check_selection_parts(source_id, _stated(select))
        ids = _oracle_ids(source_id, select, files)
        if source_id == "rcsb":
            part = rcsb_selection(
                cast("list[str] | None", select.get("record_sets")),
                cast("list[str] | None", select.get("files")),
            )
        else:
            part, hashes = _oracle_queries(
                cast("list[Json]", select.get("query", [])), files
            )
        options = part["options"]
        if window is not None:
            check_window(window["since"], window["before"])
    as_of = _date(table.get("as_of"))
    pin = resolve_pin(
        as_of, cast("str | None", table.get("release")), RELEASES[source_id]
    )
    window_object = None
    if window is not None:
        flag = closed(
            str(pin["kind"]),
            cast("str | None", pin["as_of"]),
            accession=source_id == "rcsb",
            before=window["before"],
        )
        window_object = {
            "role": "date.public",
            "since": window["since"],
            "before": window["before"],
            "closed": flag,
            "excluded": excluded,
        }
    entry = {
        "ids": ids,
        "missing": missing,
        "record_sets": part["record_sets"],
        "window": window_object,
        "options": options,
    }
    return {"id": source_id, "pin": pin, "select": entry}, hashes


def _oracle_ids(source_id: str, select: Json, files: Mapping[str, bytes]) -> object:
    # The ID list of an `rcsb` selection, in the recipe or in an ID file.
    if "ids" in select and "ids_file" in select:
        fail("recipe.invalid_selection", "an ID list and an ID file")
    tokens = _oracle_tokens(select, files)
    return None if tokens is None else normalize_ids(source_id, tokens)


def _oracle_tokens(table: Json, files: Mapping[str, bytes]) -> list[str] | None:
    # The ID tokens of a table, in the recipe or in an ID file, or `None`.
    if "ids" in table:
        return cast("list[str]", table["ids"])
    if "ids_file" in table:
        text = check_id_file(files[str(table["ids_file"])])
        return [token for token in _ID_SEPARATOR.split(text) if token]
    return None


def _oracle_entries(value: object) -> list[object] | None:
    # A heading alone is the entry of that heading.
    if value is None:
        return None
    return [
        {"heading": item} if isinstance(item, str) else item
        for item in cast("list[object]", value)
    ]


def _oracle_parts(
    select: Json, window: Mapping[str, str | None] | None, files: Mapping[str, bytes]
) -> Json:
    # The parts of a `pubchem` selection, by the verifier's names for them.
    compounds = cast("Json", select.get("compounds", {}))
    assays = cast("Json", select.get("assays", {}))
    return {
        "headings": _oracle_entries(select.get("headings")),
        "linked_compounds": select.get("linked_compounds"),
        "record_sets": select.get("record_sets"),
        "ids": _oracle_tokens(compounds, files),
        "compound_headings": _oracle_entries(compounds.get("headings")),
        "all_headings": compounds.get("all_headings"),
        "assays": _oracle_tokens(assays, files),
        "assay_sources": assays.get("sources"),
        "sources": select.get("sources"),
        "window": window,
    }


def _oracle_accounting(
    part: Json, window: Mapping[str, str | None] | None, upstream: Upstream
) -> tuple[Json, object, object]:
    # The options of a lock, the missing named compounds, and the window's
    # counts: what the verifier accounts for each part, put in the place that
    # "Options of the Built-in Sources" in the lock specification gives it.
    options = dict(cast("Json", part["options"]))
    headings = cast("Json | None", options["headings"])
    assays = cast("Json | None", options["assays"])
    linked = None
    if headings is not None and headings["linked_compounds"] is True:
        linked = upstream.linked
    request = PubChemRequest(
        cast("list[str] | None", part["ids"]),
        window,
        linked,
        None if assays is None else cast("list[str]", assays["requested"]),
        cast(
            "dict[str, list[str] | None]",
            {"exclude": None, "include": None} if assays is None else assays["sources"],
        ),
    )
    found = account_pubchem(
        request, {"compounds": upstream.compounds, "assays": upstream.assays}
    )
    if headings is not None:
        taken = cast("Json | None", found["headings"])
        missing = [] if taken is None else taken["missing"]
        options["headings"] = {**headings, "missing": missing}
    if assays is not None:
        read = cast("Json", found["assays"])
        options["assays"] = {
            "entries": read["entries"],
            "sources": assays["sources"],
            "missing": read["missing"],
        }
    select = cast("Json | None", found["select"])
    if select is None:
        return options, [], None
    return options, select["missing"], select["excluded"]


def _oracle_queries(
    declared: list[Json], files: Mapping[str, bytes]
) -> tuple[Json, dict[str, str]]:
    # "ChEMBL Queries" in the lock specification, one rule at a time, and the
    # three standard fields for each schema.
    names = query_names([cast("str", query["name"]) for query in declared])
    recorded: dict[str, Json] = {}
    hashes: dict[str, str] = {}
    for query in declared:
        path = cast("str | None", query.get("sql_file"))
        sql = recipe_query_text(
            cast("str | None", query.get("sql")), None if path is None else files[path]
        )
        columns = [
            {"nullable": True, "hashed": True, "role": None} | dict(column)
            for column in cast("list[Json]", query["columns"])
        ]
        schema = check_schema({"fields": [*columns, *STANDARD_FIELDS]})
        key = query_key(cast("list[str]", query["key"]), columns)
        year = query_public_year(cast("str | None", query.get("public_year")), columns)
        prefix = str(query["id_prefix"])
        if not ID_PREFIX.fullmatch(prefix):
            fail("recipe.invalid_selection", "an _id prefix")
        name = str(query["name"])
        recorded[name] = {
            "name": name,
            "sql": sql,
            "id_prefix": prefix,
            "key": key,
            "public_year": year,
            "columns": sorted(columns, key=lambda column: str(column["name"]).encode()),
        } | query_sources(
            cast("str | None", query.get("source_column")),
            query.get("sources"),
            columns,
            RELEASE_SRC_IDS,
        )
        hashes[name] = schema.sha256
    return {
        "record_sets": names,
        "options": {"queries": [recorded[name] for name in names]},
    }, hashes


@given(faulty_recipes(), upstreams())
def test_recipe_normalizations_agree(
    case: tuple[bytes, dict[str, bytes], str], upstream: Upstream
) -> None:
    """Both normalize a recipe into one `content`, or reject it alike."""
    data, files, code = case
    agree(
        lambda: product_content(data, files, upstream),
        lambda: oracle_content(data, files, upstream),
        code,
    )


# Each fault gets examples of its own, so that the gate reaches all of them.
@pytest.mark.parametrize("fault", ["none", *PUBCHEM_CASES])
@given(data=st.data())
def test_pubchem_recipe_normalizations_agree(fault: str, data: st.DataObject) -> None:
    """Both normalize a `pubchem` selection into one `content`, or reject it alike."""
    recipe, files, code = data.draw(pubchem_recipes(fault))
    upstream = data.draw(upstreams())
    found = agree(
        lambda: product_content(recipe, files, upstream),
        lambda: oracle_content(recipe, files, upstream),
        code,
    )
    if found.code == ACCEPTED:
        content = json.loads(cast("tuple[bytes, str]", found.result)[0])
        (source,) = [s for s in content["sources"] if s["id"] == "pubchem"]
        for name in pubchem_events(source["select"]):
            event(name)


def pubchem_events(select: Json) -> list[str]:
    """Name what an accepted `pubchem` selection holds, for Hypothesis's statistics.

    Args:
        select: The `select` object of a `pubchem` source.

    Returns:
        The parts that it states, whether a label put the registry in it,
        whether it has a window or takes linked compounds, and each reason in
        each `missing` list.
    """
    options = cast("dict[str, Json | None]", select["options"])
    parts = [
        part
        for part in ("headings", "compounds", "assays")
        if options[part] is not None
    ]
    names = ["parts: " + " and ".join(parts)]
    if options["registry"] is not None:
        names.append("a label, and the registry")
    if select["window"] is not None:
        names.append("a window")
    lists = {"select.missing": select["missing"]}
    for part in ("headings", "assays"):
        found = options[part]
        if found is not None:
            lists[f"{part}.missing"] = found["missing"]
    if options["headings"] is not None and options["headings"]["linked_compounds"]:
        names.append("linked compounds")
    names += [
        f"{where}: {entry['reason']}"
        for where, missing in lists.items()
        for entry in cast("list[dict[str, str]]", missing)
    ]
    return names
