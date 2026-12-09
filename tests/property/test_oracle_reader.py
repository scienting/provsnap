# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier read a lockfile alike.

Covers "Strict Reading" in the lock specification (`docs/spec/lock-v1.md`).
Every reading vector, `read-*`, is read by both strict readers on every run of
the tests, and both must give it the condition that it names. So their
agreement on that corpus of malformed and ambiguous locks never rests on the
few byte faults that random draws reach. Every whole lock of the known-answer
vectors, accepted or rejected, is also written out in a random layout and read
by both strict readers. Each is read as it is or
with one fault: a change to its parsed value, after which its IDs are recomputed
or not, or a change to its bytes. "Strict Reading" in the lock specification
fixes the order of the six steps and the condition of each, so both readers must
accept the same files and reject every other one with the same condition.

Locks of a `pubchem` selection are also drawn whole, by the `pubchem` rules of
"Options of the Built-in Sources" and the rules of "`select`" in the lock
specification, as ADR 0058 records them. They hold any mix of the three parts,
heading entries with their restrictions, and the registry of a label. They hold
linked compounds, assays with their pins and source filter, each part's
`missing` list, and a window. Each is read as it is, or with one fault against
one of those rules, which gets examples of its own.
"""

import contextlib
import copy
import json
from collections.abc import Callable, Iterator, Mapping
from typing import cast

import pytest
from hypothesis import event, given
from hypothesis import strategies as st
from lock_v1_vectors import load_vectors
from property.differential import (
    ACCEPTED,
    AID_POOL,
    ANNOTATION_SETS,
    BIOACTIVITY_SETS,
    CID_POOL,
    LINKED_POOL,
    agree,
    heading_entries,
    oracle,
    product,
    source_filters,
    utf8_sorted,
)

from oracle.lockv1 import CODES, LockV1Error, licensing_id, snapshot_id
from oracle.lockv1 import read_lock as oracle_read_lock
from provsnap._core.reader import read_lock

type Json = object
type Path = tuple[str | int, ...]

LOCK_CODES = frozenset(code for code in CODES if code.startswith("lock.")) | {ACCEPTED}
"""Every outcome of reading a lockfile."""


def _ids_member(member: str) -> str:
    return "snapshot_id" if member == "content" else "licensing_id"


def recompute_ids(lock: dict[str, Json]) -> None:
    """Set both IDs of a lock to the digests of its value, where they exist.

    Args:
        lock: The lock, which is changed in place.
    """
    for member, digest in (("content", snapshot_id), ("licensing", licensing_id)):
        if isinstance(lock.get(member), dict):
            with contextlib.suppress(LockV1Error):
                lock[_ids_member(member)] = digest(lock[member])


def _parent(value: Json, path: Path) -> Json:
    for step in path[:-1]:
        value = cast("dict[str | int, Json]", value)[step]
    return value


def apply_change(lock: dict[str, Json], change: dict[str, Json]) -> None:
    """Apply one change of a vector's `changes`, as the vector file describes it.

    Args:
        lock: The lock, which is changed in place.
        change: `{path, new_value}`, `{swap: [path, path]}`, or
            `{remove: path}`.
    """
    if "swap" in change:
        first, second = (
            tuple(path) for path in cast("list[list[str | int]]", change["swap"])
        )
        a, b = (
            cast("dict[str | int, Json]", _parent(lock, first)),
            cast("dict[str | int, Json]", _parent(lock, second)),
        )
        a[first[-1]], b[second[-1]] = b[second[-1]], a[first[-1]]
    elif "remove" in change:
        path = tuple(cast("list[str | int]", change["remove"]))
        del cast("dict[str | int, Json]", _parent(lock, path))[path[-1]]
    else:
        path = tuple(cast("list[str | int]", change["path"]))
        parent = _parent(lock, path)
        if isinstance(parent, list) and path[-1] == len(parent):
            parent.append(change["new_value"])
        else:
            cast("dict[str | int, Json]", parent)[path[-1]] = change["new_value"]


def vector_locks() -> list[tuple[str, dict[str, Json], str]]:
    """Gather every whole lock of the known-answer vectors.

    Returns:
        Each vector's ID, its lock as a parsed value, and the vector's
        outcome: `ACCEPTED` or its error condition.
    """
    vectors = {vector["id"]: vector for vector in load_vectors()}
    found: list[tuple[str, dict[str, Json], str]] = []
    for vector_id, vector in sorted(vectors.items()):
        given_input = vector["input"]
        if (
            isinstance(given_input.get("lock"), dict)
            and "content" in given_input["lock"]
        ):
            lock = cast("dict[str, Json]", copy.deepcopy(given_input["lock"]))
        elif "base_vector" in given_input and "changes" in given_input:
            base = vectors[given_input["base_vector"]]["input"]["lock"]
            lock = cast("dict[str, Json]", copy.deepcopy(base))
            for change in given_input["changes"]:
                apply_change(lock, change)
            recompute_ids(lock)
        else:
            continue
        found.append((str(vector_id), lock, str(vector.get("error") or ACCEPTED)))
    return found


VECTOR_LOCKS = vector_locks()
ACCEPTED_LOCKS = [entry for entry in VECTOR_LOCKS if entry[2] == ACCEPTED]

_POOL: tuple[Json, ...] = (
    None,
    True,
    False,
    0,
    1,
    2**53 - 1,
    "",
    "x",
    "a b",
    "sha256:" + "0" * 64,
    "SHA256:" + "0" * 64,
    "2021-01-01",
    "2021-02-30",
    "rcsb",
    "pdb_00001abc",
    [],
    {},
    ["a"],
    ["b", "a"],
    [1],
    [{}],
    [None],
    [[]],
    {"x": 1},
    "\xe9",
    "\ufeff",
    "date.public",
    "as_of",
    "listed",
    "observed",
    "exact",
)
"""Values that a change puts in place of another."""


def nodes(value: Json, path: Path = ()) -> Iterator[tuple[Path, Json]]:
    """List every value inside a JSON value, with its path.

    Args:
        value: The value.
        path: The path of `value` itself.

    Yields:
        Each path, and the value there.
    """
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            yield from nodes(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from nodes(item, (*path, index))


def _perturbed(draw: st.DrawFn, text: str) -> str:
    choices = (
        text.upper(),
        text + " ",
        "",
        text + text,
        text + "\xe9",
        text[:-1],
        text[::-1],
        text + "\n",
        text.replace("_", "-"),
        "_" + text,
        text + "0",
        text.replace("sha256:", ""),
        text + "\x7f",
        text + ".x",
    )
    return draw(st.sampled_from(choices))


@st.composite
def changed_values(draw: st.DrawFn, lock: dict[str, Json]) -> dict[str, Json]:
    """Change one value of a lock: a member, a scalar, or an array.

    Args:
        draw: Hypothesis's draw function.
        lock: The lock, which is not changed.

    Returns:
        A changed copy.
    """
    changed = copy.deepcopy(lock)
    places = [(path, value) for path, value in nodes(changed) if path]
    path, value = draw(st.sampled_from(places))
    parent = cast("dict[str | int, Json]", _parent(changed, path))
    kind = draw(st.sampled_from(("replace", "delete", "add", "scalar", "array")))
    if kind == "delete" and not isinstance(parent, list):
        del parent[path[-1]]
    elif kind == "add" and isinstance(value, dict):
        key = draw(
            st.sampled_from(
                ("x", "", " ", "\xe9", "name", "id", "kind", "Name", "_id", "\x7f")
            )
        )
        value.setdefault(key, draw(st.sampled_from(_POOL)))
    elif kind == "scalar" and isinstance(value, str):
        parent[path[-1]] = _perturbed(draw, value)
    elif kind == "scalar" and type(value) is int:
        parent[path[-1]] = draw(
            st.sampled_from((value + 1, max(value - 1, 0), 0, 2**53 - 1))
        )
    elif kind == "scalar" and type(value) is bool:
        parent[path[-1]] = not value
    elif kind == "array" and isinstance(value, list) and value:
        operation = draw(st.sampled_from(("reverse", "duplicate", "remove", "clear")))
        if operation == "reverse":
            value.reverse()
        elif operation == "duplicate":
            value.insert(0, copy.deepcopy(value[0]))
        elif operation == "remove":
            value.pop(draw(st.integers(0, len(value) - 1)))
        else:
            value.clear()
    else:
        parent[path[-1]] = copy.deepcopy(draw(st.sampled_from(_POOL)))
    return changed


def write_lock(draw: st.DrawFn, lock: Json) -> bytes:
    """Write a lock as JSON text, in a random layout.

    Args:
        draw: Hypothesis's draw function.
        lock: The lock.

    Returns:
        The file's bytes. Member order, indentation, and escapes vary; none
        of them changes an ID, because the IDs are computed over parsed values.
    """
    ordered = _reordered(lock, reverse=draw(st.booleans()))
    indent = draw(st.sampled_from((None, 0, 2, "\t")))
    text = json.dumps(ordered, indent=indent, ensure_ascii=draw(st.booleans()))
    return (text + draw(st.sampled_from(("", "\n", " \r\n")))).encode()


def _reordered(value: Json, *, reverse: bool) -> Json:
    if isinstance(value, dict):
        keys = sorted(value, reverse=reverse)
        return {key: _reordered(value[key], reverse=reverse) for key in keys}
    if isinstance(value, list):
        return [_reordered(item, reverse=reverse) for item in value]
    return value


BYTE_FAULTS: dict[str, tuple[str, str]] = {
    "byte-order mark": ("\ufeff{}", "lock.invalid_encoding"),
    "not UTF-8": ("{}\xff", "lock.invalid_encoding"),
    "UTF-16 with its mark": ("\ufeff{}", "lock.invalid_encoding"),
    "UTF-16 without a mark": ("{}", "lock.invalid_json"),
    "repeated key": ('{"lock_version": 1, "lock_version": 1, }', "lock.invalid_json"),
    "repeated key deep": ('[[[{"a": [{"b": 1, "b": 1}]}]]]', "lock.invalid_json"),
    "NaN": ("NaN", "lock.invalid_json"),
    "Infinity": ("Infinity", "lock.invalid_json"),
    "-Infinity": ("-Infinity", "lock.invalid_json"),
    "fraction": ("1.0", "lock.invalid_json"),
    "negative": ("-1", "lock.invalid_json"),
    "below the range": ("-9007199254740992", "lock.invalid_json"),
    "exponent": ("1e0", "lock.invalid_json"),
    "exponent beyond binary64": ("1e400", "lock.invalid_json"),
    "too large": ("9007199254740992", "lock.invalid_json"),
    "5,000 digits": ("1" + "0" * 4999, "lock.invalid_json"),
    "surrogate": ('"\\ud800"', "lock.invalid_json"),
    "too deep": ("[" * 33 + "]" * 33, "lock.invalid_json"),
    "far too deep": ("[" * 100_000 + "]" * 100_000, "lock.invalid_json"),
    "trailing text": ("{} x", "lock.invalid_json"),
}
"""Faults of a lockfile's bytes, before any member is read: in its encoding or
its JSON text, each with its condition. The text shows the fault's kind."""


