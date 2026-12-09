# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The independent verifier reproduces every lock-v1 known-answer vector.

Each vector names its input in a form any language can read, as "Format" in the
lock specification (`docs/spec/lock-v1.md`) lays out, and the specification
cites each vector under the section that it tests. A handler, picked by the
vector's input members, turns that input into the canonical bytes through the
verifier, and the test compares them byte for byte and digest for digest, or
compares the error condition of a rejected vector. Nothing is unexamined: the
test fails for a vector that no handler takes, for an input member that its
handler never reads, and for a top-level member that no check compares.
ADR 0016 records why the vectors and the verifier exist.
"""

import copy
import hashlib
import json
import re
import struct
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from oracle.example import (
    CARRIER,
    FILE,
    VECTORS,
    file_of_parts,
    record_set_sources,
    release_file,
    repeated_file,
    with_ids,
)
from oracle.lockv1 import (
    BUILT_IN_SOURCES,
    CODES,
    LockV1Error,
    Number,
    PubChemRequest,
    RecordSetInput,
    UpstreamError,
    account_pubchem,
    account_selection,
    assign_license,
    carrier_record,
    check_id_file,
    check_index,
    check_query_name,
    check_query_record,
    check_registry_license_ids,
    check_same_ids,
    check_schema,
    check_selection_parts,
    check_usable,
    check_window,
    closed,
    content_bytes,
    content_sha256,
    convert,
    data_root,
    digest,
    exit_code,
    float_from_bits,
    format_date,
    index_leaves,
    index_row,
    interval,
    interval_object,
    jcs,
    join_key,
    license_root,
    load_rules,
    map_value,
    normalize_aids,
    normalize_ids,
    outcome,
    parse_date,
    pass_shows,
    payload_from_body,
    payload_text,
    pubchem_headings_read,
    pubchem_selected,
    pubchem_selection,
    query_id,
    query_key,
    query_names,
    query_public_year,
    query_rows_selected,
    query_sources,
    query_standard_values,
    raw_sha256,
    rcsb_selection,
    read_json_lines,
    read_lock,
    read_recipe_file,
    read_toml_1_0,
    recipe_identity,
    recipe_query_text,
    recompute_record_set,
    record_object,
    record_set_digest,
    rederive,
    resolve_pin,
    sequence_bytes,
    source_order,
    stated_parts,
    text_from_file,
    toml_as_json,
    tree_input,
    type_of_arrow,
    utc_day,
    verdict,
    verify_lock,
)

_PATH_STEP = re.compile(r"\[[^\]]*\]|[^.\[]+")
_INDEX = re.compile(r"\[[0-9]+\]")

METADATA = frozenset({"id", "section", "description", "hand_check", "input"})
"""Members that describe a vector and need no check."""

COMPARED = frozenset(
    {
        "canonical_bytes",
        "canonical_bytes_hex",
        "canonical_bytes_are",
        "sha256",
        "rejected",
        "error",
        "detail",
        "same_as",
        "differs_from",
        "wrong_answers",
    }
)
"""Members that `test_vector` checks for every vector that has them."""

INFORMATIVE_INPUTS = frozenset({"note"})
"""Input members that state a fact about the input and feed no computation."""


@dataclass
class Vector:
    """One vector, with a record of which of its members were read."""

    plain: dict[str, Any]
    typed: dict[str, Any]
    read: set[str] = field(default_factory=set)
    consumed: set[str] = field(default_factory=set)

    def has(self, key: str) -> bool:
        """Tell whether the input has a member, without reading it."""
        return key in self.plain["input"]

    def get(self, key: str) -> Any:
        """Read an input member as plain JSON."""
        self.read.add(key)
        return self.plain["input"][key]

    def carrier(self, key: str) -> Any:
        """Read an input member in the JSON carrier, number tokens as text."""
        self.read.add(key)
        return self.typed["input"][key]

    def member(self, key: str) -> Any:
        """Read a top-level member that a handler uses as an input."""
        self.consumed.add(key)
        return self.plain[key]


@dataclass
class Result:
    """What a handler computed: the canonical bytes, and any other answers."""

    data: bytes
    extras: dict[str, Any] = field(default_factory=dict)


def _text(code_points: list[str]) -> str:
    return "".join(chr(int(point.removeprefix("U+"), 16)) for point in code_points)


def _floats(value: Any) -> Any:
    """Read every number of a payload as a `float64` (vector conventions)."""
    if isinstance(value, Number):
        return convert("float64", value)
    if isinstance(value, list):
        return [_floats(item) for item in value]
    if isinstance(value, dict):
        return {key: _floats(item) for key, item in value.items()}
    return value


def _bits(value: object) -> str:
    return struct.pack(">d", value).hex()


def _schema(vector_id: str, overrides: dict[str, Any] | None = None) -> Any:
    schema = copy.deepcopy(VECTORS[vector_id]["input"]["schema"])
    for name, changes in (overrides or {}).items():
        next(f for f in schema["fields"] if f["name"] == name).update(changes)
    return schema


def _lock_bytes(lock: object) -> bytes:
    return json.dumps(lock, ensure_ascii=False, indent=2).encode()


def _changed_lock(base_vector: str, changes: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply a vector's changes to its base lock, then recompute both IDs."""
    lock = copy.deepcopy(VECTORS[base_vector]["input"]["lock"])
    for change in changes:
        if "path" in change:
            parent, key = _walk(lock, change["path"])
            value = copy.deepcopy(change["new_value"])
            if isinstance(parent, list) and key == len(parent):
                parent.append(value)  # A path one past the end adds an element.
            else:
                parent[key] = value
        elif "swap" in change:
            (first, a), (second, b) = (_walk(lock, path) for path in change["swap"])
            first[a], second[b] = second[b], first[a]
        else:
            parent, key = _walk(lock, change["remove"])
            del parent[key]
    return with_ids(lock)


