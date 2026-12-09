# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of recipe normalization, the snapshot ID, and the reader.

Covers "Recipe Normalization", "Sensitivity", and "Determinism" in the lock
specification (`docs/spec/lock-v1.md`), and the three parts of a lock that
ADR 0017 sets out:

- A recipe written in any order, with any case, repeats, file layout,
  spelling out of defaults, and spelling of a source, gives one `content` and
  one snapshot ID.
- Any change to `context` leaves both IDs as they were, and the lock still
  reads.
- A change to any one leaf of `content` changes the snapshot ID.
- A change to any one leaf of `content` or of `licensing`, to a value of any
  JSON type, makes the reader refuse the lock with the mismatch of that part's
  ID, as "Strict Reading" in the lock specification requires.
- A recipe name is accepted exactly when it has its grammar, so a name that
  could name a path, or a file outside its directory, is refused.
"""

import copy
import datetime as dt
import json
import re
from dataclasses import dataclass
from random import Random
from typing import Any

import pytest
from exact_errors import raises_exactly
from hypothesis import event, example, given
from hypothesis import strategies as st
from lock_v1_vectors import load_vectors

from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    licensing_id,
    snapshot_id,
)
from provsnap._core.dates import Excluded, Outcome
from provsnap._core.errors import (
    InvalidRecipeNameError,
    LicensingIdMismatchError,
    ProvsnapError,
    SnapshotIdMismatchError,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.lock import validate_content
from provsnap._core.model import thaw_object
from provsnap._core.pubchem import (
    AssayAnswer,
    PubchemAccounting,
    PubchemRequest,
    SourceRow,
    account_pubchem,
)
from provsnap._core.queries import query_schema
from provsnap._core.reader import read_lock
from provsnap._core.recipe import (
    PUBCHEM_DEFAULT_RECORD_SETS,
    RCSB_DEFAULT_FILE_KIND,
    RCSB_DEFAULT_RECORD_SETS,
    AnnotationLabels,
    Listed,
    NormalizedRecipe,
    NormalizedSource,
    Release,
    check_recipe_identity,
    normalize_recipe,
    parse_recipe,
    recipe_files,
    resolve_pin,
    select_value,
)
from provsnap._core.selection import LabelRegistry

BY_ID = {vector["id"]: vector for vector in load_vectors()}
EXAMPLE: dict[str, Any] = BY_ID["lock-snapshot-id"]["input"]["lock"]

RELEASES: dict[str, list[Release] | None] = {
    "rcsb": [
        Release(release="2026_46", date="2026-11-18"),
        Release(release="2026_47", date="2026-11-25"),
    ],
    "chembl": [
        Release(release="36", date="2025-07-01"),
        Release(release="37", date="2026-05-12"),
    ],
    "pubchem": None,
}

RCSB_SETS = ["entries", "files", "ligands", "polymer_entities"]
HEADINGS = [
    "LogP",
    "Melting Point",
    "Boiling Point",
    "pKa",
    "\u00e9tat",
    "\uff21 Data",
    "\U0001f600 Data",
]
DISPLAY_NAMES = {
    "DrugBank": "DrugBank",
    "11933": "Hazardous Substances Data Bank (HSDB)",
    "\u00e9": "\u00e9 Lab",
    "\uff3a": "\uff3a Lab",
    "\U0001f600": "\U0001f600 Lab",
    "ChEMBL": "ChEMBL",
    "NCGC": "NCGC",
    "1001": "Broad Institute",
}
"""PubChem's source table for these recipes: each DSN, and its display name."""
SOURCE_DSNS = ["DrugBank", "11933", "\u00e9", "\uff3a", "\U0001f600"]
DEPOSITOR_DSNS = ["ChEMBL", "NCGC", "1001", "\uff3a", "\U0001f600"]
SRC_IDS = ("0", "1", "37", "38", "2147483647")
"""The `src_id` values of the `chembl` release for these recipes."""
LISTED = Listed(
    pubchem_sources=tuple(
        SourceRow(dsn=dsn, name=name) for dsn, name in DISPLAY_NAMES.items()
    ),
    chembl_src_ids=SRC_IDS,
)
LABEL_IDS = ["CC-BY-4.0", "CC0-1.0", "LicenseRef-NCBI-public-domain"]
LABELS = AnnotationLabels(
    registry=LabelRegistry(version="2026.11.0", sha256=digest(b"registry")),
    labels=tuple(LABEL_IDS),
)
"""The labels of the run's registry, which a label restriction resolves against."""
COLUMN_TYPES = ["int", "string", "float64", "bool", "date32", "list<int>"]