@st.composite
def byte_faults(draw: st.DrawFn, lock: dict[str, Json]) -> tuple[bytes, str]:
    """Plant one fault in a lockfile's bytes.

    Args:
        draw: Hypothesis's draw function.
        lock: An accepted lock.

    Returns:
        The file, and the condition of the step that fails.
    """
    kind = draw(st.sampled_from(sorted(BYTE_FAULTS)))
    _, code = BYTE_FAULTS[kind]
    data = write_lock(draw, lock)
    if kind == "byte-order mark":
        return b"\xef\xbb\xbf" + data, code
    if kind == "not UTF-8":
        at = data.index(b'"', data.index(b"created_at")) + 1
        return data[:at] + draw(
            st.sampled_from((b"\xff", b"\xc0\xaf", b"\xed\xa0\x80"))
        ) + data[at:], code
    if kind == "repeated key":
        return data.replace(b"{", b'{"lock_version": 1, ', 1), code
    if kind.startswith("UTF-16"):
        # The lock in ASCII, so that each of its characters is one code unit
        # whose high byte is zero, as in the vectors of the corpus.
        text = json.dumps(lock)
        mark = "\ufeff" if kind == "UTF-16 with its mark" else ""
        encoding = draw(st.sampled_from(("utf-16-le", "utf-16-be")))
        return (mark + text).encode(encoding), code
    if kind == "trailing text":
        return data + draw(st.sampled_from((b" x", b"{}", b"// comment", b"1"))), code
    # A value of context, which neither ID covers, becomes the faulty token.
    token = BYTE_FAULTS[kind][0]
    changed = copy.deepcopy(lock)
    cast("dict[str, Json]", changed["context"])["created_at"] = "@@@"
    return write_lock(draw, changed).replace(b'"@@@"', token.encode()), code