def _walk(root: Any, path: list[Any]) -> tuple[Any, Any]:
    for step in path[:-1]:
        root = root[step]
    return root, path[-1]


def _tree(leaves: list[bytes]) -> Result:
    """Build a Merkle vector's answers: every leaf and every subtree."""
    nodes: list[tuple[int, int, str]] = []
    data = tree_input(leaves, nodes)
    printable = [all(0x20 <= byte <= 0x7E for byte in leaf) for leaf in leaves]
    return Result(
        data,
        {
            "leaf_data": [
                leaf.decode() if ok else None
                for leaf, ok in zip(leaves, printable, strict=True)
            ],
            "leaf_data_hex": [leaf.hex() for leaf in leaves],
            "leaf_hashes_hex": [
                hashlib.sha256(b"\x00" + leaf).hexdigest() for leaf in leaves
            ],
            "subtrees": [{"leaves": [lo, hi], "sha256_hex": h} for lo, hi, h in nodes],
            "published_root_hex": hashlib.sha256(data).hexdigest(),
        },
    )


def _string_value(v: Vector) -> Result:
    """A string given as code points."""
    type_name, text = v.get("type"), _text(v.get("code_points"))
    if v.has("value"):
        assert v.get("value") == text
    return Result(jcs(map_value(type_name, convert(type_name, text))))


def _typed_value(v: Vector) -> Result:
    """A typed or source value of one column."""
    type_name = v.get("type")
    nullable = v.get("nullable") if v.has("nullable") else True
    source = next((k for k in _SOURCE_FORMS if v.has(k)), None)
    if v.has("source_elements"):
        item = type_name.removeprefix("list<").removesuffix(">")
        given = [_source_value(item, e) for e in v.get("source_elements")]
        value = convert(type_name, given)
    elif source is not None:
        value = convert(type_name, _source_value(type_name, {source: v.get(source)}))
        if v.has("ieee754_hex"):
            assert _bits(value) == v.get("ieee754_hex")
    elif v.has("ieee754_hex"):
        value = float_from_bits(v.get("ieee754_hex"))
        if v.has("decimal"):
            assert convert("float64", Number(v.get("decimal"))) == value
    elif v.has("int_decimal"):
        value = int(v.get("int_decimal"))
    elif v.has("days"):
        value = v.get("days")
    else:
        value = convert(type_name, v.carrier("value"))
    return Result(jcs(map_value(type_name, value, nullable=nullable)))


_SOURCE_FORMS = ("source_text", "source_integer", "source_float")


def _source_value(type_name: str, given: dict[str, str] | None) -> object:
    """Read one source value of the vectors.

    Text for a numeric column is a number written as text; the other two forms
    are a binary integer and a binary64 value.
    """
    if given is None:
        return None
    ((form, text),) = given.items()
    if form == "source_integer":
        return int(text)
    if form == "source_float":
        return float(text)
    return Number(text) if type_name in {"int", "float64"} else text


def _date(v: Vector) -> Result:
    """A date string."""
    return Result(jcs(format_date(parse_date(v.get("date")))))


def _json(v: Vector) -> Result:
    """A JSON value or payload whose every number is a float.

    Its vectors test "Arrays and Objects" and "Source-Text Columns and Computed Values"
    in the lock specification.
    """
    if v.has("body_bytes_hex"):
        return Result(
            payload_from_body(bytes.fromhex(v.get("body_bytes_hex"))).encode()
        )
    if v.has("json_text"):
        text = v.get("json_text")
        if v.has("code_points_of_first_character"):
            assert text[:1] == _text(v.get("code_points_of_first_character"))
        return Result(payload_text(text).encode())
    if v.has("json"):
        return Result(jcs(_floats(v.carrier("json"))))
    key = _text(v.get("object_with_key_code_points"))
    return Result(jcs({key: _floats(v.carrier("value"))}))


def _arrow(v: Vector) -> Result:
    """The type name of an Arrow type."""
    arrow_type = v.get("arrow_type")
    if v.has("item_field_name"):
        # The name is everything between "list<" and the last ": " (vector
        # conventions); the type it names must not depend on it.
        name = v.get("item_field_name")
        assert arrow_type[len("list<") : arrow_type.rindex(": ")] == name
    return Result(jcs({"type": type_of_arrow(arrow_type)}))


