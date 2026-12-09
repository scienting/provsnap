# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The known-answer vectors of the encodings and digests, against the core.

Every vector of "Exit Codes", "Encodings", "The Value Mapping", "Record Hash",
"Schema Description and the `schema_sha256` Digest",
"Index, Roots, and the Record-Set Digest", "The Sequence Digest", "Artifacts",
and "The `snapshot_id` and `licensing_id` Identifiers" in the lock specification
(`docs/spec/lock-v1.md`) runs here. So do the two vectors of
"Precision and Intervals" in the lock specification that the record hash
enforces, through the role rule that a record's precision agrees with its date.
An accepted vector must give exactly its canonical bytes and its digest; a
rejected one must raise the error whose code it names. A test fails if a vector
of these sections is missing, if one has an input that no handler knows, or if a
member of a vector is left unread.
"""

import copy
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
import pytest
from lock_v1_vectors import (
    Vector,
    carrier_record,
    float_from_hex,
    float_to_hex,
    floats_only,
    load_vectors,
    string_from_code_points,
    typed_input,
)

from provsnap._core.arrow_types import type_name_of
from provsnap._core.artifacts import content_sha256, raw_sha256
from provsnap._core.canonical import (
    JsonValue,
    canonical_json,
    digest,
    licensing_id,
    snapshot_id,
)
from provsnap._core.diffing import (
    IndexSummary,
    RecordSetSummary,
    SnapshotSummary,
    check_index,
    diff_snapshots,
)
from provsnap._core.errors import CONDITIONS, Origin, ProvsnapError, exit_code
from provsnap._core.json_text import (
    parse_carrier_file,
    parse_carrier_line,
    payload_from_body,
    payload_text,
)
from provsnap._core.merkle import (
    data_root,
    license_root,
    merkle_tree_hash,
    record_set_digest,
)
from provsnap._core.records import record_object, record_sha256
from provsnap._core.schema import parse_schema
from provsnap._core.sequences import (
    canonical_sequence,
    sequence_join_key,
    sequence_sha256,
)
from provsnap._core.values import (
    canonical_value,
    convert_source_value,
    date32_string,
    parse_date_string,
)

VECTORS = load_vectors()
BY_ID = {vector["id"]: vector for vector in VECTORS}

SECTIONS = {
    "1.6": 1,
    "2.2": 6,
    "2.3.2": 38,
    "2.3.3": 6,
    "2.3.4": 4,
    "2.4": 11,
    "2.6": 2,
    "3.1": 30,
    "3.2": 16,
    "3.3": 21,
    "3.4": 7,
    "3.5": 24,
    "4.1": 6,
    "4.2": 4,
    "4.3": 8,
    "4.4": 2,
    "4.5": 2,
    "5.1": 1,
    "5.2": 8,
    "5.4": 9,
    "5.5": 9,
    "6.1": 18,
    "6.2": 8,
    "6.3": 12,
    "6.4": 5,
    "6.5": 1,
    "7.1": 14,
    "7.2": 2,
    "7.3": 4,
    "8.2": 11,
    "8.3": 11,
    "10.1": 3,
    "10.2": 3,
    "10.3": 14,
    "12.2": 2,
}
"""The sections run here, each with the number of vectors it has."""

COVERED = [vector for vector in VECTORS if vector["section"] in SECTIONS]

# Every Arrow type that a vector of the type vocabulary names.
ARROW_TYPES = {
    str(arrow_type): arrow_type
    for arrow_type in (
        pa.bool_(),
        pa.int8(),
        pa.int64(),
        pa.uint64(),
        pa.float64(),
        pa.string(),
        pa.large_string(),
        pa.string_view(),
        pa.dictionary(pa.int32(), pa.string()),
        pa.dictionary(pa.int8(), pa.large_string()),
        pa.date32(),
        pa.list_(pa.int32()),
        pa.list_(pa.field("element", pa.string())),
        pa.list_(pa.field("item", pa.date32(), nullable=False)),
        pa.list_(pa.dictionary(pa.int32(), pa.string())),
        pa.float32(),
        pa.float16(),
        pa.timestamp("us", tz="UTC"),
        pa.date64(),
        pa.decimal128(10, 2),
        pa.binary(),
        pa.null(),
        pa.struct([("a", pa.int32())]),
        pa.list_(pa.list_(pa.int32())),
        pa.large_list(pa.int32()),
        pa.list_(pa.float32()),
        pa.dictionary(pa.int8(), pa.int32()),
        pa.list_(pa.field("my item", pa.int32())),
        pa.list_(pa.field("a: b<c", pa.string(), nullable=False)),
        pa.list_(pa.field("", pa.float64())),
    )
}


@dataclass(frozen=True)
class Outcome:
    """What provsnap computed for an accepted vector.

    Attributes:
        canonical: The bytes that were hashed, or `None` where provsnap
            does not expose them, as for a streamed artifact.
        sha256: The digest string that provsnap computed.
    """

    canonical: bytes | None
    sha256: str


def _expected_bytes(vector: Vector) -> bytes:
    # The hex is authoritative where it is given, and the text then agrees.
    text = vector["canonical_bytes"]
    assert text is None or isinstance(text, str)
    if vector.has("canonical_bytes_hex"):
        data = bytes.fromhex(vector["canonical_bytes_hex"])
        assert text is None or text.encode() == data
        return data
    assert text is not None
    return text.encode()


def _hashed(canonical: bytes) -> Outcome:
    return Outcome(canonical, digest(canonical))


def _typed_value(vector: Vector) -> object:
    type_name = vector.input("type")
    if vector.has_input("source_elements"):
        elements = vector.input("source_elements")
        return convert_source_value(type_name, [_element(e) for e in elements])
    for key, read in (
        ("source_text", str),
        ("source_integer", int),
        ("source_float", float),
    ):
        if vector.has_input(key):
            typed = convert_source_value(type_name, read(vector.input(key)))
            if vector.has_input("ieee754_hex"):
                assert isinstance(typed, float)
                assert float_to_hex(typed) == vector.input("ieee754_hex")
            return typed
    if vector.has_input("ieee754_hex"):
        typed = float_from_hex(vector.input("ieee754_hex"))
        if vector.has_input("decimal"):
            assert float(vector.input("decimal")) == typed
        return typed
    return _plain_value(vector)


def _element(element: dict[str, str] | None) -> object:
    if element is None:
        return None
    ((form, text),) = element.items()
    return int(text) if form == "source_integer" else text


def _plain_value(vector: Vector) -> object:
    if vector.has_input("int_decimal"):
        return int(vector.input("int_decimal"))
    if vector.has_input("days"):
        return vector.input("days")
    if vector.has_input("code_points"):
        text = string_from_code_points(vector.input("code_points"))
        if vector.has_input("value"):
            assert vector.input("value") == text
        return text
    return vector.input("value")


def _value(vector: Vector) -> Outcome:
    type_name = vector.input("type")
    nullable = vector.input("nullable") if vector.has_input("nullable") else True
    typed = _typed_value(vector)
    return _hashed(canonical_json(canonical_value(type_name, typed, nullable=nullable)))


def _date(vector: Vector) -> Outcome:
    days = parse_date_string(vector.input("date"))
    return _hashed(canonical_json(date32_string(days)))


def _json(vector: Vector) -> Outcome:
    if vector.has_input("body_bytes_hex"):
        body = bytes.fromhex(vector.input("body_bytes_hex"))
        return _hashed(payload_from_body(body).encode())
    if vector.has_input("json_text"):
        text = vector.input("json_text")
        if vector.has_input("code_points_of_first_character"):
            first = vector.input("code_points_of_first_character")
            assert string_from_code_points(first) == text[0]
        return _hashed(payload_text(text).encode())
    if vector.has_input("json"):
        value = floats_only(vector.input("json"))
    else:
        key = string_from_code_points(vector.input("object_with_key_code_points"))
        value = {key: floats_only(vector.input("value"))}
    return _hashed(canonical_json(value))


def _arrow_type(vector: Vector) -> Outcome:
    arrow_type = ARROW_TYPES[vector.input("arrow_type")]
    if vector.has_input("item_field_name"):
        assert arrow_type.value_field.name == vector.input("item_field_name")
    return _hashed(canonical_json({"type": type_name_of(arrow_type)}))


def _schema(vector: Vector) -> Outcome:
    record = vector.input("record") if vector.has_input("record") else None
    schema = parse_schema(vector.input("schema"))
    if record is not None:
        typed = carrier_record(schema.description, record)
        return _hashed(canonical_json(record_object(schema, typed)))
    return Outcome(canonical_json(schema.description), schema.sha256)


def _named_schema(vector: Vector) -> dict[str, Any]:
    description = copy.deepcopy(BY_ID[vector.input("schema_vector")]["input"]["schema"])
    if vector.has_input("schema_overrides"):
        overrides = vector.input("schema_overrides")
        for field in description["fields"]:
            field.update(overrides.get(field["name"], {}))
    return description


def _record(vector: Vector) -> Outcome:
    description = _named_schema(vector)
    if vector.has_input("record"):
        record = vector.input("record")
    else:
        record = dict(BY_ID[vector.input("record_vector")]["input"]["record"])
        record.update(vector.input("record_overrides"))
    typed = carrier_record(description, record)
    schema = parse_schema(description)
    canonical = canonical_json(record_object(schema, typed))
    sha256 = record_sha256(schema, typed)
    assert sha256 == digest(canonical)
    return Outcome(canonical, sha256)


def _carrier(vector: Vector) -> Outcome:
    schema = parse_schema(_named_schema(vector))
    if vector.has_input("carrier_line_hex"):
        line = bytes.fromhex(vector.input("carrier_line_hex"))
    else:
        line = vector.input("carrier_line").encode()
    record = parse_carrier_line(schema, line)
    canonical = canonical_json(record_object(schema, record))
    return Outcome(canonical, record_sha256(schema, record))


def _carrier_file(vector: Vector) -> Outcome:
    schema = parse_schema(_named_schema(vector))
    records = parse_carrier_file(schema, vector.input("carrier_file_text").encode())
    hashes = [(r["_id"], record_sha256(schema, r)) for r in records]
    licenses = [(r["_id"], r["_license"]) for r in records]
    result: dict[str, JsonValue] = {
        "records": len(records),
        "root_sha256": data_root(hashes),
        "license_root_sha256": license_root(licenses),
    }
    return _hashed(canonical_json(result))


def _exit_codes(vector: Vector) -> Outcome:
    origins = [Origin(origin) for origin in vector.input("origins")]
    result: dict[str, JsonValue] = {
        code: {
            origin.value: exit_code(CONDITIONS[code]("x"), origin) for origin in origins
        }
        for code in vector.input("conditions")
    }
    assert set(vector.input("conditions")) == CONDITIONS.keys()
    return _hashed(canonical_json(result))


def _final_hash_input(leaves: list[bytes]) -> bytes:
    if not leaves:
        return b""
    if len(leaves) == 1:
        return b"\x00" + leaves[0]
    split = 1 << ((len(leaves) - 1).bit_length() - 1)
    return b"\x01" + merkle_tree_hash(leaves[:split]) + merkle_tree_hash(leaves[split:])


def _check_tree(vector: Vector, leaves: list[bytes]) -> None:
    hashes = [merkle_tree_hash([leaf]).hex() for leaf in leaves]
    assert hashes == vector["leaf_hashes_hex"]
    for subtree in vector["subtrees"]:
        start, end = subtree["leaves"]
        assert merkle_tree_hash(leaves[start:end]).hex() == subtree["sha256_hex"]


def _merkle(vector: Vector) -> Outcome:
    leaves = [bytes.fromhex(leaf) for leaf in vector.input("leaves_hex")]
    texts = [None if leaf is None else leaf.encode() for leaf in vector["leaf_data"]]
    hexes = vector["leaf_data_hex"] if vector.has("leaf_data_hex") else None
    for index, leaf in enumerate(leaves):
        assert texts[index] in {None, leaf}
        assert hexes is None or hexes[index] == leaf.hex()
    _check_tree(vector, leaves)
    root = merkle_tree_hash(leaves)
    assert root.hex() == vector["published_root_hex"]
    return Outcome(_final_hash_input(leaves), "sha256:" + root.hex())


def _index(vector: Vector) -> Outcome:
    rows = vector.input("index_rows")
    licensed = any("_license" in row for row in rows) or vector["section"] == "6.4"
    column = "_license" if licensed else "_record_sha256"
    pairs = [(row["_id"], row[column]) for row in rows]
    if vector.has_input("file_bytes_hex"):
        files = vector.input("file_bytes_hex")
        for record in vector.input("records"):
            data = bytes.fromhex(files[record["entry"].removeprefix("pdb:")])
            assert content_sha256([data]) == record["content_sha256"]
    if vector.has_input("records"):
        schema = parse_schema(_named_schema(vector))
        computed = [
            (
                record["_id"],
                record_sha256(schema, carrier_record(schema.description, record)),
            )
            for record in vector.input("records")
        ]
        assert computed == pairs
    root = license_root(pairs) if licensed else data_root(pairs)
    leaves = [canonical_json(list(pair)) for pair in sorted(pairs)]
    assert [leaf.decode() for leaf in leaves] == vector["leaf_data"]
    if vector.has("leaf_order"):
        assert [record_id for record_id, _ in sorted(pairs)] == vector["leaf_order"]
    for wrong in (
        vector["wrong_answers"].values() if vector.has("wrong_answers") else ()
    ):
        if len(wrong) == len(root) - len("sha256:"):
            assert root != "sha256:" + wrong
    _check_tree(vector, leaves)
    return Outcome(_final_hash_input(leaves), root)


def _index_check(vector: Vector) -> Outcome:
    # A stored index, read once and in order, against its lock.
    columns = ("_id", "_record_sha256", "_license")
    rows = []
    for row in vector.input("stored_index"):
        assert set(row) == set(columns)
        rows.append(tuple(row[column] for column in columns))
    lock = IndexSummary(**vector.input("lock_record_set"))
    found = check_index(rows, lock)
    assert found == lock
    result: dict[str, JsonValue] = {
        "records": found.records,
        "root_sha256": found.root_sha256,
        "license_root_sha256": found.license_root_sha256,
    }
    return _hashed(canonical_json(result))


def _snapshot_summary(summary: dict[str, Any]) -> SnapshotSummary:
    record_sets = {}
    for entry in summary["record_sets"]:
        members = {name: value for name, value in entry.items() if name != "name"}
        record_sets[entry["name"]] = RecordSetSummary(**members)
    return SnapshotSummary(
        snapshot_id=summary["snapshot_id"],
        licensing_id=summary["licensing_id"],
        record_sets=record_sets,
    )


def _pair(vector: Vector) -> Outcome:
    # A diff of two summaries checks that one ID means
    # one content. Every vector of this kind is rejected, so it has no result.
    old, new = (_snapshot_summary(summary) for summary in vector.input("summaries"))
    diff_snapshots(old, new)
    pytest.fail(f"{vector.id}: the diff accepted the pair")


def _record_set(vector: Vector) -> Outcome:
    members = {
        name: vector.input(name)
        for name in ("root_sha256", "schema_sha256", "license_root_sha256")
    }
    sha256 = record_set_digest(**members)
    return Outcome(canonical_json(members), sha256)


def _sequence(vector: Vector) -> Outcome:
    sequence = vector.input("sequence")
    if vector.has_input("code_points"):
        assert string_from_code_points(vector.input("code_points")) == sequence
    if vector.has_input("molecule_type"):
        key = sequence_join_key(
            vector.input("molecule_type"), sequence_sha256(sequence)
        )
        assert list(key) == vector["join_key"]
    return Outcome(canonical_sequence(sequence), sequence_sha256(sequence))


def _chunkings(data: bytes) -> list[list[bytes]]:
    # The digest must not depend on where the chunks split.
    sevens = [data[start : start + 7] for start in range(0, len(data), 7)]
    with_empties = [chunk for piece in sevens for chunk in (piece, b"")]
    return [[data], [bytes([byte]) for byte in data], with_empties]


def _artifact(vector: Vector) -> Outcome:
    data = bytes.fromhex(vector.input("raw_bytes_hex"))
    if vector.has("raw_sha256"):
        assert raw_sha256([data]) == vector["raw_sha256"]
    results = {content_sha256(iter(chunks)) for chunks in _chunkings(data)}
    assert len(results) == 1
    (sha256,) = results
    if vector.has("wrong_answers"):
        assert "sha256:" + vector["wrong_answers"]["first_member_only"] != sha256
    return Outcome(None, sha256)


def _changed_lock(vector: Vector) -> dict[str, Any]:
    lock = copy.deepcopy(BY_ID[vector.input("base_vector")]["input"]["lock"])
    for change in vector.input("changes"):
        *parents, last = change["path"]
        target = lock
        for step in parents:
            target = target[step]
        target[last] = change["new_value"]
    return lock


def _check_computed_from(vector: Vector, lock: dict[str, Any]) -> None:
    # The lock example's digests are the outputs of other vectors.
    sources = vector["computed_from"]
    sets = {entry["name"]: entry for entry in lock["content"]["record_sets"]}
    licensing = {entry["name"]: entry for entry in lock["licensing"]["record_sets"]}
    for name, (schema, root, licenses, *_) in (
        (name, ids) for name, ids in sources.items() if name in sets
    ):
        assert sets[name]["schema_sha256"] == BY_ID[schema]["sha256"]
        assert sets[name]["root_sha256"] == BY_ID[root]["sha256"]
        assert licensing[name]["license_root_sha256"] == BY_ID[licenses]["sha256"]
    accounting = json.loads(BY_ID[sources["select.missing of rcsb"]]["canonical_bytes"])
    (rcsb,) = [
        source for source in lock["content"]["sources"] if source["id"] == "rcsb"
    ]
    assert rcsb["select"]["missing"] == accounting["missing"]
    (artifact,) = lock["content"]["artifacts"]
    assert artifact["content_sha256"] == BY_ID[sources["artifact"]]["sha256"]
    verdict = canonical_json(lock["licensing"]["verdict"])
    assert verdict.decode() == BY_ID[sources["verdict"]]["canonical_bytes"]


def _lock(vector: Vector) -> Outcome:
    if vector.has_input("licensing"):
        licensing = vector.input("licensing")
        if vector.has("snapshot_id"):
            base = BY_ID["lock-snapshot-id"]["input"]["lock"]
            assert snapshot_id(base["content"]) == vector["snapshot_id"]
        return Outcome(canonical_json(licensing), licensing_id(licensing))
    if vector.has_input("lock"):
        lock = vector.input("lock")
    elif vector.has_input("lock_file_text"):
        lock = json.loads(vector.input("lock_file_text"))
    else:
        lock = _changed_lock(vector)
    if vector.has("computed_from"):
        _check_computed_from(vector, lock)
    if vector.has("licensing_id"):
        assert licensing_id(lock["licensing"]) == vector["licensing_id"]
    if vector["section"] == "10.1":
        assert lock["snapshot_id"] == snapshot_id(lock["content"])
        assert lock["licensing_id"] == licensing_id(lock["licensing"])
    content = lock["content"]
    return Outcome(canonical_json(content, integers_only=True), snapshot_id(content))


HANDLERS: tuple[tuple[str, Callable[[Vector], Outcome]], ...] = (
    ("type", _value),
    ("date", _date),
    ("json", _json),
    ("json_text", _json),
    ("object_with_key_code_points", _json),
    ("arrow_type", _arrow_type),
    ("conditions", _exit_codes),
    ("body_bytes_hex", _json),
    ("schema", _schema),
    ("carrier_line", _carrier),
    ("carrier_line_hex", _carrier),
    ("carrier_file_text", _carrier_file),
    ("index_rows", _index),
    ("stored_index", _index_check),
    ("summaries", _pair),
    ("schema_vector", _record),
    ("leaves_hex", _merkle),
    ("root_sha256", _record_set),
    ("sequence", _sequence),
    ("raw_bytes_hex", _artifact),
    ("lock", _lock),
    ("lock_file_text", _lock),
    ("licensing", _lock),
    ("base_vector", _lock),
)
"""Each handler, keyed by an input member that only its vectors have."""


def _handler(vector: Vector) -> Callable[[Vector], Outcome]:
    for key, handler in HANDLERS:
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
        expected = _expected_bytes(vector)
        assert digest(expected) == vector["sha256"]
        if outcome.canonical is not None:
            assert outcome.canonical == expected
        assert outcome.sha256 == vector["sha256"]
        if vector.has("same_as"):
            assert BY_ID[vector["same_as"]]["sha256"] == outcome.sha256
        if vector.has("differs_from"):
            assert BY_ID[vector["differs_from"]]["sha256"] != outcome.sha256
    assert vector.unread() == []


def test_typed_inputs_read_as_the_file_states() -> None:
    """The helpers that read typed inputs follow the file's conventions."""
    assert float_from_hex("3ff0000000000000") == 1.0
    assert typed_input({"ieee754_hex": "4000000000000000"}) == 2.0
    assert typed_input({"other": 1}) == {"other": 1}