@st.composite
def lock_files(draw: st.DrawFn) -> tuple[str, bytes, str | frozenset[str]]:
    """Draw a lockfile from the vectors, with at most one fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The vector it came from, the file, and its outcome.
    """
    vector_id, lock, code = draw(st.sampled_from(VECTOR_LOCKS))
    kind = draw(
        st.sampled_from(
            ("as it is", "value", "value, IDs kept", "bytes", "version", "IDs")
        )
    )
    if kind == "as it is":
        return vector_id, write_lock(draw, lock), code
    if kind in {"value", "value, IDs kept"}:
        changed = draw(changed_values(lock))
        if kind == "value":
            recompute_ids(changed)
        return vector_id, write_lock(draw, changed), LOCK_CODES
    if code != ACCEPTED:
        return vector_id, write_lock(draw, lock), code
    if kind == "bytes":
        return vector_id, *draw(byte_faults(lock))
    if kind == "version":
        version = draw(st.sampled_from((2, 0, 2**53 - 1, "1", None, True)))
        expected = (
            "lock.unsupported_version"
            if type(version) is int
            else "lock.invalid_structure"
        )
        return vector_id, write_lock(draw, {**lock, "lock_version": version}), expected
    member = draw(st.sampled_from(("snapshot_id", "licensing_id")))
    value = draw(st.sampled_from(("sha256:" + "0" * 64, "", 1, None)))
    return (
        vector_id,
        write_lock(draw, {**lock, member: value}),
        f"lock.{member}_mismatch",
    )


def product_ids(data: bytes) -> tuple[str, str]:
    """Read a lock through provsnap.

    Args:
        data: The lockfile.

    Returns:
        Its two IDs.
    """
    lock = read_lock(data)
    return lock.snapshot_id, lock.licensing_id


def oracle_ids(data: bytes) -> tuple[str, str]:
    """Read a lock through the verifier.

    Args:
        data: The lockfile.

    Returns:
        Its two IDs.
    """
    lock = oracle_read_lock(data)
    return str(lock["snapshot_id"]), str(lock["licensing_id"])


def reading_vector_file(vector: Mapping[str, Json]) -> bytes:
    """Build the lockfile of a reading vector from its input, as the file says.

    Args:
        vector: A reading vector.

    Returns:
        The bytes of the file.
    """
    given_input = cast("dict[str, Json]", vector["input"])
    if "lock_file_repeat" in given_input:
        repeat = cast("dict[str, Json]", given_input["lock_file_repeat"])
        return bytes.fromhex(str(repeat["byte_hex"])) * cast("int", repeat["count"])
    if "lock_file_parts" in given_input:
        parts = cast("list[dict[str, Json]]", given_input["lock_file_parts"])
        return b"".join(
            str(part["text"]).encode("ascii") * cast("int", part["count"])
            for part in parts
        )
    if "lock_file_hex" in given_input:
        return bytes.fromhex(str(given_input["lock_file_hex"]))
    if "lock_file_text" in given_input:
        return str(given_input["lock_file_text"]).encode()
    if "lock" in given_input:
        return json.dumps(given_input["lock"]).encode()
    assert "recomputed" in str(given_input["note"])
    base = cast("dict[str, Json]", VECTORS[str(given_input["base_vector"])]["input"])
    lock = cast("dict[str, Json]", copy.deepcopy(base["lock"]))
    for change in cast("list[dict[str, Json]]", given_input["changes"]):
        apply_change(lock, change)
    recompute_ids(lock)
    return json.dumps(lock).encode()


VECTORS = {vector["id"]: vector for vector in load_vectors()}
READING_VECTORS = sorted(
    vector_id for vector_id in VECTORS if vector_id.startswith("read-")
)
"""The reading vectors: the corpus of malformed and ambiguous locks."""


def test_the_reading_vectors_are_those_of_strict_reading() -> None:
    """Every vector of "Strict Reading" is a reading vector, and the reverse."""
    strict = {key for key, vector in VECTORS.items() if vector["section"] == "13.1"}
    assert strict == set(READING_VECTORS)
    assert len(READING_VECTORS) == 172


@pytest.mark.parametrize("vector_id", READING_VECTORS)
def test_every_reading_vector_is_read_alike(vector_id: str) -> None:
    """Both readers give each reading vector the condition that it names."""
    vector = VECTORS[vector_id]
    data = reading_vector_file(vector)
    expected = str(vector.get("error") or ACCEPTED)
    ours, theirs = product(lambda: product_ids(data)), oracle(lambda: oracle_ids(data))
    assert ours == theirs, f"provsnap gives {ours}, the verifier {theirs}"
    assert ours.code == expected, f"both give {ours}, and lock-v1 gives {expected}"


@given(lock_files())
def test_lock_readers_agree(case: tuple[str, bytes, str | frozenset[str]]) -> None:
    """Both accept the same lockfiles and reject the rest alike."""
    vector_id, data, code = case
    found = agree(lambda: product_ids(data), lambda: oracle_ids(data), code)
    kind = "a random change" if code == LOCK_CODES else "a known outcome"
    event(f"{kind}: {found.code}")
    assert vector_id


PUBCHEM_BASE = next(
    lock for vector_id, lock, _ in VECTOR_LOCKS if vector_id == "lock-pubchem-parts"
)
"""The lock of `lock-pubchem-parts`, whose one source is `pubchem`: each lock
drawn below takes its other members, and replaces its selection."""

REGISTRY = {"version": "2026.11.0", "sha256": "sha256:" + "7b" * 32}
"""The registry of a label restriction."""

EMPTY_ROOT = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

TIERS = {
    "bioactivities": ("exact", "forward"),
    "bioactivity_summaries": ("dated", "forward"),
}
"""The tiers that a bioactivity record set may have beside `forward`, the tier of
every other `pubchem` record set here."""

type Select = dict[str, Json]


_LINKED_NEEDS = frozenset({"linked", "linked missing", "overlap", "named selected"})
_PART_NEEDS = {
    "headings": frozenset({"headings", "labels", "entries 2", *_LINKED_NEEDS}),
    "ids": frozenset({"ids", "compound headings", "overlap", "named selected"}),
    "assays": frozenset({"assays", "assay entries", "assay entries 2", "filter"}),
}
"""The needs that call for each part of a `pubchem` selection."""