def _schema_description(v: Vector) -> Result:
    """A schema description and its canonical form."""
    schema = check_schema(v.get("schema"))
    assert schema.sha256 == digest(jcs(schema.canonical))
    return Result(jcs(schema.canonical))


def _record(v: Vector) -> Result:
    """A record's record object, for the record hash."""
    if v.has("record"):
        record = v.carrier("record")
    else:
        record = copy.deepcopy(CARRIER[v.get("record_vector")]["input"]["record"])
        for column, value in v.get("record_overrides").items():
            record[column] = float_from_bits(value["ieee754_hex"])
    if v.has("schema"):
        description = v.get("schema")
    else:
        overrides = v.get("schema_overrides") if v.has("schema_overrides") else None
        description = _schema(v.get("schema_vector"), overrides)
    return Result(jcs(record_object(check_schema(description), record)))


def _carrier_line(v: Vector) -> Result:
    """One line of the record carrier, read to its record object."""
    schema = check_schema(_schema(v.get("schema_vector")))
    if v.has("carrier_file_text"):
        records = read_json_lines(v.get("carrier_file_text").encode())
        found = recompute_record_set(RecordSetInput(schema.canonical, records))
        members = ("records", "root_sha256", "license_root_sha256")
        return Result(jcs({member: found[member] for member in members}))
    if v.has("carrier_line_hex"):
        line = bytes.fromhex(v.get("carrier_line_hex"))
    else:
        line = v.get("carrier_line").encode()
    (record,) = read_json_lines(line + b"\n")
    return Result(jcs(carrier_record(schema, record)))


def _roots(v: Vector) -> Result:
    """A data or license root over index rows."""
    rows = v.get("index_rows")
    if v.has("records"):
        schema = check_schema(_schema(v.get("schema_vector")))
        computed = {
            row["_id"]: row
            for row in (index_row(schema, r) for r in v.carrier("records"))
        }
        assert {row["_id"]: row["_record_sha256"] for row in rows} == {
            key: row["_record_sha256"] for key, row in computed.items()
        }
        if v.has("file_bytes_hex"):
            # A described file is pinned by its record.
            files = v.get("file_bytes_hex").values()
            pinned = {r["content_sha256"] for r in v.carrier("records")}
            assert {content_sha256(bytes.fromhex(f)) for f in files} == pinned
    column = "_record_sha256" if rows and "_record_sha256" in rows[0] else "_license"
    result = _tree(index_leaves(rows, column))
    result.extras["leaf_order"] = sorted((row["_id"] for row in rows), key=str.encode)
    return result


def _merkle(v: Vector) -> Result:
    """The Merkle Tree Hash of raw leaves."""
    return _tree([bytes.fromhex(leaf) for leaf in v.get("leaves_hex")])


def _record_set(v: Vector) -> Result:
    """The record-set digest."""
    members = {
        key: v.get(key)
        for key in ("root_sha256", "schema_sha256", "license_root_sha256")
    }
    data = jcs(members)
    assert digest(data) == record_set_digest(**members)
    return Result(data)


def _sequence(v: Vector) -> Result:
    """A sequence digest, and the join key."""
    if v.has("molecule_type"):
        sequence = v.get("sequence")
        return Result(
            sequence_bytes(sequence),
            {"join_key": list(join_key(v.get("molecule_type"), sequence))},
        )
    text = _text(v.get("code_points"))
    assert v.get("sequence") == text
    return Result(sequence_bytes(text))


def _artifact(v: Vector) -> Result:
    """The `content_sha256` and the `raw_sha256` of an artifact."""
    raw = bytes.fromhex(v.get("raw_bytes_hex"))
    data = content_bytes(raw)
    assert content_sha256(raw) == digest(data)
    return Result(data, {"raw_sha256": raw_sha256(raw)})


def _verdict(v: Vector) -> Result:
    """The verdict over a set of license IDs."""
    result = verdict(
        v.get("license_ids"), v.get("registry_facts"), v.get("share_alike_compatible")
    )
    return Result(jcs(result))


def _query_id(v: Vector) -> Result:
    """The `_id` of a ChEMBL query row.

    Its vectors test "Options of the Built-in Sources" in the lock specification.
    """
    row = v.carrier("row")
    typed = {
        key: convert("int", value) if isinstance(value, Number) else value
        for key, value in row.items()
    }
    return Result(jcs(query_id(v.get("id_prefix"), v.get("key"), typed)))


def _normalize(v: Vector) -> Result:
    """A normalized list of compound, entry, or assay IDs.

    Its vectors test "Identifiers" in the lock specification.
    """
    source = v.get("source")
    if v.has("tokens"):
        tokens = v.get("tokens")
    else:
        tokens = [_text(v.get("code_points"))]
        assert v.get("token") == tokens[0]
    if v.has("id_kind"):
        assert (source, v.get("id_kind")) == ("pubchem", "assay")
        return Result(jcs(normalize_aids(tokens)))
    return Result(jcs(normalize_ids(source, tokens)))