@dataclass
class Spec:
    """What a recipe states, before it is written as TOML in some order."""

    rcsb: dict[str, Any] | None
    pubchem: dict[str, Any] | None
    chembl: list[dict[str, Any]] | None


PDB_IDS = st.tuples(
    st.sampled_from("0123456789"),
    st.text("0123456789abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=3),
).map("".join)
WINDOWS = st.sampled_from(
    [None, ("2019-01-01", None), (None, "2021-10-01"), ("2019-01-01", "2021-10-01")]
)
TEXT = st.text(
    st.characters(codec="utf-8", exclude_categories=("Cs", "Cc"))
    | st.sampled_from("\n\r\t"),
    min_size=1,
    max_size=20,
)


@st.composite
def _rcsb(draw: st.DrawFn) -> dict[str, Any]:
    stated = draw(
        st.none() | st.lists(st.sampled_from(RCSB_SETS), min_size=1, unique=True)
    )
    kinds = draw(st.lists(st.sampled_from(["bcif", "mmcif"]), unique=True))
    if stated is not None and "files" not in stated:
        kinds = []
    return {
        "ids": draw(st.none() | st.lists(PDB_IDS, min_size=1, max_size=6)),
        "record_sets": stated,
        "files": kinds,
        "window": draw(WINDOWS),
        "as_of": draw(st.sampled_from(["2026-11-18", "2026-11-20", "2026-11-25"])),
    }


def _filters(values: list[str]) -> st.SearchStrategy[Any]:
    # A source filter as a spec holds it: which list, and its values.
    lists = st.lists(st.sampled_from(values), min_size=1)
    return st.none() | st.tuples(st.sampled_from(["include", "exclude"]), lists)


RESTRICTIONS = {
    "sources": _filters(SOURCE_DSNS),
    "labels": st.none() | st.lists(st.sampled_from(LABEL_IDS), min_size=1),
}


@st.composite
def _entries(draw: st.DrawFn, max_size: int) -> list[dict[str, Any]]:
    headings = draw(st.lists(st.sampled_from(HEADINGS), unique=True, max_size=max_size))
    return [
        {"heading": heading, **{k: draw(v) for k, v in RESTRICTIONS.items()}}
        for heading in headings
    ]


@st.composite
def _pubchem(draw: st.DrawFn) -> dict[str, Any]:
    ids = st.lists(st.integers(1, 2**53 - 1), min_size=1, max_size=6)
    spec: dict[str, Any] = {
        "headings": draw(_entries(3)),
        "ids": draw(st.none() | ids),
        "assays": draw(st.none() | ids),
    }
    if not (spec["headings"] or spec["ids"] or spec["assays"]):
        spec["headings"] = [{"heading": "LogP", "sources": None, "labels": None}]
    named = spec["ids"] is not None
    spec["all_headings"] = named and draw(st.booleans())
    spec["compound_headings"] = (
        [] if spec["all_headings"] or not named else draw(_entries(2))
    )
    spec["assay_sources"] = None
    if spec["assays"] is not None:
        spec["assay_sources"] = draw(_filters(DEPOSITOR_DSNS))
    spec["window"] = draw(WINDOWS) if named else None
    spec["linked"] = None
    if spec["headings"]:
        linked = (
            st.sampled_from([False]) if spec["window"] else st.none() | st.booleans()
        )
        spec["linked"] = draw(linked)
    return spec


@st.composite
def _query(draw: st.DrawFn, name: str) -> dict[str, Any]:
    names = draw(
        st.lists(
            st.text("abcdefgh", min_size=1, max_size=4),
            min_size=1,
            max_size=4,
            unique=True,
        )
    )
    key_count = draw(st.integers(1, len(names)))
    columns = []
    for index, column_name in enumerate(names):
        keyed = index < key_count
        types = ["int", "string"] if keyed else COLUMN_TYPES
        columns.append(
            {
                "name": column_name,
                "type": draw(st.sampled_from(types)),
                "nullable": False if keyed else draw(st.booleans()),
                "hashed": True if keyed else draw(st.booleans()),
            }
        )
    years = [column["name"] for column in columns if column["type"] == "int"]
    hashed = [
        column["name"]
        for column in columns
        if column["type"] == "int" and column["hashed"]
    ]
    source = None
    if hashed:
        source = draw(
            st.none()
            | st.tuples(st.sampled_from(hashed), _filters(list(SRC_IDS)).filter(bool))
        )
    return {
        "name": name,
        "sql": draw(TEXT),
        "id_prefix": "chembl." + name,
        "key": [column["name"] for column in columns[:key_count]],
        "public_year": draw(st.none() | st.sampled_from(years)) if years else None,
        "source": source,
        "columns": columns,
    }


@st.composite
def _spec(draw: st.DrawFn) -> Spec:
    chosen = draw(
        st.lists(
            st.sampled_from(["rcsb", "pubchem", "chembl"]), min_size=1, unique=True
        )
    )
    queries = None
    if "chembl" in chosen:
        names = draw(
            st.lists(st.sampled_from(["a", "b", "c", "q1"]), min_size=1, unique=True)
        )
        queries = [draw(_query(name)) for name in names]
    return Spec(
        rcsb=draw(_rcsb()) if "rcsb" in chosen else None,
        pubchem=draw(_pubchem()) if "pubchem" in chosen else None,
        chembl=queries,
    )


def _string(text: str) -> str:
    # A TOML basic string; the text holds no control character but these three.
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{escaped}"'


def _array(items: list[str]) -> str:
    return "[" + ", ".join(_string(item) for item in items) + "]"


def _jumbled[T](items: list[T], rng: Random) -> list[T]:
    copies = items + [item for item in items if rng.random() < 0.3]
    rng.shuffle(copies)
    return copies


def _source_filter(stated: tuple[str, list[str]], rng: Random) -> str:
    # A `pubchem` source filter, each source by its DSN or its display name.
    kind, dsns = stated
    names = [rng.choice([dsn, DISPLAY_NAMES[dsn]]) for dsn in dsns]
    return f"{{ {kind} = {_array(_jumbled(names, rng))} }}"


def _src_id_filter(stated: tuple[str, list[str]], rng: Random) -> str:
    # A `chembl` source filter, each `src_id` an integer or a string of digits.
    kind, src_ids = stated
    tokens = [
        src_id if rng.random() < 0.5 else _string("0" * rng.randrange(3) + src_id)
        for src_id in _jumbled(src_ids, rng)
    ]
    return f"{{ {kind} = [" + ", ".join(tokens) + "] }"


def _pdb_token(pdb_id: str, rng: Random) -> str:
    token = rng.choice([pdb_id, "pdb_0000" + pdb_id])
    return "".join(c.upper() if rng.random() < 0.5 else c for c in token)


def _ids(
    lines: list[str],
    source: str,
    tokens: list[str],
    rng: Random,
    files: dict[str, bytes],
) -> None:
    if rng.random() < 0.5:
        lines.append(f"ids = {_array(tokens)}")
        return
    path = f"{source}-ids-{rng.randrange(10**6)}.txt"
    separators = [" ", "\n", "\r\n", "\t", "  \n"]
    files[path] = "".join(token + rng.choice(separators) for token in tokens).encode()
    lines.append(f"ids_file = {_string(path)}")


def _window(lines: list[str], window: tuple[str | None, str | None] | None) -> None:
    if window is not None:
        names = ("since", "before")
        bounds = [
            f"{k} = {v}" for k, v in zip(names, window, strict=True) if v is not None
        ]
        lines.append("public = { " + ", ".join(bounds) + " }")


def _rcsb_table(
    spec: dict[str, Any], rng: Random, files: dict[str, bytes]
) -> list[str]:
    lines = ["[[source]]", 'id = "rcsb"', f"as_of = {spec['as_of']}", "[source.select]"]
    if spec["ids"] is not None:
        tokens = [_pdb_token(pdb_id, rng) for pdb_id in _jumbled(spec["ids"], rng)]
        _ids(lines, "rcsb", tokens, rng, files)
    kinds = spec["files"]
    record_sets = spec["record_sets"]
    if record_sets is None and rng.random() < 0.5:
        # Spelling out the default gives the same content.
        record_sets = [*RCSB_DEFAULT_RECORD_SETS, *(["files"] if kinds else [])]
    if record_sets is not None:
        lines.append(f"record_sets = {_array(_jumbled(record_sets, rng))}")
    if not kinds and record_sets is not None and "files" in record_sets:
        kinds = rng.choice([[], [RCSB_DEFAULT_FILE_KIND]])
    if kinds or rng.random() < 0.5:
        lines.append(f"files = {_array(_jumbled(kinds, rng))}")
    _window(lines, spec["window"])
    return lines


def _entry(entry: dict[str, Any], rng: Random, *, inline: bool) -> str:
    # One heading entry: the heading alone when it states no restriction, or a
    # table whose members come in any order, with the default heading type
    # spelled out or not, and its lists in any order and with repeats.
    members = [f"heading = {_string(entry['heading'])}"]
    if rng.random() < 0.5:
        members.append('heading_type = "Compound"')
    if entry["sources"] is not None:
        members.append(f"sources = {_source_filter(entry['sources'], rng)}")
    if entry["labels"] is not None:
        members.append(f"labels = {_array(_jumbled(entry['labels'], rng))}")
    if inline and len(members) == 1 and rng.random() < 0.5:
        return _string(entry["heading"])
    rng.shuffle(members)
    if inline:
        return "{ " + ", ".join(members) + " }"
    return "\n".join(members)


def _entries_lines(
    key: str, table: str, entries: list[dict[str, Any]], rng: Random
) -> list[str]:
    # A list of entries is an array of strings and inline tables, or an array
    # of tables, one for each entry. Repeated entries are one entry.
    entries = _jumbled(entries, rng)
    if rng.random() < 0.5:
        return [
            f"{key} = [" + ", ".join(_entry(e, rng, inline=True) for e in entries) + "]"
        ]
    return [
        line
        for entry in entries
        for line in (f"[[{table}.{key}]]", _entry(entry, rng, inline=False))
    ]


def _pubchem_record_sets(spec: dict[str, Any]) -> list[str]:
    parts = {
        "headings": bool(spec["headings"]),
        "compounds": spec["ids"] is not None,
        "compound_headings": bool(spec["compound_headings"]) or spec["all_headings"],
        "assays": spec["assays"] is not None,
    }
    stated = {
        name
        for part, on in parts.items()
        if on
        for name in PUBCHEM_DEFAULT_RECORD_SETS[part]
    }
    if spec["linked"] is False and spec["ids"] is None:
        stated.discard("compounds")
    return sorted(stated)


def _split(lines: list[str]) -> tuple[list[str], list[str]]:
    # The plain keys of a table, and the arrays of tables that follow them:
    # TOML puts every plain key of a table before its first array of tables.
    if lines and lines[0].startswith("[["):
        return [], lines
    return lines, []


def _compounds_table(
    spec: dict[str, Any], rng: Random, files: dict[str, bytes]
) -> list[str]:
    lines = ["[source.select.compounds]"]
    tokens = ["0" * rng.randrange(3) + str(cid) for cid in spec["ids"]]
    _ids(lines, "pubchem", _jumbled(tokens, rng), rng, files)
    if spec["all_headings"] or rng.random() < 0.5:
        lines.append(f"all_headings = {str(spec['all_headings']).lower()}")
    if spec["compound_headings"]:
        entries = spec["compound_headings"]
        lines.extend(
            _entries_lines("headings", "source.select.compounds", entries, rng)
        )
    return lines


def _pubchem_table(
    spec: dict[str, Any], rng: Random, files: dict[str, bytes]
) -> list[str]:
    plain: list[str] = []
    arrays: list[str] = []
    if spec["headings"]:
        keys, tables = _split(
            _entries_lines("headings", "source.select", spec["headings"], rng)
        )
        plain.extend(keys)
        arrays.extend(tables)
    elif rng.random() < 0.5:
        plain.append("headings = []")
    if spec["linked"] is not None:
        plain.append(f"linked_compounds = {str(spec['linked']).lower()}")
    elif spec["headings"] and rng.random() < 0.5:
        # Spelled out, the default is true: the default record sets hold compounds.
        plain.append("linked_compounds = true")
    if rng.random() < 0.5:
        stated = _pubchem_record_sets(spec)
        plain.append(f"record_sets = {_array(_jumbled(stated, rng))}")
    _window(plain, spec["window"])
    rng.shuffle(plain)
    lines = ["[[source]]", 'id = "pubchem"', "[source.select]", *plain, *arrays]
    if spec["ids"] is not None:
        lines.extend(_compounds_table(spec, rng, files))
    if spec["assays"] is not None:
        lines.append("[source.select.assays]")
        tokens = ["0" * rng.randrange(3) + str(aid) for aid in spec["assays"]]
        _ids(lines, "assays", _jumbled(tokens, rng), rng, files)
        if spec["assay_sources"] is not None:
            lines.append(f"sources = {_source_filter(spec['assay_sources'], rng)}")
    return lines


def _column(column: dict[str, Any], rng: Random) -> str:
    members = [f"name = {_string(column['name'])}", f'type = "{column["type"]}"']
    members.extend(
        f"{member} = {str(column[member]).lower()}"
        for member in ("nullable", "hashed")
        if column[member] is False or rng.random() < 0.5
    )
    rng.shuffle(members)
    return "{ " + ", ".join(members) + " }"


def _chembl_table(
    queries: list[dict[str, Any]], rng: Random, files: dict[str, bytes]
) -> list[str]:
    lines = ["[[source]]", 'id = "chembl"', 'release = "37"']
    for query in rng.sample(queries, len(queries)):
        lines.append("[[source.select.query]]")
        lines.append(f"name = {_string(query['name'])}")
        if rng.random() < 0.5:
            lines.append(f"sql = {_string(query['sql'])}")
        else:
            path = f"queries/{query['name']}-{rng.randrange(10**6)}.sql"
            files[path] = query["sql"].encode()
            lines.append(f"sql_file = {_string(path)}")
        lines.append(f"id_prefix = {_string(query['id_prefix'])}")
        lines.append(f"key = {_array(rng.sample(query['key'], len(query['key'])))}")
        if query["public_year"] is not None:
            lines.append(f"public_year = {_string(query['public_year'])}")
        if query["source"] is not None:
            column, stated = query["source"]
            lines.append(f"source_column = {_string(column)}")
            lines.append(f"sources = {_src_id_filter(stated, rng)}")
        columns = rng.sample(query["columns"], len(query["columns"]))
        lines.append("columns = [" + ", ".join(_column(c, rng) for c in columns) + "]")
    return lines


def _write(spec: Spec, rng: Random) -> tuple[str, dict[str, bytes]]:
    files: dict[str, bytes] = {}
    tables = []
    if spec.rcsb is not None:
        tables.append(_rcsb_table(spec.rcsb, rng, files))
    if spec.pubchem is not None:
        tables.append(_pubchem_table(spec.pubchem, rng, files))
    if spec.chembl is not None:
        tables.append(_chembl_table(spec.chembl, rng, files))
    rng.shuffle(tables)
    lines = ['name = "demo"', 'version = "1"']
    for table in tables:
        lines.extend(table)
    return "\n".join(lines) + "\n", files


def _empty_record_set(name: str, schema: str | None) -> JsonValue:
    return {
        "name": name,
        "tier": "forward",
        "records": 0,
        "schema_sha256": schema or digest(b"schema"),
        "root_sha256": digest(b""),
        "inputs": "observed",
        "derived_from": [],
        "transform": {
            "id": "demo.normalize",
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        "recompute": "exact",
        "excluded": None,
    }


def _parts(source: NormalizedSource) -> PubchemAccounting | None:
    # Upstream returns every compound and every assay, each assay by a
    # depositor that passes the filter, and one linked compound.
    if source.id != "pubchem":
        return None
    options: Any = thaw_object(source.options)
    linked = None
    if options["headings"] is not None and options["headings"]["linked_compounds"]:
        linked = ("1",)
    assays = options["assays"]
    sources = SourceFilter(exclude=None, include=None)
    answers: dict[str, AssayAnswer] = {}
    if assays is not None:
        sources = SourceFilter.model_validate(assays["sources"])
        include = assays["sources"]["include"]
        dsn = include[0] if include else "Somebody Else"
        answers = {
            aid: AssayAnswer(status="returned", dsn=dsn, version=1, revision=1)
            for aid in assays["requested"]
        }
    request = PubchemRequest(
        ids=source.ids,
        linked=linked,
        assays=None if assays is None else assays["requested"],
        sources=sources,
    )
    compounds = dict.fromkeys((*(source.ids or ()), *(linked or ())), "returned")
    outcomes = None
    if source.window is not None:
        outcomes = dict.fromkeys(source.ids or (), Outcome.PASS)
    return account_pubchem(request, compounds, outcomes, answers)


def _content(recipe: NormalizedRecipe) -> dict[str, JsonValue]:
    # Every unit is selected and every record set is empty: the run's part of
    # `content` is held fixed, so that only the recipe's part can differ.
    sources: list[JsonValue] = []
    record_sets: list[JsonValue] = []
    for source in recipe.sources:
        pin = resolve_pin(source.as_of, source.release, RELEASES[source.id])
        excluded = None if source.window is None else Excluded(imprecise=0, undated=0)
        parts = _parts(source)
        if parts is not None and parts.select is not None:
            assert parts.select.excluded in {None, excluded}
            excluded = parts.select.excluded
        select = select_value(
            source, missing=[], excluded=excluded, closed=None, parts=parts
        )
        sources.append({"id": source.id, "pin": pin, "select": select})
        schemas = {}
        if source.id == "chembl":
            queries: Any = source.options["queries"]
            for query in queries:
                schemas[query["name"]] = query_schema(query["columns"]).sha256
        record_sets.extend(
            _empty_record_set(f"{source.id}.{short}", schemas.get(short))
            for short in source.record_sets
        )
    content: dict[str, JsonValue] = {
        "name": recipe.name,
        "version": recipe.version,
        "parents": [],
        "sources": sources,
        "artifacts": [],
        "record_sets": record_sets,
    }
    validate_content(content)
    return content


@given(_spec(), st.randoms(use_true_random=False), st.randoms(use_true_random=False))
def test_any_order_of_a_recipe_gives_one_snapshot_id(
    spec: Spec, first: Random, second: Random
) -> None:
    """Order, case, repeats, files, defaults, and names never change `content`.

    That is, `content` never depends on the order of sources, of IDs, of every
    list, or of a query's key and columns. Nor does it depend on the case and
    repeats of IDs, or on whether IDs and query text come inline or from a
    file, at any path and in any layout. Nor does it depend on whether a
    default is spelled out, or on whether a recipe names a `pubchem` source by
    its DSN or its display name, or gives a `src_id` as an integer or a
    string.
    """
    results = []
    for rng in (first, second):
        text, files = _write(spec, rng)
        recipe = parse_recipe(text)
        assert set(recipe_files(recipe)) == set(files)
        results.append(_content(normalize_recipe(recipe, files, LABELS, LISTED)))
    assert results[0] == results[1]
    assert snapshot_id(results[0]) == snapshot_id(results[1])


TOKENS = st.text(
    st.characters(min_codepoint=0x21, max_codepoint=0x7E), min_size=1, max_size=12
)
STATES = st.text(
    st.characters(min_codepoint=0x20, max_codepoint=0x7E), min_size=1, max_size=12
)
SOURCE_IDS = st.from_regex(r"\A[a-z][a-z0-9_]{0,8}\Z")
TIMESTAMPS = st.datetimes(min_value=dt.datetime(1, 1, 1)).map(  # noqa: DTZ001 - a UTC wall time
    lambda moment: (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}Z"
    )
)


@st.composite
def _context(draw: st.DrawFn) -> dict[str, Any]:
    adapters = sorted(draw(st.lists(SOURCE_IDS, unique=True, max_size=4)))
    retrievals = sorted(draw(st.lists(SOURCE_IDS, unique=True, max_size=4)))
    manifest = draw(
        st.none()
        | st.fixed_dictionaries(
            {
                "name": st.from_regex(r"\A[a-z]{1,8}\.parquet\Z"),
                "rows": st.integers(0, 2**53 - 1),
                "sha256": st.binary(max_size=8).map(digest),
            }
        )
    )
    return {
        "created_at": draw(TIMESTAMPS),
        "tool": {"name": draw(TOKENS), "version": draw(TOKENS)},
        "adapters": [
            {"id": one, "distribution": draw(TOKENS), "version": draw(TOKENS)}
            for one in adapters
        ],
        "environment": {
            name: draw(TOKENS) for name in ("python", "pyarrow", "sqlite", "platform")
        },
        "retrieval_manifest": manifest,
        "retrievals": [
            {
                "source": one,
                "started_at": draw(TIMESTAMPS),
                "finished_at": draw(TIMESTAMPS),
                "upstream_state": draw(st.none() | STATES),
            }
            for one in retrievals
        ],
    }


@given(_context())
def test_any_context_leaves_both_ids_unchanged(context: dict[str, Any]) -> None:
    """`context` is covered by neither ID, and any valid one reads."""
    lock = {**EXAMPLE, "context": context}
    model = read_lock(json.dumps(lock).encode())
    assert model.snapshot_id == EXAMPLE["snapshot_id"]
    assert model.licensing_id == EXAMPLE["licensing_id"]
    assert snapshot_id(lock["content"]) == EXAMPLE["snapshot_id"]


def _leaves(
    value: object, path: tuple[str | int, ...] = ()
) -> list[tuple[str | int, ...]]:
    if isinstance(value, dict):
        return [
            leaf for key, item in value.items() for leaf in _leaves(item, (*path, key))
        ]
    if isinstance(value, list):
        return [
            leaf
            for index, item in enumerate(value)
            for leaf in _leaves(item, (*path, index))
        ]
    return [path]


LEAVES = _leaves(EXAMPLE["content"])


def _other(value: object, data: st.DataObject) -> object:
    # A different value for one leaf: of the same JSON type, except for null.
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return data.draw(st.integers(0, 2**53 - 1).filter(lambda n: n != value))
    if isinstance(value, str):
        return data.draw(st.text(max_size=8).filter(lambda text: text != value))
    return data.draw(st.sampled_from(["", 0, False, []]))


@given(st.sampled_from(LEAVES), st.data())
def test_a_change_to_one_leaf_of_content_changes_the_snapshot_id(
    path: tuple[str | int, ...], data: st.DataObject
) -> None:
    """Every leaf of `content` is hashed into the snapshot ID."""
    content: Any = copy.deepcopy(EXAMPLE["content"])
    target = content
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = _other(target[path[-1]], data)
    assert snapshot_id(content) != EXAMPLE["snapshot_id"]
    assert licensing_id(EXAMPLE["licensing"]) == EXAMPLE["licensing_id"]


def test_the_example_has_leaves_of_every_kind() -> None:
    """Strings, integers, booleans, and nulls are all among the leaves."""
    content = EXAMPLE["content"]
    kinds = set()
    for path in LEAVES:
        target = content
        for step in path:
            target = target[step]
        kinds.add(type(target))
    assert kinds == {str, int, bool, type(None)}


READ_LOCKS = (
    "lock-snapshot-id",
    "lock-pubchem-parts",
    "lock-derived-window",
    "lock-derived-license-filter",
    "lock-unknown-source",
)
"""Accepted locks whose leaves are changed: the example, a `pubchem` selection
in parts, two derived locks, and a source that provsnap does not implement."""


def _every_leaf(
    value: object, path: tuple[str | int, ...] = ()
) -> list[tuple[str | int, ...]]:
    # A scalar, or an array or object with no member, is a leaf.
    if isinstance(value, dict) and value:
        return [
            leaf
            for key, item in value.items()
            for leaf in _every_leaf(item, (*path, key))
        ]
    if isinstance(value, list) and value:
        return [
            leaf
            for index, item in enumerate(value)
            for leaf in _every_leaf(item, (*path, index))
        ]
    return [path]


LEAF_CHANGES = [
    (vector_id, part, path)
    for vector_id in READ_LOCKS
    for part in ("content", "licensing")
    for path in _every_leaf(BY_ID[vector_id]["input"]["lock"][part])
]
"""Each leaf of `content` and of `licensing` of each of `READ_LOCKS`."""

JSON_VALUES: tuple[tuple[JsonValue, ...], ...] = (
    (None,),
    (False, True),
    (0, 1),
    ("", "x"),
    ([], ["x"]),
    ({}, {"x": 1}),
)
"""Values of each JSON type. A leaf is replaced, in turn, by the first value of
each type that differs from it, so a null leaf is never replaced by null."""

ID_MISMATCHES: dict[str, tuple[type[ProvsnapError], str]] = {
    "content": (SnapshotIdMismatchError, "snapshot_id"),
    "licensing": (LicensingIdMismatchError, "licensing_id"),
}


@pytest.mark.parametrize(
    ("vector_id", "part", "path"),
    LEAF_CHANGES,
    ids=[
        f"{vector_id}:{part}.{'.'.join(map(str, path))}"
        for vector_id, part, path in LEAF_CHANGES
    ],
)
def test_a_changed_leaf_fails_the_id_check_of_its_part(
    vector_id: str, part: str, path: tuple[str | int, ...]
) -> None:
    """The reader refuses a lock with one leaf changed and its stated IDs kept.

    Every leaf of `content` and of `licensing` is changed, to a value of each
    JSON type in turn.
    """
    error, member = ID_MISMATCHES[part]
    original: Any = BY_ID[vector_id]["input"]["lock"]
    leaf = original[part]
    for step in path:
        leaf = leaf[step]
    before = canonical_json(leaf)
    replaced = 0
    for choices in JSON_VALUES:
        for value in choices:
            if canonical_json(value) == before:
                continue
            lock: Any = copy.deepcopy(original)
            target = lock[part]
            for step in path[:-1]:
                target = target[step]
            target[path[-1]] = copy.deepcopy(value)
            expected = (
                snapshot_id(lock["content"])
                if part == "content"
                else licensing_id(lock["licensing"])
            )
            with raises_exactly(
                error, f"{member} is not the digest of {part}, which is {expected}"
            ):
                read_lock(json.dumps(lock).encode())
            replaced += 1
            break
    assert replaced == len(JSON_VALUES) - (leaf is None)


def test_the_leaves_are_of_every_json_type() -> None:
    """`content` has leaves of every JSON type, and `licensing` strings and counts.

    `licensing` holds no boolean and no null, so each of its leaves is replaced
    by a value of every JSON type instead.
    """
    kinds: dict[str, set[type]] = {"content": set(), "licensing": set()}
    for vector_id, part, path in LEAF_CHANGES:
        target = BY_ID[vector_id]["input"]["lock"][part]
        for step in path:
            target = target[step]
        kinds[part].add(type(target))
    assert kinds["content"] == {str, int, bool, type(None), list, dict}
    assert {str, int} <= kinds["licensing"]


RECIPE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)
"""The grammar of a recipe's name, written out here apart from provsnap's."""