@st.composite
def pubchem_selects(draw: st.DrawFn, needs: frozenset[str] = frozenset()) -> Select:
    """Draw the `select` object of a valid `pubchem` source.

    Args:
        draw: Hypothesis's draw function.
        needs: What the selection has; `no` and a name say what it lacks. A
            part is `headings`, `ids`, or `assays`. `linked` and `unlinked`
            say whether whole headings take linked compounds, and `linked
            missing` that one of them is missing. `labels`, `filter`, and
            `window` name what the selection holds. `compound headings` gives
            the named compounds heading entries, and `entries 2` gives whole
            headings two. `assay entries` and `assay entries 2` read one or
            two assays. `overlap` names a compound missing as named and as
            linked, and `named selected` a named compound selected beside
            linked ones.

    Returns:
        The selection, as a lock holds it: every list sorted, every rule of
        the `pubchem` rules of "Options of the Built-in Sources" in the lock
        specification kept.
    """
    parts = {
        part: bool(needs & wanted)
        or (f"no {part}" not in needs and draw(st.booleans()))
        for part, wanted in _PART_NEEDS.items()
    }
    if not any(parts.values()):
        allowed = [part for part in parts if f"no {part}" not in needs]
        parts[draw(st.sampled_from(allowed))] = True
    linked = parts["headings"] and (
        bool(needs & _LINKED_NEEDS)
        or ("unlinked" not in needs and "window" not in needs and draw(st.booleans()))
    )
    select: Select = {"ids": None, "missing": [], "window": None}
    options: dict[str, Json] = {"assays": None, "compounds": None, "headings": None}
    if parts["ids"]:
        select |= _named(draw, needs, linked=linked)
        options["compounds"] = _named_part(draw, needs)
    if parts["headings"]:
        entries = draw(heading_entries(min_size=2 if "entries 2" in needs else 1))
        options["headings"] = {
            "entries": entries,
            "linked_compounds": linked,
            "missing": _linked_missing(draw, needs, select) if linked else [],
        }
    if parts["assays"]:
        options["assays"] = _assays_part(draw, needs)
    options["registry"] = _labeled(draw, needs, options)
    select["options"] = options
    select["record_sets"] = _fed_record_sets(draw, options)
    return select


def _named(draw: st.DrawFn, needs: frozenset[str], *, linked: bool) -> Select:
    # The named compounds, their accounting, and perhaps a window.
    ids = utf8_sorted(draw(st.lists(st.sampled_from(CID_POOL), min_size=1)))
    window = None
    if (
        not linked
        and "no window" not in needs
        and ("window" in needs or draw(st.booleans()))
    ):
        window = {"since": "2019-01-01", "before": "2021-10-01"}
    reasons = (
        "removed",
        "not_found",
        *(("outside_window",) if window is not None else ()),
    )
    missing = {
        unit: draw(st.sampled_from(reasons)) for unit in ids if draw(st.booleans())
    }
    if "overlap" in needs:
        missing[ids[0]] = draw(st.sampled_from(("removed", "not_found")))
    if "named selected" in needs:
        missing.pop(ids[-1], None)
    outside = sum(reason == "outside_window" for reason in missing.values())
    imprecise = draw(st.integers(0, outside))
    excluded = {
        "imprecise": imprecise,
        "undated": draw(st.integers(0, outside - imprecise)),
    }
    return {
        "ids": ids,
        "missing": [
            {"id": unit, "reason": missing[unit]} for unit in ids if unit in missing
        ],
        "window": None
        if window is None
        else {"role": "date.public", **window, "closed": None, "excluded": excluded},
    }


def _named_part(draw: st.DrawFn, needs: frozenset[str]) -> Json:
    # `all_headings`, or heading entries of the named compounds, or neither.
    every = "compound headings" not in needs and draw(st.booleans())
    minimum = 1 if "compound headings" in needs else 0
    return {
        "all_headings": every,
        "headings": [] if every else draw(heading_entries(min_size=minimum)),
    }


def _linked_missing(
    draw: st.DrawFn, needs: frozenset[str], select: Select
) -> list[dict[str, str]]:
    # Linked compounds that are missing. One that is also named is missing as
    # named too, for the same reason.
    named = cast("list[str] | None", select["ids"]) or []
    reasons = {
        entry["id"]: entry["reason"]
        for entry in cast("list[dict[str, str]]", select["missing"])
    }
    missing: dict[str, str] = {}
    for unit in draw(st.lists(st.sampled_from(LINKED_POOL), max_size=3)):
        if unit not in named:
            missing[unit] = draw(st.sampled_from(("removed", "not_found")))
        elif reasons.get(unit) in {"removed", "not_found"}:
            missing[unit] = reasons[unit]
    if "linked missing" in needs:
        missing.setdefault("8000000", "not_found")
    if "overlap" in needs:
        missing[named[0]] = reasons[named[0]]
    return [{"id": unit, "reason": missing[unit]} for unit in utf8_sorted(missing)]


def _assays_part(draw: st.DrawFn, needs: frozenset[str]) -> Json:
    # Each requested assay read or missing, under a source filter or none.
    sources = draw(source_filters())
    if "no filter" in needs:
        sources = {"exclude": None, "include": None}
    elif "filter" in needs and sources == {"exclude": None, "include": None}:
        sources["exclude"] = ["ChEMBL"]
    filtered = sources != {"exclude": None, "include": None}
    reasons = ("removed", "not_found", *(("excluded_source",) if filtered else ()))
    aids = utf8_sorted(draw(st.lists(st.sampled_from(AID_POOL), min_size=1)))
    least = 2 if "assay entries 2" in needs else int("assay entries" in needs)
    read = aids[: max(least, draw(st.integers(0, len(aids))))]
    if len(read) < least:
        read = utf8_sorted([*read, *AID_POOL])[:least]
    entries = [
        {
            "aid": aid,
            "version": draw(st.integers(1, 3)),
            "revision": draw(st.integers(1, 3)),
        }
        for aid in utf8_sorted(read)
    ]
    missing = [
        {"id": aid, "reason": draw(st.sampled_from(reasons))}
        for aid in aids
        if aid not in read
    ]
    return {"entries": entries, "sources": sources, "missing": missing}


def _labeled(draw: st.DrawFn, needs: frozenset[str], options: dict[str, Json]) -> Json:
    # The registry, an object exactly when some heading entry has labels.
    entries = _entries(options)
    if "no labels" in needs:
        for entry in entries:
            entry["labels"] = None
    if "labels" in needs and entries and all(e["labels"] is None for e in entries):
        draw(st.sampled_from(entries))["labels"] = ["CC0-1.0"]
    return REGISTRY if any(e["labels"] is not None for e in entries) else None