def _window(v: Vector) -> Result:
    """A window outcome, or the excluded counts of candidates."""
    window = v.get("window")
    since, before = window["since"], window["before"]
    if v.has("candidates"):
        schema = check_schema(_schema(v.get("schema_vector")))
        rows = [index_row(schema, candidate) for candidate in v.carrier("candidates")]
        tally = Counter(
            outcome(interval(r["_public_on"], r["_public_precision"]), since, before)
            for r in rows
        )
        counts = {"imprecise": tally["imprecise"], "undated": tally["undated"]}
        return Result(jcs({"excluded": counts, "passed": tally["pass"]}))
    if v.has("_public_on"):
        span = interval(v.get("_public_on"), v.get("_public_precision"))
        return Result(
            jcs(
                {
                    "interval": interval_object(span),
                    "outcome": outcome(span, since, before),
                }
            )
        )
    check_window(since, before)
    message = "every vector with a bare window is rejected"
    raise AssertionError(message)


def _accounting(v: Vector) -> Result:
    """Every requested ID is selected or listed as missing.

    Its vectors test "`select`" in the lock specification. A `pubchem` vector
    accounts for each part apart.
    """
    if not v.has("source"):
        result = account_selection(v.get("ids"), v.get("upstream"), v.get("window"))
        return Result(jcs(result))
    assert v.get("source") == "pubchem"
    request = PubChemRequest(
        v.get("ids"),
        v.get("window"),
        v.get("linked_compounds"),
        v.get("assays"),
        v.get("sources"),
    )
    try:
        result = account_pubchem(request, v.get("upstream"))
    except UpstreamError:
        # No lock is written, and that is no condition of the specification.
        result = {"outcome": "upstream_failure"}
    return Result(jcs(result))


def _recipe(v: Vector) -> Result:
    """A recipe's identity, or the order of its sources.

    Its vectors test "General Rules" in the lock specification.
    """
    if v.has("source_ids"):
        return Result(jcs(source_order(v.get("source_ids"))))
    return Result(jcs(recipe_identity(v.get("name"), v.get("version"))))


def _pin(v: Vector) -> Result:
    """The pin that the recipe's as_of or release gives."""
    return Result(jcs(resolve_pin(v.get("as_of"), v.get("release"), v.get("releases"))))


def _selection(v: Vector) -> Result:
    """An `rcsb` selection, defaults written out.

    Its vectors test "Window, Record Sets, and Options" in the lock specification.
    """
    assert v.get("source") == "rcsb"
    return Result(jcs(rcsb_selection(v.get("record_sets"), v.get("files"))))


def _pubchem_selection(v: Vector) -> Result:
    """A `pubchem` selection, as far as the recipe decides it.

    Its vectors test "Window, Record Sets, and Options" in the lock specification.
    The registry of the run comes with the parts, and is not one of them, and
    PubChem's source table comes beside them where a filter needs it.
    """
    assert v.get("source") == "pubchem"
    parts = dict(v.get("parts"))
    registry = parts.pop("registry", None)
    table = v.get("upstream_sources") if v.has("upstream_sources") else None
    if v.has("headings_code_points"):
        # Whole headings that JSON cannot spell as strings.
        points = v.get("headings_code_points")
        parts["headings"] = [{"heading": _text(heading)} for heading in points]
    return Result(jcs(pubchem_selection(parts, registry, table)))


def _heading_list(v: Vector) -> Result:
    """The headings that each part reads, by PubChem's list of headings.

    Its vectors test "Window, Record Sets, and Options" in the lock specification,
    and those of a rebuild "Options of the Built-in Sources".
    """
    assert v.get("source") == "pubchem"
    rebuild = v.has("run") and v.get("run") == "rebuild"
    assert rebuild == v.has("run")
    read = pubchem_headings_read(
        v.get("options"), v.get("upstream_headings"), rebuild=rebuild
    )
    return Result(jcs(read))


def _pubchem_selects(v: Vector) -> Result:
    """The annotations, links, and linked compounds that the parts select.

    Its vectors test "Options of the Built-in Sources" in the lock specification.
    """
    assert v.get("source") == "pubchem"
    selected = pubchem_selected(
        v.get("options"),
        v.get("selected_compounds"),
        v.get("annotations"),
        v.get("upstream_headings"),
        v.get("upstream_sources"),
    )
    return Result(jcs(selected))


def _query_declaration(v: Vector) -> Result:
    """A query's key, publication year, and names.

    Its vectors test "ChEMBL Queries" in the lock specification.
    """
    if v.has("query_names"):
        return Result(jcs(query_names(v.get("query_names"))))
    if v.has("public_year"):
        return Result(jcs(query_public_year(v.get("public_year"), v.get("columns"))))
    return Result(jcs(query_key(v.get("key"), v.get("columns"))))


def _query_sources(v: Vector) -> Result:
    """A query's source filter, and the column that it tests.

    Its vectors test "ChEMBL Queries" in the lock specification.
    """
    normalized = query_sources(
        v.get("source_column"),
        v.get("sources"),
        v.get("columns"),
        v.get("release_src_ids"),
    )
    return Result(jcs(normalized))


