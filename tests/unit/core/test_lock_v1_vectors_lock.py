# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The known-answer vectors of the lock, recipes, and reading, against the core.

Every vector of "The Lock Document", "Recipe Normalization", and
"Reading a Lock, and Versioning" in the lock specification
(`docs/spec/lock-v1.md`) runs here: the selection accounting, filenames, derived
locks, and query rows of the first; recipe files, their size cap, TOML 1.0.0,
and recipe normalization; and strict reading and unknown sources and
transforms. An accepted vector must give exactly its canonical bytes and its
digest; a rejected one must raise the error whose code it names. A test fails if
a vector of these sections is missing, if one has an input that no handler
knows, or if a member of a vector is left unread.

The vectors of a `pubchem` selection name its parts in the file's own words;
`_recipe_select` spells them in the recipe model, and the recipe then runs
through `normalize_recipe` whole, as a run would read it.

Every whole lock that a vector of "The Lock Document",
"The `snapshot_id` and `licensing_id` Identifiers", or
"Reading a Lock, and Versioning" in the lock specification accepts must also
pass the strict reader, with the IDs it states.
"""

import datetime as dt
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from lock_v1_vectors import Vector, changed_lock, load_vectors, string_from_code_points

from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    licensing_id,
    snapshot_id,
)
from provsnap._core.dates import Outcome as WindowOutcome
from provsnap._core.dates import parse_window, public_interval, window_outcome
from provsnap._core.errors import ProvsnapError, UpstreamError
from provsnap._core.filters import SourceFilter
from provsnap._core.ids import id_tokens, normalize_aids, normalize_ids
from provsnap._core.merkle import data_root, license_root
from provsnap._core.model import thaw_object
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    SourceRow,
    Upstream,
    account_pubchem,
    headings_read,
    select_annotations,
    served,
)
from provsnap._core.queries import (
    QueryRows,
    check_query_record,
    query_record_id,
    query_standard_values,
    select_rows,
)
from provsnap._core.reader import read_lock, require_sources, require_transforms
from provsnap._core.recipe import (
    AnnotationLabels,
    Listed,
    NormalizedSource,
    Recipe,
    RecipeSelect,
    RecipeSource,
    RecipeSrcIdFilter,
    Release,
    check_public_year,
    check_query_name,
    check_recipe_identity,
    check_selection_parts,
    normalize_query_key,
    normalize_recipe,
    parse_recipe,
    query_sources,
    query_text,
    rcsb_selection,
    resolve_pin,
    sort_query_names,
    sort_source_ids,
    sql_from_file,
    stated_parts,
)
from provsnap._core.selection import (
    BUILT_IN_SOURCES,
    CompoundsPart,
    LabelRegistry,
    WholeHeadings,
    account_selection,
)
from provsnap._core.toml_text import read_toml
from provsnap._core.values import parse_date_string

VECTORS = load_vectors()
BY_ID = {vector["id"]: vector for vector in VECTORS}

SECTIONS = {
    "9.4": 19,
    "9.6": 4,
    "9.8": 3,
    "9.12": 44,
    "11.1": 117,
    "11.2": 17,
    "11.3": 12,
    "11.4": 85,
    "11.5": 32,
    "13.1": 172,
    "13.2": 4,
}
"""The sections run here, each with the number of vectors it has."""

COVERED = [vector for vector in VECTORS if vector["section"] in SECTIONS]


@dataclass(frozen=True)
class Outcome:
    """What provsnap computed for an accepted vector.

    Attributes:
        canonical: The bytes that were hashed.
        sha256: The digest string that provsnap computed.
    """

    canonical: bytes
    sha256: str


def _hashed(value: JsonValue) -> Outcome:
    canonical = canonical_json(value)
    return Outcome(canonical, digest(canonical))


def _repeated(repeat: dict[str, Any]) -> bytes:
    return bytes.fromhex(repeat["byte_hex"]) * int(repeat["count"])


def _lock_bytes(vector: Vector) -> bytes:
    if vector.has_input("lock_file_repeat"):
        return _repeated(vector.input("lock_file_repeat"))
    if vector.has_input("lock_file_parts"):
        return b"".join(
            str(part["text"]).encode("ascii") * int(part["count"])
            for part in vector.input("lock_file_parts")
        )
    if vector.has_input("lock_file_hex"):
        return bytes.fromhex(vector.input("lock_file_hex"))
    if vector.has_input("lock_file_text"):
        return str(vector.input("lock_file_text")).encode()
    if vector.has_input("lock"):
        return json.dumps(vector.input("lock")).encode()
    if vector.has_input("note"):
        assert "recomputed" in vector.input("note")
    base = BY_ID[vector.input("base_vector")]["input"]["lock"]
    return json.dumps(changed_lock(base, vector.input("changes"))).encode()


def _outcomes(
    seen: dict[str, Any], bounds: dict[str, Any] | None
) -> dict[str, WindowOutcome] | None:
    if bounds is None:
        return None
    window = parse_window(bounds["since"], bounds["before"])
    return {
        one: window_outcome(
            public_interval(answer["_public_on"], answer["_public_precision"]), window
        )
        for one, answer in seen.items()
        if answer["status"] == "returned"
    }


def _accounting(vector: Vector) -> Outcome:
    upstream = vector.input("upstream")
    answers = {one: seen["status"] for one, seen in upstream.items()}
    outcomes = _outcomes(upstream, vector.input("window"))
    accounting = account_selection(vector.input("ids"), answers, outcomes)
    return _hashed(accounting.value())


def _pubchem_accounting(vector: Vector) -> Outcome:
    assert vector.input("source") == "pubchem"
    upstream = vector.input("upstream")
    assert set(upstream) <= {"compounds", "assays"}
    compounds = upstream.get("compounds", {})
    request = PubchemRequest(
        ids=vector.input("ids"),
        linked=vector.input("linked_compounds"),
        assays=vector.input("assays"),
        sources=SourceFilter.model_validate(vector.input("sources")),
    )
    answers = {
        aid: served(AssayAnswer, answer, "assay")
        for aid, answer in upstream.get("assays", {}).items()
    }
    try:
        accounting = account_pubchem(
            request,
            {one: answer["status"] for one, answer in compounds.items()},
            _outcomes(compounds, vector.input("window")),
            answers,
        )
    except UpstreamError:
        # An upstream failure is no condition of the specification: the file
        # gives it as this result, from which no lock is written.
        return _hashed({"outcome": "upstream_failure"})
    return _hashed(accounting.value())


def _derived(vector: Vector) -> Outcome:
    lock = vector.input("lock")
    parent = BY_ID[vector.input("parent_vector")]["input"]["lock"]
    model = read_lock(json.dumps(lock).encode())
    assert model.content.parents == (snapshot_id(parent["content"]),)
    assert lock["licensing"]["registry"] == parent["licensing"]["registry"]
    assert model.licensing_id == vector["licensing_id"]
    inherited = {entry["name"]: entry for entry in parent["content"]["record_sets"]}
    licensed = {entry["name"]: entry for entry in lock["licensing"]["record_sets"]}
    index = vector["derived_index"]
    assert [record_set.name for record_set in model.content.record_sets] == list(index)
    for record_set in model.content.record_sets:
        rows = index[record_set.name]
        source = inherited[record_set.name]
        assert (record_set.tier, record_set.schema_sha256) == (
            source["tier"],
            source["schema_sha256"],
        )
        assert record_set.records == len(rows)
        assert record_set.root_sha256 == data_root(
            (row["_id"], row["_record_sha256"]) for row in rows
        )
        entry = licensed[record_set.name]
        assert entry["license_root_sha256"] == license_root(
            (row["_id"], row["_license"]) for row in rows
        )
        assert entry["licenses"] == dict(Counter(row["_license"] for row in rows))
    return Outcome(
        canonical_json(lock["content"], integers_only=True), model.snapshot_id
    )


def _changed_read(vector: Vector) -> Outcome:
    lock = changed_lock(
        BY_ID[vector.input("base_vector")]["input"]["lock"], vector.input("changes")
    )
    model = read_lock(json.dumps(lock).encode())
    return Outcome(
        canonical_json(lock["content"], integers_only=True), model.snapshot_id
    )


def _query_id(vector: Vector) -> Outcome:
    row = vector.input("row")
    key = vector.input("key")
    assert sorted(key) == key
    return _hashed(query_record_id(vector.input("id_prefix"), {k: row[k] for k in key}))


def _query_rows(query: dict[str, Any]) -> QueryRows:
    # A vector that tests no source filter gives the query's first three
    # members only; a query that states no filter records these two.
    return QueryRows.model_validate(
        {"source_column": None, "sources": {"exclude": None, "include": None}, **query}
    )


def _query_row(vector: Vector) -> Outcome:
    query = vector.input("query")
    if vector.has_input("row"):
        values = query_standard_values(
            query["id_prefix"], query["key"], query["public_year"], vector.input("row")
        )
        return _hashed(values)
    record = dict(vector.input("record"))
    if record["_public_on"] is not None:
        record["_public_on"] = parse_date_string(record["_public_on"])
    check_query_record(_query_rows(query), record)
    pytest.fail(f"{vector.id}: the record was accepted")


def _query_selection(vector: Vector) -> Outcome:
    query = QueryRows.model_validate(vector.input("query"))
    bounds = vector.input("window")
    window = None
    if bounds is not None:
        assert set(bounds) == {"since", "before"}
        window = parse_window(bounds["since"], bounds["before"])
    return _hashed(select_rows(query, vector.input("rows"), window).value())


_SAFE_INTEGER = 2**53 - 1


def _toml_as_json(value: object) -> JsonValue:
    # The file's conventions for the parsed document of a `toml-*` vector.
    if isinstance(value, dict):
        return {str(key): _toml_as_json(member) for key, member in value.items()}
    if isinstance(value, list):
        return [_toml_as_json(item) for item in value]
    return _toml_scalar(value)


def _toml_scalar(value: object) -> JsonValue:
    if type(value) is int and abs(value) > _SAFE_INTEGER:
        return {"toml_type": "integer", "decimal": str(value)}
    if type(value) is float and not math.isfinite(value):
        kind = "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
        return {"toml_type": kind}
    if isinstance(value, dt.datetime):
        kind = "local-date-time" if value.tzinfo is None else "offset-date-time"
        return {"toml_type": kind}
    if isinstance(value, dt.date | dt.time):
        kind = "local-date" if isinstance(value, dt.date) else "local-time"
        return {"toml_type": kind}
    assert isinstance(value, str | int | float | bool)
    return value


def _canonical_at_any_depth(value: JsonValue) -> bytes:
    # `canonical_json` refuses nesting deeper than a lock allows, so this joins
    # arrays and objects itself, in canonical order.
    if isinstance(value, dict):
        order = json.loads(canonical_json(dict.fromkeys(value, 0)))
        members = [
            canonical_json(key) + b":" + _canonical_at_any_depth(value[key])
            for key in order
        ]
        return b"{" + b",".join(members) + b"}"
    if isinstance(value, list):
        return b"[" + b",".join(_canonical_at_any_depth(item) for item in value) + b"]"
    return canonical_json(value)


def _toml(vector: Vector) -> Outcome:
    document = _toml_as_json(read_toml(vector.input("toml_text")))
    canonical = _canonical_at_any_depth(document)
    return Outcome(canonical, digest(canonical))


def _recipe_file(vector: Vector) -> Outcome:
    if vector.has_input("recipe_file_repeat"):
        data = _repeated(vector.input("recipe_file_repeat"))
    else:
        data = bytes.fromhex(vector.input("recipe_file_hex"))
    if vector.has_input("recipe_file_text"):
        assert data == str(vector.input("recipe_file_text")).encode()
    recipe = parse_recipe(data)
    check_recipe_identity(recipe.name, recipe.version)
    pytest.fail(f"{vector.id}: the recipe file was accepted")


def _recipe_select(source: str, parts: dict[str, Any]) -> RecipeSelect:
    # The vector file calls the parts of a selection by its own words; this
    # spells them in the recipe model. A part that is null is not stated.
    select: dict[str, Any] = {}
    compounds: dict[str, Any] = {}
    assays: dict[str, Any] = {}
    tables = {
        "ids": (compounds, "ids") if source == "pubchem" else (select, "ids"),
        "compound_headings": (compounds, "headings"),
        "all_headings": (compounds, "all_headings"),
        "assays": (assays, "ids"),
    }
    for name, value in parts.items():
        if value is None or name == "registry":
            continue
        if name in tables:
            table, member = tables[name]
            table[member] = value
        elif name == "assay_sources":
            assays["sources"] = value
        elif name == "window":
            select["public"] = {
                bound: dt.date.fromisoformat(day)
                for bound, day in value.items()
                if day is not None
            }
        else:
            select[name] = value
    if compounds:
        select["compounds"] = compounds
    if assays:
        select["assays"] = assays
    return RecipeSelect.model_validate(select)


def _normalized(
    source: str,
    select: RecipeSelect,
    labels: AnnotationLabels | None = None,
    listed: Listed | None = None,
) -> NormalizedSource:
    stated = RecipeSource(id=source, select=select)
    recipe = Recipe(name="r", version="1", source=(stated,))
    (normalized,) = normalize_recipe(recipe, {}, labels, listed).sources
    return normalized


def _source_table(vector: Vector) -> list[SourceRow]:
    return [
        served(SourceRow, value, "source") for value in vector.input("upstream_sources")
    ]


def _selection_parts(vector: Vector) -> Outcome:
    # `normalize_recipe` runs only to check that the whole recipe holds.
    source = vector.input("source")
    select = _recipe_select(source, vector.input("selection"))
    _normalized(source, select)
    return _hashed(list(stated_parts(select)))


def _labels(parts: dict[str, Any]) -> AnnotationLabels | None:
    registry = parts.get("registry")
    if registry is None:
        return None
    assert set(registry["annotation_license_ids"]) <= set(registry["license_ids"])
    return AnnotationLabels(
        registry=LabelRegistry(version=registry["version"], sha256=registry["sha256"]),
        labels=tuple(registry["annotation_license_ids"]),
    )


def _pubchem_parts(vector: Vector) -> Outcome:
    assert vector.input("source") == "pubchem"
    parts = dict(vector.input("parts"))
    if vector.has_input("headings_code_points"):
        parts["headings"] = [
            {"heading": string_from_code_points(points)}
            for points in vector.input("headings_code_points")
        ]
    listed = None
    if vector.has_input("upstream_sources"):
        listed = Listed(pubchem_sources=tuple(_source_table(vector)))
    select = _recipe_select("pubchem", parts)
    source = _normalized("pubchem", select, _labels(parts), listed)
    result: dict[str, JsonValue] = {
        "ids": None if source.ids is None else [*source.ids],
        "record_sets": [*source.record_sets],
        "options": thaw_object(source.options),
    }
    return _hashed(result)


def _pubchem_part_options(
    options: dict[str, Any],
) -> tuple[WholeHeadings | None, CompoundsPart | None]:
    assert set(options) == {"headings", "compounds"}
    headings, compounds = options["headings"], options["compounds"]
    return (
        None if headings is None else WholeHeadings.model_validate(headings),
        None if compounds is None else CompoundsPart.model_validate(compounds),
    )


def _listed(vector: Vector) -> list[Heading]:
    return [
        served(Heading, value, "heading") for value in vector.input("upstream_headings")
    ]


def _heading_list(vector: Vector) -> Outcome:
    assert vector.input("source") == "pubchem"
    headings, compounds = _pubchem_part_options(vector.input("options"))
    run = vector.input("run") if vector.has_input("run") else "recipe"
    read = headings_read(headings, compounds, _listed(vector), run)
    return _hashed(read.value())


def _annotation(value: dict[str, Any]) -> dict[str, Any]:
    # A vector that holds no two copies of one annotation gives no hashed
    # values and no license keys, which nothing then compares.
    return {"hashed": {}, "license_keys": [], **value}


def _selects(vector: Vector) -> Outcome:
    assert vector.input("source") == "pubchem"
    headings, compounds = _pubchem_part_options(vector.input("options"))
    annotations = [
        served(Annotation, _annotation(value), "annotation")
        for value in vector.input("annotations")
    ]
    upstream = Upstream(
        headings=tuple(_listed(vector)), sources=tuple(_source_table(vector))
    )
    selected = select_annotations(
        headings, compounds, vector.input("selected_compounds"), annotations, upstream
    )
    return _hashed(selected.value())


def _parts(vector: Vector) -> Outcome:
    if vector.has_input("known_sources"):
        assert vector.input("known_sources") == list(BUILT_IN_SOURCES)
    check_selection_parts(vector.input("source"), vector.input("states"))
    pytest.fail(f"{vector.id}: the selection was accepted")


def _identity(vector: Vector) -> Outcome:
    name, version = check_recipe_identity(vector.input("name"), vector.input("version"))
    return _hashed({"name": name, "version": version})


def _source_order(vector: Vector) -> Outcome:
    return _hashed(list(sort_source_ids(vector.input("source_ids"))))


def _ids(vector: Vector) -> Outcome:
    if vector.has_input("tokens"):
        tokens = vector.input("tokens")
    else:
        token = vector.input("token")
        assert string_from_code_points(vector.input("code_points")) == token
        tokens = [token]
    source = vector.input("source")
    if vector.has_input("id_kind"):
        assert (source, vector.input("id_kind")) == ("pubchem", "assay")
        return _hashed(list(normalize_aids(tokens)))
    return _hashed(list(normalize_ids(source, tokens)))


def _id_file(vector: Vector) -> Outcome:
    return _hashed(list(id_tokens(bytes.fromhex(vector.input("id_file_bytes_hex")))))


def _pin(vector: Vector) -> Outcome:
    stated = vector.input("releases")
    releases = None if stated is None else [Release(**entry) for entry in stated]
    return _hashed(
        resolve_pin(vector.input("as_of"), vector.input("release"), releases)
    )


def _selection(vector: Vector) -> Outcome:
    assert vector.input("source") == "rcsb"
    chosen, options = rcsb_selection(vector.input("record_sets"), vector.input("files"))
    return _hashed({"record_sets": list(chosen), "options": options})


def _query_text(vector: Vector) -> Outcome:
    file = vector.input("file_bytes_hex")
    sql = query_text(vector.input("sql"), None if file is None else bytes.fromhex(file))
    return _hashed(sql)


def _query_name(vector: Vector) -> Outcome:
    return _hashed(check_query_name(vector.input("query_name")))


def _query_sources(vector: Vector) -> Outcome:
    stated = vector.input("sources")
    sources = None if stated is None else RecipeSrcIdFilter.model_validate(stated)
    recorded = query_sources(
        vector.input("source_column"),
        sources,
        vector.input("columns"),
        vector.input("release_src_ids"),
    )
    return _hashed(recorded)


def _query_declaration(vector: Vector) -> Outcome:
    if vector.has_input("query_names"):
        return _hashed(list(sort_query_names(vector.input("query_names"))))
    if vector.has_input("file_bytes_hex"):
        return _hashed(sql_from_file(bytes.fromhex(vector.input("file_bytes_hex"))))
    columns = vector.input("columns")
    if vector.has_input("key"):
        return _hashed(list(normalize_query_key(vector.input("key"), columns)))
    check_public_year(vector.input("public_year"), columns)
    pytest.fail(f"{vector.id}: public_year was accepted")


def _read(vector: Vector) -> Outcome:
    model = read_lock(_lock_bytes(vector))
    content = vector.input("lock")["content"]
    return Outcome(canonical_json(content, integers_only=True), model.snapshot_id)


def _usable(vector: Vector) -> Outcome:
    lock = BY_ID[vector.input("lock_vector")]["input"]["lock"]
    model = read_lock(json.dumps(lock).encode())
    if vector.input("operation") == "plan_fetch":
        require_sources(model, vector.input("known_sources"))
    else:
        known = [(name, version) for name, version in vector.input("known_transforms")]
        require_transforms(model, known)
    pytest.fail(f"{vector.id}: the operation was allowed")


HANDLERS: dict[str, tuple[tuple[str, Callable[[Vector], Outcome]], ...]] = {
    "9.4": (("source", _pubchem_accounting), ("upstream", _accounting)),
    "9.6": (("base_vector", _changed_read),),
    "9.8": (("parent_vector", _derived), ("base_vector", _changed_read)),
    "9.12": (
        ("id_prefix", _query_id),
        ("rows", _query_selection),
        ("query", _query_row),
        ("annotations", _selects),
        ("run", _heading_list),
        ("lock", _read),
    ),
    "11.1": (
        ("toml_text", _toml),
        ("recipe_file_hex", _recipe_file),
        ("recipe_file_repeat", _recipe_file),
        ("states", _parts),
        ("name", _identity),
        ("source_ids", _source_order),
    ),
    "11.2": (("id_file_bytes_hex", _id_file), ("source", _ids)),
    "11.3": (("releases", _pin),),
    "11.4": (
        ("states", _parts),
        ("selection", _selection_parts),
        ("upstream_headings", _heading_list),
        ("parts", _pubchem_parts),
        ("source", _selection),
    ),
    "11.5": (
        ("query_name", _query_name),
        ("sql", _query_text),
        ("query_names", _query_declaration),
        ("file_bytes_hex", _query_declaration),
        ("release_src_ids", _query_sources),
        ("columns", _query_declaration),
    ),
    "13.1": (
        ("lock_file_repeat", _read),
        ("lock_file_parts", _read),
        ("lock_file_hex", _read),
        ("lock_file_text", _read),
        ("base_vector", _read),
        ("lock", _read),
    ),
    "13.2": (("lock_vector", _usable), ("lock", _read)),
}
"""Each section's handlers, keyed by an input member that only its vectors have."""