def _entries(options: dict[str, Json]) -> list[dict[str, Json]]:
    whole = cast("dict[str, Json] | None", options["headings"])
    named = cast("dict[str, Json] | None", options["compounds"])
    return [
        *cast("list[dict[str, Json]]", whole["entries"] if whole is not None else []),
        *cast("list[dict[str, Json]]", named["headings"] if named is not None else []),
    ]


def _fed_record_sets(draw: st.DrawFn, options: dict[str, Json]) -> list[str]:
    # Record sets that the parts feed, each part one at least.
    def some(names: tuple[str, ...]) -> set[str]:
        return set(draw(st.lists(st.sampled_from(names), min_size=1, unique=True)))

    whole = cast("dict[str, Json] | None", options["headings"])
    named = cast("dict[str, Json] | None", options["compounds"])
    chosen: set[str] = set()
    if whole is not None:
        chosen |= some(ANNOTATION_SETS)
        if whole["linked_compounds"]:
            chosen.add("compounds")
    if named is not None:
        if named["all_headings"] or named["headings"]:
            chosen |= some(ANNOTATION_SETS)
            if draw(st.booleans()):
                chosen.add("compounds")
        else:
            chosen.add("compounds")
    if options["assays"] is not None:
        chosen |= some(BIOACTIVITY_SETS)
    return sorted(chosen)


def sync_record_sets(
    lock: dict[str, Json], tiers: Mapping[str, str] | None = None
) -> None:
    """Give a `pubchem` lock one empty record set for each record set it requests.

    Args:
        lock: The lock, which is changed in place.
        tiers: The tier of each record set by its short name; `forward` for any
            other, and the tier it has for one that the lock holds already.
    """
    content = cast("dict[str, Json]", lock["content"])
    held = {
        str(entry["name"]): entry
        for entry in cast("list[dict[str, Json]]", content["record_sets"])
    }
    base = cast("dict[str, Json]", PUBCHEM_BASE["content"])
    templates = {
        str(entry["name"]): entry
        for entry in cast("list[dict[str, Json]]", base["record_sets"])
    }
    (source,) = cast("list[dict[str, Json]]", content["sources"])
    shorts = cast("list[str]", cast("Select", source["select"])["record_sets"])
    entries = []
    for short in sorted(shorts, key=str.encode):
        name = f"pubchem.{short}"
        entry = copy.deepcopy(
            held.get(name) or templates.get(name) or templates["pubchem.compounds"]
        )
        entry["name"] = name
        if tiers is not None:
            entry["tier"] = tiers.get(short, "forward")
        entries.append(entry)
    content["record_sets"] = entries
    licensing = cast("dict[str, Json]", lock["licensing"])
    licensing["record_sets"] = [
        {"name": entry["name"], "license_root_sha256": EMPTY_ROOT, "licenses": {}}
        for entry in entries
    ]


type LockChange = Callable[[st.DrawFn, dict[str, Json]], None]
"""A fault planted in a `pubchem` lock, in place."""


def select_of(lock: dict[str, Json]) -> Select:
    """Find the selection of a lock's one `pubchem` source.

    Args:
        lock: The lock.

    Returns:
        Its `select` object, which a change may change in place.
    """
    (source,) = cast(
        "list[dict[str, Json]]", cast("Select", lock["content"])["sources"]
    )
    return cast("Select", source["select"])


def options_of(lock: dict[str, Json]) -> dict[str, Json]:
    """Find the options of a lock's one `pubchem` source.

    Args:
        lock: The lock.

    Returns:
        Its `options` object.
    """
    return cast("dict[str, Json]", select_of(lock)["options"])


def _part(lock: dict[str, Json], part: str) -> dict[str, Json]:
    return cast("dict[str, Json]", options_of(lock)[part])


def _items(value: Json) -> list[dict[str, Json]]:
    return cast("list[dict[str, Json]]", value)


def _record_sets(change: Callable[[list[str]], list[str]]) -> LockChange:
    # A change to the record sets that the selection requests, with one
    # entry for each of them.
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        select = select_of(lock)
        select["record_sets"] = sorted(
            change(cast("list[str]", select["record_sets"])), key=str.encode
        )
        sync_record_sets(lock)

    return apply


def _entry_fault(change: Callable[[st.DrawFn, dict[str, Json]], None]) -> LockChange:
    # A change to one heading entry, of either list.
    def apply(draw: st.DrawFn, lock: dict[str, Json]) -> None:
        change(draw, draw(st.sampled_from(_entries(options_of(lock)))))

    return apply


def _entry_member(member: str, choices: tuple[Json, ...]) -> LockChange:
    def change(draw: st.DrawFn, entry: dict[str, Json]) -> None:
        entry[member] = copy.deepcopy(draw(st.sampled_from(choices)))

    return _entry_fault(change)


def _labelled(choices: tuple[str, ...]) -> LockChange:
    # A label that breaks a rule, with the registry that labels need.
    def change(draw: st.DrawFn, entry: dict[str, Json]) -> None:
        entry["labels"] = [draw(st.sampled_from(choices))]

    entry_change = _entry_fault(change)

    def apply(draw: st.DrawFn, lock: dict[str, Json]) -> None:
        entry_change(draw, lock)
        options_of(lock)["registry"] = REGISTRY

    return apply


def _options_member(member: str, choices: tuple[Json, ...]) -> LockChange:
    def apply(draw: st.DrawFn, lock: dict[str, Json]) -> None:
        options_of(lock)[member] = copy.deepcopy(draw(st.sampled_from(choices)))

    return apply


def _part_member(part: str, member: str, choices: tuple[Json, ...]) -> LockChange:
    def apply(draw: st.DrawFn, lock: dict[str, Json]) -> None:
        _part(lock, part)[member] = copy.deepcopy(draw(st.sampled_from(choices)))

    return apply


def _draft_9_options(_: st.DrawFn, lock: dict[str, Json]) -> None:
    headings = [entry["heading"] for entry in _entries(options_of(lock))]
    select_of(lock)["options"] = {"headings": headings or ["Toxicity"]}


def _member_absent(draw: st.DrawFn, lock: dict[str, Json]) -> None:
    options = options_of(lock)
    parts = [options[part] for part in ("assays", "compounds", "headings")]
    places = [options, *_entries(options), *(p for p in parts if p is not None)]
    place = cast("dict[str, Json]", draw(st.sampled_from(places)))
    del place[draw(st.sampled_from(sorted(place)))]