def _query_rows(v: Vector) -> Result:
    """The rows that a query selects, by its source filter and its window.

    Its vectors test "Options of the Built-in Sources" in the lock specification.
    """
    rows = [_ints(row) for row in v.carrier("rows")]
    return Result(jcs(query_rows_selected(v.get("query"), rows, v.get("window"))))


def _query_record(v: Vector) -> Result:
    """What a query row's columns give, and a check.

    Its vectors test "Options of the Built-in Sources" in the lock specification.
    """
    query = v.get("query")
    if v.has("record"):
        check_query_record(query, _ints(v.carrier("record")))
        message = "every query record vector is rejected"
        raise AssertionError(message)
    return Result(jcs(query_standard_values(query, _ints(v.carrier("row")))))


def _ints(row: dict[str, Any]) -> dict[str, Any]:
    """Read a vector row's number tokens as `int` values (vector conventions)."""
    return {
        key: convert("int", value) if isinstance(value, Number) else value
        for key, value in row.items()
    }


def _exit_codes(v: Vector) -> Result:
    """The exit code of each condition, from each origin."""
    origins = v.get("origins")
    table = {
        code: {o: exit_code(code, o) for o in origins} for code in v.get("conditions")
    }
    return Result(jcs(table))


def _query_file(v: Vector) -> Result:
    """A query's SQL text, from its file or from `sql`.

    Its vectors test "ChEMBL Queries" in the lock specification.
    """
    file_hex = v.get("file_bytes_hex")
    if v.has("sql"):
        sql_file = None if file_hex is None else bytes.fromhex(file_hex)
        return Result(jcs(recipe_query_text(v.get("sql"), sql_file)))
    return Result(jcs(text_from_file(bytes.fromhex(file_hex))))


def _query_name(v: Vector) -> Result:
    """The name of a declared query.

    Its vectors test "ChEMBL Queries" in the lock specification.
    """
    check_query_name(v.get("query_name"))
    message = "every query name vector is rejected"
    raise AssertionError(message)


def _recipe_file(v: Vector) -> Result:
    """A recipe file, and its name and version.

    Its vectors test "General Rules" in the lock specification.
    """
    if v.has("recipe_file_repeat"):
        data = repeated_file(v.get("recipe_file_repeat"))
    else:
        data = bytes.fromhex(v.get("recipe_file_hex"))
    if v.has("recipe_file_text"):
        assert v.get("recipe_file_text").encode() == data
    return Result(jcs(read_recipe_file(data)))


def _selection_parts(v: Vector) -> Result:
    """A source's adapter, and its parts.

    Its vectors test "General Rules" and "Window, Record Sets, and Options" in the lock
    specification.
    """
    known = v.get("known_sources") if v.has("known_sources") else BUILT_IN_SOURCES
    check_selection_parts(v.get("source"), v.get("states"), known)
    message = "every selection-parts vector is rejected"
    raise AssertionError(message)


def _license_assignment(v: Vector) -> Result:
    """A record's license, or a registry's overlap.

    Its vectors test "`licensing`" in the lock specification.
    """
    columns, rules = v.get("key_columns"), v.get("rules")
    if v.has("keys"):
        return Result(jcs({"license": assign_license(columns, rules, v.get("keys"))}))
    load_rules(columns, rules)
    message = "every vector of rules without keys is rejected"
    raise AssertionError(message)


def _registry_ids(v: Vector) -> Result:
    """A registry's license IDs differ beyond letter case.

    Its vectors test "`licensing`" in the lock specification.
    """
    check_registry_license_ids(v.get("registry_license_ids"))
    message = "every vector of registry license IDs is rejected"
    raise AssertionError(message)


def _stated_parts(v: Vector) -> Result:
    """The parts that a selection states.

    Its vectors test "Window, Record Sets, and Options" in the lock specification.
    """
    return Result(jcs(stated_parts(v.get("source"), v.get("selection"))))


def _toml(v: Vector) -> Result:
    """TOML text read as TOML 1.0.0, shown as JSON.

    Its vectors test "General Rules" in the lock specification.
    """
    return Result(jcs(toml_as_json(read_toml_1_0(v.get("toml_text")))))


def _id_file(v: Vector) -> Result:
    """An ID file that a recipe names holds at least one ID.

    Its vectors test "Identifiers" in the lock specification.
    """
    check_id_file(bytes.fromhex(v.get("id_file_bytes_hex")))
    message = "every ID file vector is rejected"
    raise AssertionError(message)


def _pair(v: Vector) -> Result:
    """One ID stands for one content in two summaries.

    Its vectors test "Sensitivity" in the lock specification.
    """
    first, second = v.get("summaries")
    check_same_ids(first, second)
    message = "every pair vector is rejected"
    raise AssertionError(message)


def _index_check(v: Vector) -> Result:
    """A stored index, read in one pass, and its lock.

    Its vectors test "The Index" in the lock specification.
    """
    return Result(jcs(check_index(v.get("stored_index"), v.get("lock_record_set"))))