NEAR_MISSES = "AZ \t\x00\x7f/\\~:\xe9._-"
"""Characters that a near miss puts into a valid name, at its start or after."""


@st.composite
def recipe_names(draw: st.DrawFn) -> str:
    """Draw a recipe name: valid, a near miss, near the longest, or any text.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The name.
    """
    kind = draw(st.sampled_from(("valid", "near miss", "long", "text")))
    if kind == "text":
        return draw(st.text(max_size=70))
    if kind == "long":
        return draw(st.from_regex(r"[a-z0-9][a-z0-9._-]{61,66}", fullmatch=True))
    name = draw(st.from_regex(RECIPE_NAME, fullmatch=True))
    if kind == "valid":
        return name
    position = draw(st.integers(0, len(name)))
    character = draw(st.sampled_from(NEAR_MISSES))
    return name[:position] + character + name[position + draw(st.integers(0, 1)) :]


@example("../../x")
@example("/tmp/x")  # noqa: S108 - a name under test, never opened
@example("a" * 64)
@example("a" * 65)
@given(recipe_names())
def test_a_recipe_name_is_accepted_exactly_when_it_has_its_grammar(name: str) -> None:
    """A name with the grammar enters unchanged, and any other name is refused.

    So `../../x` and `/tmp/x` are refused, as is every name that could name a
    path or a file outside its directory.
    """
    if RECIPE_NAME.fullmatch(name) is not None:
        event("accepted")
        assert check_recipe_identity(name, "1") == (name, "1")
    else:
        event("refused")
        with raises_exactly(
            InvalidRecipeNameError,
            f"the recipe name {name!r} is not a-z or 0-9, then up to 63 of a-z,"
            " 0-9, ., _, -",
        ):
            check_recipe_identity(name, "1")