def _first_entry_heading(_: st.DrawFn, lock: dict[str, Json]) -> None:
    # The empty heading sorts first, so that the list stays sorted.
    _items(_part(lock, "headings")["entries"])[0]["heading"] = ""


def _whole_entries(change: Callable[[list[Json]], list[Json]]) -> LockChange:
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        part = _part(lock, "headings")
        part["entries"] = change(cast("list[Json]", part["entries"]))

    return apply


def _heading_twice(entries: list[Json]) -> list[Json]:
    return [entries[0], copy.deepcopy(entries[0]), *entries[1:]]


def _as_strings(entries: list[Json]) -> list[Json]:
    return [cast("dict[str, Json]", entry)["heading"] for entry in entries]


def _assay_entries(change: Callable[[list[dict[str, Json]]], None]) -> LockChange:
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        change(_items(_part(lock, "assays")["entries"]))

    return apply


def _set_first(member: str, value: Json) -> Callable[[list[dict[str, Json]]], None]:
    def change(entries: list[dict[str, Json]]) -> None:
        entries[0][member] = value

    return change


def _noncanonical_aid(entries: list[dict[str, Json]]) -> None:
    # A leading zero sorts first, so that the list stays sorted.
    entries[0]["aid"] = "0" + str(entries[0]["aid"])


def _aid_above_range(entries: list[dict[str, Json]]) -> None:
    # Above every AID of the pool, so that the list stays sorted.
    entries[-1]["aid"] = "9999999999999999"


def _missing_added(
    part: str, entry: Callable[[dict[str, Json], Select], dict[str, str]]
) -> LockChange:
    # One more ID in the `missing` list of a part, in its sorted place.
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        holder = select_of(lock) if part == "select" else _part(lock, part)
        missing = [*_items(holder["missing"]), entry(holder, select_of(lock))]
        holder["missing"] = sorted(missing, key=lambda m: str(m["id"]).encode())

    return apply


def _read_and_missing(assays: dict[str, Json], _: Select) -> dict[str, str]:
    return {"id": str(_items(assays["entries"])[0]["aid"]), "reason": "not_found"}


def _excluded_without_filter(_: dict[str, Json], __: Select) -> dict[str, str]:
    return {"id": "77777", "reason": "excluded_source"}


def _excluded_depositor(_: dict[str, Json], __: Select) -> dict[str, str]:
    return {"id": "77777", "reason": "excluded_depositor"}


def _selected_named(_: dict[str, Json], select: Select) -> dict[str, str]:
    # A named compound that is selected, as a missing linked compound.
    return {"id": cast("list[str]", select["ids"])[-1], "reason": "not_found"}


def _without_ids(_: Select, __: Select) -> dict[str, str]:
    return {"id": "10", "reason": "not_found"}


def _excluded_named(draw: st.DrawFn, lock: dict[str, Json]) -> None:
    # The reason of an assay, for a named compound that only `select.missing`
    # holds, and that the window's counts do not need.
    select = select_of(lock)
    headings = cast("dict[str, Json] | None", options_of(lock)["headings"])
    linked = {
        m["id"] for m in _items(headings["missing"] if headings is not None else [])
    }
    missing = {str(m["id"]): m for m in _items(select["missing"])}
    free = [
        unit
        for unit in cast("list[str]", select["ids"])
        if unit not in linked
        and (unit not in missing or missing[unit]["reason"] != "outside_window")
    ]
    unit = draw(st.sampled_from(free))
    missing[unit] = {"id": unit, "reason": "excluded_source"}
    select["missing"] = [missing[key] for key in utf8_sorted(missing)]


def _linked_reason(
    reason: Callable[[str], str], unit: Callable[[Select], str]
) -> LockChange:
    # A new reason for one missing linked compound.
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        chosen = unit(select_of(lock))
        for entry in _items(_part(lock, "headings")["missing"]):
            if entry["id"] == chosen:
                entry["reason"] = reason(str(entry["reason"]))

    return apply


def _window(_: st.DrawFn, lock: dict[str, Json]) -> None:
    select_of(lock)["window"] = {
        "role": "date.public",
        "since": "2019-01-01",
        "before": None,
        "closed": None,
        "excluded": {"imprecise": 0, "undated": 0},
    }


def _ids_above_range(_: st.DrawFn, lock: dict[str, Json]) -> None:
    # The last named compound, above every compound of the pool, wherever it
    # stands, so that every list stays sorted.
    select = select_of(lock)
    ids = cast("list[str]", select["ids"])
    last, ids[-1] = ids[-1], "9999999999999999"
    headings = cast("dict[str, Json] | None", options_of(lock)["headings"])
    lists = [
        select["missing"],
        *([headings["missing"]] if headings is not None else []),
    ]
    for entry in (m for found in lists for m in _items(found)):
        if entry["id"] == last:
            entry["id"] = ids[-1]


def _tier(short: str, tier: str) -> LockChange:
    # A bioactivity record set at a tier that it may not have.
    def apply(_: st.DrawFn, lock: dict[str, Json]) -> None:
        select = select_of(lock)
        shorts = cast("list[str]", select["record_sets"])
        select["record_sets"] = utf8_sorted([*shorts, short])
        sync_record_sets(lock)
        for entry in _items(cast("dict[str, Json]", lock["content"])["record_sets"]):
            if entry["name"] == f"pubchem.{short}":
                entry["tier"] = tier

    return apply


def _listed_inputs(draw: st.DrawFn, lock: dict[str, Json]) -> None:
    # The deposited rows read from an artifact that the lock lists.
    _tier("bioactivities", "forward")(draw, lock)
    digest = "sha256:" + "5a" * 32
    content = cast("dict[str, Json]", lock["content"])
    content["artifacts"] = [
        {
            "source": "pubchem",
            "name": "aid_52_version_1.1.json",
            "content_sha256": digest,
        }
    ]
    for entry in _items(content["record_sets"]):
        if entry["name"] == "pubchem.bioactivities":
            entry["inputs"] = "listed"
            entry["derived_from"] = [{"kind": "artifact", "digest": digest}]