def _utc_day(v: Vector) -> Result:
    """The UTC date of a source timestamp."""
    return Result(jcs(utc_day(v.get("timestamp"))))


def _claim(v: Vector) -> Result:
    """What a pass shows for each bound of a window.

    Its vectors test "Lower-Bound Dates" in the lock specification.
    """
    window = v.get("window")
    return Result(jcs(pass_shows(v.get("bound"), window["since"], window["before"])))


def _refusal(v: Vector) -> Result:
    """An operation that needs what the reader lacks.

    Its vectors test "Unknown Sources and Transforms" in the lock specification.
    """
    lock = read_lock(_lock_bytes(VECTORS[v.get("lock_vector")]["input"]["lock"]))
    sources = v.get("known_sources") if v.has("known_sources") else []
    transforms = v.get("known_transforms") if v.has("known_transforms") else []
    check_usable(lock, v.get("operation"), sources, [tuple(t) for t in transforms])
    message = "every refusal vector is rejected"
    raise AssertionError(message)


def _closed(v: Vector) -> Result:
    """The `closed` value of a selection window."""
    pin, window = v.get("pin"), v.get("window")
    value = closed(
        pin["kind"], pin["as_of"], accession=v.get("accession"), before=window["before"]
    )
    return Result(jcs({"closed": value}))


def _licensing(v: Vector) -> Result:
    """The licensing ID, also placed in the lock it assesses."""
    licensing = v.get("licensing")
    base = (
        "lock-snapshot-id" if licensing["record_sets"] else "lock-minimal-snapshot-id"
    )
    lock = copy.deepcopy(VECTORS[base]["input"]["lock"])
    lock["licensing"] = licensing
    read = read_lock(_lock_bytes(with_ids(lock)))
    return Result(jcs(licensing), {"snapshot_id": read["snapshot_id"]})


def _lock(v: Vector) -> Result:
    """Read a lockfile strictly; its snapshot ID covers content.

    Its vectors test "`snapshot_id`" and "Reading a Lock, and Versioning" in the lock
    specification.
    """
    if v.has("lock_file_repeat"):
        data = repeated_file(v.get("lock_file_repeat"))
    elif v.has("lock_file_parts"):
        data = file_of_parts(v.get("lock_file_parts"))
    elif v.has("lock_file_hex"):
        data = bytes.fromhex(v.get("lock_file_hex"))
    elif v.has("lock_file_text"):
        data = v.get("lock_file_text").encode()
    elif v.has("base_vector"):
        data = _lock_bytes(_changed_lock(v.get("base_vector"), v.get("changes")))
    else:
        data = _lock_bytes(v.get("lock"))
    lock: dict[str, Any] = read_lock(data)
    for entry in lock["content"]["record_sets"]:
        transform = entry["transform"]
        if transform["id"].startswith("provsnap.") and transform["version"] != 1:
            with pytest.raises(LockV1Error) as refused:
                rederive(transform, [])
            assert refused.value.code == "lock.unknown_transform"
    if "computed_from" in v.plain:
        _verify_example(lock, data, v.member("computed_from"))
    return Result(jcs(lock["content"]), {"licensing_id": lock["licensing_id"]})


def _verify_example(lock: dict[str, Any], data: bytes, sources: dict[str, Any]) -> None:
    """Recompute the whole example lock from the vectors behind it."""
    entries = {entry["name"]: entry for entry in lock["content"]["record_sets"]}
    assessed = {item["name"]: item for item in lock["licensing"]["record_sets"]}
    inputs, described = {}, []
    for name, given in record_set_sources(sources).items():
        described += list(given.described.values())
        inputs[name] = RecordSetInput(given.schema, given.carrier_records)
        assert VECTORS[given.schema_vector]["sha256"] == entries[name]["schema_sha256"]
        assert VECTORS[given.records_vector]["sha256"] == entries[name]["root_sha256"]
        license_root_sha256 = assessed[name]["license_root_sha256"]
        assert VECTORS[given.license_vector]["sha256"] == license_root_sha256
        for counts_vector in given.count_vectors:
            window = next(
                s for s in lock["content"]["sources"] if name.startswith(s["id"] + ".")
            )
            excluded = window["select"]["window"]["excluded"]
            expected = jcs({"excluded": excluded, "passed": entries[name]["records"]})
            assert VECTORS[counts_vector]["canonical_bytes"].encode() == expected
    (pinned,) = lock["content"]["artifacts"]
    raw = {(pinned["source"], pinned["name"]): release_file(sources)}
    report = verify_lock(data, inputs, raw, described)
    assert report.ok, report.mismatches
    accounting = VECTORS[sources["select.missing of rcsb"]]
    (rcsb,) = (s for s in lock["content"]["sources"] if s["id"] == "rcsb")
    select = rcsb["select"]
    expected = {"missing": select["missing"], "excluded": select["window"]["excluded"]}
    assert json.loads(accounting["canonical_bytes"]).items() >= expected.items()
    assert VECTORS[sources["verdict"]]["sha256"] == digest(
        jcs(lock["licensing"]["verdict"])
    )