def _handler(vector: Vector) -> Callable[[Vector], Outcome]:
    for key, handler in HANDLERS[vector["section"]]:
        if vector.has_input(key):
            return handler
    pytest.fail(f"{vector.id}: no handler knows this input")


def test_every_vector_of_these_sections_runs() -> None:
    """The file holds exactly the expected vectors of each section run here."""
    assert Counter(vector["section"] for vector in COVERED) == SECTIONS


@pytest.mark.parametrize("data", COVERED, ids=[vector["id"] for vector in COVERED])
def test_the_vector_holds(data: dict[str, Any]) -> None:
    """Each vector gives its canonical bytes and digest, or its error."""
    vector = Vector(data)
    handler = _handler(vector)
    if vector.has("rejected"):
        assert vector["rejected"] is True
        with pytest.raises(ProvsnapError) as caught:
            handler(vector)
        assert caught.value.code == vector["error"]
        assert vector["canonical_bytes"] is None
        assert vector["sha256"] is None
    else:
        outcome = handler(vector)
        expected = vector["canonical_bytes"].encode()
        if vector.has("canonical_bytes_hex"):
            assert bytes.fromhex(vector["canonical_bytes_hex"]) == expected
        assert digest(expected) == vector["sha256"]
        assert outcome.canonical == expected
        assert outcome.sha256 == vector["sha256"]
        if vector.has("differs_from"):
            assert BY_ID[vector["differs_from"]]["sha256"] != outcome.sha256
    assert vector.unread() == []