_BOTH_FILTERS = ({"exclude": ["ChEMBL"], "include": ["NCGC"]},)
_EMPTY_FILTERS = (
    {"exclude": [], "include": None},
    {"exclude": None, "include": []},
)
_BAD_REGISTRIES: tuple[Json, ...] = (
    {"version": "", "sha256": REGISTRY["sha256"]},
    {"version": REGISTRY["version"], "sha256": "sha256:XYZ"},
    {"version": REGISTRY["version"]},
    {**REGISTRY, "path": "registry.toml"},
    REGISTRY["version"],
)


def _no_assay_accounted(_: st.DrawFn, lock: dict[str, Json]) -> None:
    _part(lock, "assays").update(entries=[], missing=[])


def _other(reason: str) -> str:
    return "not_found" if reason == "removed" else "removed"


def _first_named(select: Select) -> str:
    return cast("list[str]", select["ids"])[0]


def _unnamed(_: Select) -> str:
    return "8000000"


READER_FAULTS: dict[str, tuple[str, LockChange]] = {
    "options of draft 9": ("", _draft_9_options),
    "member absent": ("", _member_absent),
    "unknown heading type": (
        "headings",
        _entry_member("heading_type", ("Substance", "compound", "", None)),
    ),
    "empty heading": ("headings", _first_entry_heading),
    "empty sources": ("headings", _entry_member("sources", _EMPTY_FILTERS)),
    "unsorted sources": (
        "headings",
        _entry_member(
            "sources",
            tuple(
                {"exclude": None, "include": names}
                for names in (
                    ["HSDB", "DrugBank"],
                    ["emoji \U0001f600", "emoji \uff21"],
                    ["DrugBank", "DrugBank"],
                )
            ),
        ),
    ),
    "empty source name": (
        "headings",
        _entry_member("sources", ({"exclude": [""], "include": None},)),
    ),
    "source filter of both lists": (
        "headings",
        _entry_member("sources", _BOTH_FILTERS),
    ),
    "sources of the first form": (
        "headings",
        _entry_member("sources", (None, ["DrugBank"], [], {"include": ["x"]})),
    ),
    "reserved label": (
        "headings",
        _labelled(("LicenseRef-provsnap-conflict", "licenseref-provsnap-UNVERIFIED")),
    ),
    "label that is not a license ID": ("headings", _labelled(("CC BY", "-MIT", ""))),
    "labels without registry": ("labels", _options_member("registry", (None,))),
    "registry without labels": ("no labels", _options_member("registry", (REGISTRY,))),
    "registry of another form": (
        "labels",
        _options_member("registry", _BAD_REGISTRIES),
    ),
    "unsorted heading entries": ("entries 2", _whole_entries(lambda e: e[::-1])),
    "heading twice": ("headings", _whole_entries(_heading_twice)),
    "no heading entries": ("headings, no labels", _whole_entries(lambda _: [])),
    "heading entries as strings": ("headings, no labels", _whole_entries(_as_strings)),
    "missing without linked compounds": (
        "linked missing, ids",
        _part_member("headings", "linked_compounds", (False,)),
    ),
    "linked compounds without compounds": (
        "linked, no ids",
        _record_sets(lambda shorts: [s for s in shorts if s != "compounds"]),
    ),
    "all_headings beside heading entries": (
        "ids, compound headings",
        _part_member("compounds", "all_headings", (True,)),
    ),
    "assay read and missing": (
        "assay entries",
        _missing_added("assays", _read_and_missing),
    ),
    "assay version zero": ("assay entries", _assay_entries(_set_first("version", 0))),
    "assay revision zero": (
        "assay entries",
        _assay_entries(_set_first("revision", 0)),
    ),
    "unsorted assays": ("assay entries 2", _assay_entries(list.reverse)),
    "noncanonical AID": ("assay entries", _assay_entries(_noncanonical_aid)),
    "AID above 2**53 - 1": ("assay entries", _assay_entries(_aid_above_range)),
    "assay source filter of both lists": (
        "assays",
        _part_member("assays", "sources", _BOTH_FILTERS),
    ),
    "empty assay source list": (
        "assays, no filter",
        _part_member("assays", "sources", _EMPTY_FILTERS),
    ),
    "assay sources of the first form": (
        "assays",
        _part_member("assays", "sources", (None, ["ChEMBL"])),
    ),
    "excluded_depositor, the reason of the first form": (
        "assays, filter",
        _missing_added("assays", _excluded_depositor),
    ),
    "excluded_source without a filter": (
        "assays, no filter",
        _missing_added("assays", _excluded_without_filter),
    ),
    "excluded_source in select.missing": (
        "ids, unlinked, no window",
        _excluded_named,
    ),
    "outside_window for a linked compound": (
        "linked missing",
        _linked_reason(lambda _: "outside_window", _unnamed),
    ),
    "assays neither read nor missing": ("assays", _no_assay_accounted),
    "window beside linked compounds": ("linked, ids", _window),
    "two reasons for one compound": (
        "overlap",
        _linked_reason(_other, _first_named),
    ),
    "named compound selected and missing as linked": (
        "named selected",
        _missing_added("headings", _selected_named),
    ),
    "window without named compounds": ("no ids, unlinked", _window),
    "select.missing without named compounds": (
        "no ids",
        _missing_added("select", _without_ids),
    ),
    "CID above 2**53 - 1": ("ids", _ids_above_range),
    "record set that no part feeds": (
        "no assays",
        _record_sets(lambda shorts: [*shorts, "bioactivity_summaries"]),
    ),
    "part that feeds no record set": (
        "assays, ids",
        _record_sets(lambda shorts: [s for s in shorts if s not in BIOACTIVITY_SETS]),
    ),
    "named-compound headings without annotation record sets": (
        "ids, compound headings, no headings",
        _record_sets(
            lambda shorts: utf8_sorted(
                [*(s for s in shorts if s not in ANNOTATION_SETS), "compounds"]
            )
        ),
    ),
    "unknown record set": ("", _record_sets(lambda shorts: [*shorts, "assays"])),
    "bioactivity summaries exact": ("assays", _tier("bioactivity_summaries", "exact")),
    "bioactivities dated": ("assays", _tier("bioactivities", "dated")),
    "bioactivity compound links exact": (
        "assays",
        _tier("bioactivity_compound_links", "exact"),
    ),
    "bioactivity target links dated": (
        "assays",
        _tier("bioactivity_target_links", "dated"),
    ),
    "bioactivities from listed inputs": ("assays", _listed_inputs),
}
"""Faults of a `pubchem` lock, each with the selection that it needs.

Each breaks one rule of "Options of the Built-in Sources" and "`select`" in the
lock specification. They cover the shape of the options and of each part, and
heading entries with their order and restrictions. They cover labels and the
registry, linked compounds and assays with their `missing` lists, and the pins
and filter of the assays. They cover the window, one reason for one compound,
what the parts feed, and the tiers and inputs of the bioactivity record sets."""