def _derived(v: Vector) -> Result:
    """A derived lock, re-derived from its parent's records.

    Its vectors test "The Derivation Record" in the lock specification.
    """
    parent = VECTORS[v.get("parent_vector")]
    sources = record_set_sources(parent["computed_from"])
    lock: dict[str, Any] = read_lock(_lock_bytes(v.get("lock")))
    assert lock["content"]["parents"] == [parent["sha256"]]
    # One parent: its name, version, and registry carry over.
    parent_lock = parent["input"]["lock"]
    for member in ("name", "version"):
        assert lock["content"][member] == parent_lock["content"][member]
    assert lock["licensing"]["registry"] == parent_lock["licensing"]["registry"]
    parent_entries = {
        e["name"]: e for e in parent["input"]["lock"]["content"]["record_sets"]
    }
    parent_roots = {
        e["name"]: e["license_root_sha256"]
        for e in parent["input"]["lock"]["licensing"]["record_sets"]
    }
    licensing = {item["name"]: item for item in lock["licensing"]["record_sets"]}
    derived_index = {}
    for entry in lock["content"]["record_sets"]:
        name = entry["name"]
        schema = check_schema(sources[name].schema)
        rows = [index_row(schema, r) for r in sources[name].carrier_records]
        kept, excluded = rederive(entry["transform"], rows)
        kept = sorted(kept, key=lambda row: str(row["_id"]).encode())
        derived_index[name] = [
            {k: row[k] for k in ("_id", "_record_sha256", "_license")} for row in kept
        ]
        inherited = parent_entries[name]
        assert (entry["schema_sha256"], entry["tier"]) == (
            inherited["schema_sha256"],
            inherited["tier"],
        )
        refs = {ref["kind"]: ref["digest"] for ref in entry["derived_from"]}
        assert refs["record_set"] == inherited["root_sha256"]
        assert refs.get("license_map", parent_roots[name]) == parent_roots[name]
        assert (entry["records"], entry["root_sha256"], entry["excluded"]) == (
            len(kept),
            data_root(kept),
            excluded,
        )
        assert licensing[name]["license_root_sha256"] == license_root(kept)
        assert licensing[name]["licenses"] == dict(
            Counter(str(row["_license"]) for row in kept)
        )
    return Result(
        jcs(lock["content"]),
        {"licensing_id": lock["licensing_id"], "derived_index": derived_index},
    )


HANDLERS: list[tuple[str, Callable[[Vector], Result]]] = [
    # The first input member found picks the handler.
    ("conditions", _exit_codes),
    ("states", _selection_parts),
    ("selection", _stated_parts),
    ("toml_text", _toml),
    ("id_file_bytes_hex", _id_file),
    ("summaries", _pair),
    ("recipe_file_hex", _recipe_file),
    ("recipe_file_repeat", _recipe_file),
    ("query_name", _query_name),
    ("key_columns", _license_assignment),
    ("registry_license_ids", _registry_ids),
    ("stored_index", _index_check),
    ("timestamp", _utc_day),
    ("bound", _claim),
    ("lock_vector", _refusal),
    ("rows", _query_rows),
    ("query", _query_record),
    ("release_src_ids", _query_sources),
    ("columns", _query_declaration),
    ("query_names", _query_declaration),
    ("body_bytes_hex", _json),
    ("carrier_file_text", _carrier_line),
    ("carrier_line_hex", _carrier_line),
    ("parent_vector", _derived),
    ("lock", _lock),
    ("lock_file_text", _lock),
    ("lock_file_hex", _lock),
    ("lock_file_repeat", _lock),
    ("lock_file_parts", _lock),
    ("base_vector", _lock),
    ("licensing", _licensing),
    ("arrow_type", _arrow),
    ("leaves_hex", _merkle),
    ("index_rows", _roots),
    ("file_bytes_hex", _query_file),
    ("carrier_line", _carrier_line),
    ("record", _record),
    ("record_vector", _record),
    ("schema", _schema_description),
    ("candidates", _window),
    ("upstream", _accounting),
    ("source_ids", _recipe),
    ("name", _recipe),
    ("releases", _pin),
    ("record_sets", _selection),
    ("parts", _pubchem_selection),
    ("annotations", _pubchem_selects),
    ("upstream_headings", _heading_list),
    ("raw_bytes_hex", _artifact),
    ("sequence", _sequence),
    ("id_prefix", _query_id),
    ("source", _normalize),
    ("license_ids", _verdict),
    ("pin", _closed),
    ("window", _window),
    ("root_sha256", _record_set),
    ("json", _json),
    ("json_text", _json),
    ("object_with_key_code_points", _json),
    ("date", _date),
    ("code_points", _string_value),
    ("type", _typed_value),
]
"""Each handler, by the input member that identifies its vectors."""


def run(vector: Vector) -> Result:
    """Compute a vector's answers through the verifier.

    Args:
        vector: The vector.

    Returns:
        The canonical bytes and any other answers.
    """
    handler = next(h for key, h in HANDLERS if vector.has(key))
    return handler(vector)