WHOLE_LOCKS = [
    vector
    for vector in VECTORS
    if not vector.get("rejected")
    and vector["section"] in {"9.6", "9.8", "9.12", "10.1", "10.3", "13.2"}
    and ("lock" in vector["input"] or "base_vector" in vector["input"])
]
"""Every accepted vector of these sections that holds a whole lock."""


@pytest.mark.parametrize("data", WHOLE_LOCKS, ids=[v["id"] for v in WHOLE_LOCKS])
def test_every_accepted_lock_passes_the_reader(data: dict[str, Any]) -> None:
    """A lock that a vector accepts is read, and keeps the IDs it states."""
    inputs = data["input"]
    if "lock" in inputs:
        lock = inputs["lock"]
    else:
        lock = changed_lock(
            BY_ID[inputs["base_vector"]]["input"]["lock"], inputs["changes"]
        )
    model = read_lock(json.dumps(lock, indent=2).encode())
    assert model.snapshot_id == lock["snapshot_id"] == snapshot_id(lock["content"])
    assert model.licensing_id == lock["licensing_id"] == licensing_id(lock["licensing"])


def test_the_file_layout_vector_passes_the_reader() -> None:
    """A lock written with other member order and escapes reads the same."""
    vector = BY_ID["lock-file-layout-ignored"]
    model = read_lock(vector["input"]["lock_file_text"].encode())
    assert model.snapshot_id == vector["sha256"]
    assert model == read_lock(
        json.dumps(BY_ID[vector["same_as"]]["input"]["lock"]).encode()
    )