@st.composite
def pubchem_lock_files(draw: st.DrawFn, fault: str) -> tuple[bytes, str]:
    """Draw a lockfile of a `pubchem` selection, with one fault or none.

    Args:
        draw: Hypothesis's draw function.
        fault: `none`, or a fault of `READER_FAULTS`.

    Returns:
        The file, in a random layout, and its outcome. Both IDs are
        recomputed after the fault, so that only the fault is wrong.
    """
    needs, change = READER_FAULTS.get(fault, ("", None))
    select = draw(pubchem_selects(frozenset(needs.split(", ")) - {""}))
    lock = copy.deepcopy(PUBCHEM_BASE)
    content = cast("dict[str, Json]", lock["content"])
    pin = {"kind": "rolling", "as_of": None, "release": None}
    content["sources"] = [{"id": "pubchem", "pin": pin, "select": select}]
    shorts = cast("list[str]", select["record_sets"])
    sync_record_sets(
        lock,
        {
            short: draw(st.sampled_from(TIERS.get(short, ("forward",))))
            for short in shorts
        },
    )
    code = ACCEPTED
    if change is not None:
        change(draw, lock)
        code = "lock.invalid_structure"
    recompute_ids(lock)
    return write_lock(draw, lock), code


# Each fault gets examples of its own, so that the gate reaches all of them.
@pytest.mark.parametrize("fault", ["none", *READER_FAULTS])
@given(data=st.data())
def test_pubchem_lock_readers_agree(fault: str, data: st.DataObject) -> None:
    """Both read a lock of draft 10 `pubchem` options alike, or reject it alike."""
    file, code = data.draw(pubchem_lock_files(fault))
    agree(lambda: product_ids(file), lambda: oracle_ids(file), code)


CHEMBL_BASE = next(
    lock
    for vector_id, lock, _ in VECTOR_LOCKS
    if vector_id == "lock-chembl-source-filter"
)
"""The lock of `lock-chembl-source-filter`, whose `chembl` queries test the
`src_id` of their rows. Each lock drawn below gives its queries other filters."""

SRC_ID_VALUES = ("0", "1", "9", "37", "38", "9007199254740991")
"""`src_id` values in canonical form, zero and the largest included."""

type QueryFault = Callable[[st.DrawFn, dict[str, Json]], None]
"""A fault planted in one query of a `chembl` lock, in place."""


def _queries_of(lock: dict[str, Json]) -> list[dict[str, Json]]:
    (source,) = cast(
        "list[dict[str, Json]]", cast("Select", lock["content"])["sources"]
    )
    options = cast("dict[str, Json]", cast("Select", source["select"])["options"])
    return _items(options["queries"])


def _query_member(member: str, choices: tuple[Json, ...]) -> QueryFault:
    def change(draw: st.DrawFn, query: dict[str, Json]) -> None:
        query["source_column"] = "src_id"
        query["sources"] = {"exclude": ["37"], "include": None}
        query[member] = copy.deepcopy(draw(st.sampled_from(choices)))

    return change


def _query_member_absent(draw: st.DrawFn, query: dict[str, Json]) -> None:
    sources: dict[str, Json] = {"exclude": ["37"], "include": None}
    query["source_column"] = "src_id"
    query["sources"] = sources
    place = draw(st.sampled_from(("source_column", "sources", "exclude", "include")))
    if place in sources:
        del sources[place]
    else:
        del query[place]


def _src_ids(*values: Json) -> tuple[Json, ...]:
    return tuple({"exclude": [value], "include": None} for value in values)


CHEMBL_READER_FAULTS: dict[str, QueryFault] = {
    "a filter without its column": _query_member("source_column", (None,)),
    "a column without a filter": _query_member(
        "sources", ({"exclude": None, "include": None},)
    ),
    "a column of type string": _query_member("source_column", ("standard_relation",)),
    "an undeclared column": _query_member("source_column", ("no_such_column",)),
    "a src_id not in canonical form": _query_member(
        "sources", _src_ids("037", "-1", "1.0", "", "x", " 1", "9007199254740992", 1)
    ),
    "unsorted src_id values": _query_member(
        "sources",
        (
            {"exclude": None, "include": ["9", "37"]},
            {"exclude": ["1", "1"], "include": None},
        ),
    ),
    "both lists": _query_member("sources", ({"exclude": ["1"], "include": ["9"]},)),
    "an empty list": _query_member("sources", ({"exclude": [], "include": None},)),
    "sources of another form": _query_member("sources", (None, ["1"], "1")),
    "a member absent": _query_member_absent,
}
"""Faults of the source filter of a `chembl` query in a lock, each against one
rule of "Options of the Built-in Sources" in the lock specification."""


@st.composite
def chembl_lock_files(draw: st.DrawFn, fault: str) -> tuple[bytes, str]:
    """Draw a lockfile whose `chembl` queries state source filters, one faulty or none.

    Args:
        draw: Hypothesis's draw function.
        fault: `none`, or a fault of `CHEMBL_READER_FAULTS`.

    Returns:
        The file, in a random layout, and its outcome. Both IDs are
        recomputed, so that only the fault is wrong.
    """
    lock = copy.deepcopy(CHEMBL_BASE)
    queries = _queries_of(lock)
    for query in queries:
        sources = draw(source_filters(SRC_ID_VALUES))
        filtered = sources != {"exclude": None, "include": None}
        query["sources"] = sources
        query["source_column"] = "src_id" if filtered else None
    code = ACCEPTED
    if fault != "none":
        CHEMBL_READER_FAULTS[fault](draw, draw(st.sampled_from(queries)))
        code = "lock.invalid_structure"
    recompute_ids(lock)
    return write_lock(draw, lock), code


# Each fault gets examples of its own, so that the gate reaches all of them.
@pytest.mark.parametrize("fault", ["none", *CHEMBL_READER_FAULTS])
@given(data=st.data())
def test_chembl_lock_readers_agree(fault: str, data: st.DataObject) -> None:
    """Both read the source filters of `chembl` queries alike, or reject them alike."""
    file, code = data.draw(chembl_lock_files(fault))
    agree(lambda: product_ids(file), lambda: oracle_ids(file), code)