@pytest.mark.parametrize("vector_id", list(VECTORS))
def test_vector(vector_id: str) -> None:
    """Each vector reproduces: its bytes and digest, or its error condition."""
    vector = Vector(VECTORS[vector_id], CARRIER[vector_id])
    plain = vector.plain
    if plain.get("rejected"):
        with pytest.raises(LockV1Error) as caught:
            run(vector)
        assert caught.value.code == plain["error"], caught.value
        if plain["error"] in _NAMED_MEMBER and ": " in plain["detail"]:
            # The rejection names the member that the vector breaks, or one
            # inside it.
            expected = plain["detail"].split(": ")[0]
            assert _within(caught.value.detail.split(": ")[0], expected), caught.value
        assert (plain["canonical_bytes"], plain["sha256"]) == (None, None)
        extras: dict[str, Any] = {}
    else:
        assert "error" not in plain
        result = run(vector)
        data, extras = result.data, result.extras
        expected = (
            bytes.fromhex(plain["canonical_bytes_hex"])
            if "canonical_bytes_hex" in plain
            else None
        )
        assert data == (
            expected if expected is not None else plain["canonical_bytes"].encode()
        )
        assert ("canonical_bytes_hex" in plain) == any(
            not 0x20 <= byte <= 0x7E for byte in data
        )
        assert plain["canonical_bytes"] == _utf8_or_none(data)
        assert digest(data) == plain["sha256"]
        if "same_as" in plain:
            assert VECTORS[plain["same_as"]]["sha256"] == plain["sha256"]
        if "differs_from" in plain:
            assert VECTORS[plain["differs_from"]]["sha256"] != plain["sha256"]
        wrong = {
            key: value
            for key, value in plain.get("wrong_answers", {}).items()
            if key != "note"
        }
        assert digest(data).removeprefix("sha256:") not in wrong.values()
    answers = set(plain) - METADATA - COMPARED - vector.consumed
    assert answers <= extras.keys(), f"no check for {sorted(answers - extras.keys())}"
    for member in answers:
        assert extras[member] == plain[member], member
    assert vector.read == set(plain["input"]) - INFORMATIVE_INPUTS, (
        "an input member was never read"
    )


_NAMED_MEMBER = frozenset({"lock.invalid_structure", "lock.unsafe_name"})
"""The conditions whose vectors name, in their detail, the member they break."""


def _within(member: str, container: str) -> bool:
    """Tell whether a member path names `container` or a member inside it.

    The vectors' details sometimes leave out an element's index, as in
    `select.missing.reason` for `select.missing[0].reason`, so an index
    that `container` lacks may stand anywhere in `member`.
    """
    names, outer = _PATH_STEP.findall(member), _PATH_STEP.findall(container)
    for step in names:
        if outer and step == outer[0]:
            outer.pop(0)
        elif not _INDEX.fullmatch(step):
            return not outer
    return not outer


def _utf8_or_none(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


@pytest.mark.parametrize("form", ["arrays", "objects"])
def test_the_parts_of_a_deep_lock_build_its_text(form: str) -> None:
    """The parts of a 100,000-level vector, at 1,000 levels, give the written text.

    So the parts are read in their order, each in full, and each repeated as
    often as its count says.
    """
    parts = [
        part | {"count": 1000} if part["count"] == 100_000 else part
        for part in VECTORS[f"read-depth-100000-{form}-rejected"]["input"][
            "lock_file_parts"
        ]
    ]
    written = VECTORS[f"read-depth-1000-{form}-rejected"]["input"]["lock_file_text"]
    assert file_of_parts(parts) == written.encode()
    assert len(parts) == {"arrays": 2, "objects": 3}[form]


@pytest.mark.parametrize(
    "bad",
    [
        {"text": "[", "count": True},
        {"text": "[", "count": 2.0},
        {"text": "[", "count": -1},
        {"text": "\u00e9", "count": 1},
        {"text": 91, "count": 1},
        {"text": "[", "count": 1, "note": "x"},
    ],
    ids=["boolean", "float", "negative", "not-ascii", "not-text", "unknown-member"],
)
def test_a_part_of_another_form_is_refused(bad: dict[str, Any]) -> None:
    """A part is an ASCII text and a count, an integer, and nothing more.

    The part that is refused is named, after a part that is read.
    """
    good = {"text": "]", "count": 3}
    assert file_of_parts([good, {"text": "", "count": 0}]) == b"]]]"
    with pytest.raises(AssertionError) as caught:
        file_of_parts([good, bad])
    assert str(caught.value) == repr(bad)


def test_the_vector_file_is_complete() -> None:
    """All 920 vectors are present and checked, and they exercise every error code."""
    vectors = FILE["vectors"]
    rejected = [v for v in vectors if v.get("rejected")]
    assert len(vectors) == len(VECTORS) == FILE["count"] == 920
    assert len(rejected) == FILE["rejected_count"] == 524
    assert (
        sum(1 for v in vectors if v.get("hand_check")) == FILE["hand_check_count"] == 23
    )
    assert {v["error"] for v in rejected} == CODES
    assert all(any(key in v["input"] for key, _ in HANDLERS) for v in vectors)
