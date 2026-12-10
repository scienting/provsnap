# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Reading a lock strictly, its structure, and its two IDs.

This module implements "The Lock Document", "Strict Reading", and
"The `snapshot_id` and `licensing_id` Identifiers" in the lock specification
(`docs/spec/lock-v1.md`). ADR 0017, ADR 0027, and ADR 0028 record the reasons,
ADR 0058 those for the options of a `pubchem` selection, ADR 0059 those for the
source filter, and ADR 0057 those for the tiers of the bioactivity record sets.

Every check in `check_structure` raises `lock.invalid_structure` with the
path of the member that broke it, so the functions below follow the member
tables of "The Lock Document" in the lock specification one table at a time.
The filename rules of "The Lock Document: Artifacts" in the lock specification
are the exception: a breach of them is `lock.unsafe_name`, and they are checked
last, after every other rule of the structure.
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from itertools import pairwise
from typing import NamedTuple, NoReturn, cast

from .canonical import (
    DIGEST,
    MAX_DEPTH,
    SURROGATE,
    ascii_lower,
    digest,
    in_domain,
    is_timestamp,
    jcs,
    json_depth,
    parse_date,
    text_nests_too_deep,
)
from .errors import LockV1Error, fail
from .licenses import is_reserved_license
from .pubchem import (
    BIOACTIVITY_TIERS,
    HEADING_TYPES,
    PubChemParts,
    pubchem_feeding_fault,
)
from .recipe import (
    PUBCHEM_RECORD_SETS,
    RCSB_RECORD_SETS,
    RECIPE_NAME,
    RELEASE,
    VERSION,
)
from .records import LICENSE_ID, RECORD_SET_NAME, Schema, check_schema
from .rules import BLOCKING, OBLIGATIONS, check_window, closed, summarize
from .values import unique_members

MAX_LOCK_BYTES = 64 * 2**20
"""The size cap of a lockfile, which reading checks first."""

STANDARD_FIELDS = (
    {"name": "_id", "type": "string", "nullable": False, "hashed": True, "role": "key"},
    {
        "name": "_public_on",
        "type": "date32",
        "nullable": True,
        "hashed": True,
        "role": "date.public",
        "basis": "publication year of the source document",
        "bound": "lower_bound",
        "accession": False,
    },
    {
        "name": "_public_precision",
        "type": "string",
        "nullable": False,
        "hashed": True,
        "role": None,
    },
)
"""The three fields that each ChEMBL query's description adds."""

DERIVATIONS = ("provsnap.window", "provsnap.license_filter")
"""The two derivation transforms whose version 1 the lock specification defines."""

_KEY = re.compile(r"[\x20-\x7e]+")
_SOURCE_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TOKEN = re.compile(r"[\x21-\x7e]{1,255}")
_UPSTREAM_STATE = re.compile(r"[\x20-\x7e]{1,255}")
_SHORT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_FILE_NAME = re.compile(r"[\x21-\x2e\x30-\x5b\x5d-\x7e]{1,255}")
_TRANSFORM_ID = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
_PDB_ID = re.compile(r"(?:pdb_[0-9a-z]{8}|(?:AF|MA)_[0-9A-Z_-]{4,64})")
_CID = re.compile(r"[1-9][0-9]{0,15}")
_SRC_ID = re.compile(r"(?:0|[1-9][0-9]{0,15})")
_MISSING_REASONS = "removed not_found after_pin outside_window"
_VERSION_1 = {(name, 1) for name in DERIVATIONS}
_BUILT_IN_RECORD_SETS = {"rcsb": RCSB_RECORD_SETS, "pubchem": PUBCHEM_RECORD_SETS}
_COMBINED_CODES = {
    # Each combined reason code, and the codes it implies.
    "share_alike_conflict": {"share_alike_required"},
    "share_alike_with_non_commercial": {
        "share_alike_required",
        "commercial_use_forbidden",
    },
}


def snapshot_id(content: object) -> str:
    """Compute `snapshot_id = digest(JCS(content))`.

    Args:
        content: The parsed `content` member.

    Returns:
        The snapshot ID.

    Raises:
        LockV1Error: The codes of `jcs`, for a value that is not JSON.
    """
    return digest(jcs(content))


def licensing_id(licensing: object) -> str:
    """Compute `licensing_id = digest(JCS(licensing))`.

    Args:
        licensing: The parsed `licensing` member.

    Returns:
        The licensing ID.

    Raises:
        LockV1Error: The codes of `jcs`, for a value that is not JSON.
    """
    return digest(jcs(licensing))


def check_same_ids(first: Mapping[str, object], second: Mapping[str, object]) -> None:
    """Check that one ID stands for one content in two summaries.

    A summary of a lock gives its `snapshot_id`, its `licensing_id`, and for
    each record set its `name`, `records`, `schema_sha256`, `root_sha256`,
    and `license_root_sha256`.

    Args:
        first: One summary.
        second: The other summary.

    Raises:
        LockV1Error: `lock.snapshot_id_mismatch` for one `snapshot_id` over
            record sets that differ in a name, a record count, a schema hash, or a
            data root; and `lock.licensing_id_mismatch` for one `licensing_id`
            over record sets that differ in a name or a license root.
    """
    for id_member, code, members in (
        (
            "snapshot_id",
            "lock.snapshot_id_mismatch",
            ("records", "schema_sha256", "root_sha256"),
        ),
        ("licensing_id", "lock.licensing_id_mismatch", ("license_root_sha256",)),
    ):
        if first[id_member] != second[id_member]:
            continue
        if _covered(first, members) != _covered(second, members):
            fail(
                code,
                f"one {id_member} stands for two contents: {first[id_member]}",
            )


def _covered(
    summary: Mapping[str, object], members: Sequence[str]
) -> list[tuple[object, ...]]:
    """List what an ID covers of each record set, by name."""
    record_sets = cast("list[Mapping[str, object]]", summary["record_sets"])
    covered: list[tuple[object, ...]] = [
        (item["name"], *(item[member] for member in members)) for item in record_sets
    ]
    return sorted(covered, key=lambda entry: str(entry[0]).encode())


def read_lock(data: bytes) -> dict[str, object]:
    """Read a lockfile by the six steps of strict reading, stopping at a failure.

    Args:
        data: The lockfile's bytes.

    Returns:
        The parsed lock, whose IDs and structure have been checked.

    Raises:
        LockV1Error: `lock.too_large`, `lock.invalid_encoding`,
            `lock.invalid_json`, `lock.invalid_structure`,
            `lock.unsupported_version`, `lock.snapshot_id_mismatch`,
            `lock.licensing_id_mismatch`, or `lock.unsafe_name`: the code of the
            first step that fails.
    """
    if len(data) > MAX_LOCK_BYTES:
        fail("lock.too_large", f"{len(data)} bytes")
    if data.startswith(b"\xef\xbb\xbf"):
        fail("lock.invalid_encoding", "byte-order mark")
    # The text is the bytes decoded as UTF-8, and the parser is given text, so
    # it never detects another encoding, such as UTF-16, from the bytes.
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        fail("lock.invalid_encoding", f"not UTF-8: {error}")
    lock = parse_lock_json(text)
    if not isinstance(lock, dict) or type(lock.get("lock_version")) is not int:
        fail(
            "lock.invalid_structure",
            "the top level is an object with an integer lock_version",
        )
    if lock["lock_version"] != 1:
        fail("lock.unsupported_version", str(lock["lock_version"]))
    content, licensing = lock.get("content"), lock.get("licensing")
    if not isinstance(content, dict) or not isinstance(licensing, dict):
        fail("lock.invalid_structure", "content and licensing are objects")
    if "snapshot_id" not in lock or "licensing_id" not in lock:
        fail("lock.invalid_structure", "snapshot_id and licensing_id are present")
    if lock["snapshot_id"] != snapshot_id(content):
        fail("lock.snapshot_id_mismatch", "snapshot_id is not the digest of content")
    if lock["licensing_id"] != licensing_id(licensing):
        fail(
            "lock.licensing_id_mismatch", "licensing_id is not the digest of licensing"
        )
    check_structure(lock)
    return cast("dict[str, object]", lock)


def parse_lock_json(text: str) -> object:
    """Parse lock text as RFC 8259 JSON, restricted as a lockfile is.

    No key repeats in an object once its escapes are decoded. The tokens `NaN`,
    `Infinity`, and `-Infinity` are rejected. Every number token is plain
    digits, `0|[1-9][0-9]*`, and at most 2^53 - 1: a token with a minus sign, a
    fraction, or an exponent is rejected even when its value is an integer, so
    `1.0`, `1e2`, and `-0` are rejected. No string or key holds a surrogate code
    point once its escapes are decoded, though an escaped high surrogate that an
    escaped low surrogate follows is one valid character. Nothing nests deeper
    than 32, and only JSON whitespace surrounds the value.

    The depth is tested on the text before it is parsed, so the outcome depends
    on the text alone, and never on the stack or the recursion limit. A
    `RecursionError` can then only come from a stack that was short before the
    text was read: it is not a condition, and it propagates, so a valid lock is
    never reported as invalid.

    Args:
        text: The decoded lockfile.

    Returns:
        The parsed value.

    Raises:
        LockV1Error: `lock.invalid_json` for text that is not JSON, or that breaks
            one of these restrictions.
    """
    if text_nests_too_deep(text):
        fail("lock.invalid_json", "nesting deeper than the cap")
    try:
        value = json.loads(
            text,
            object_pairs_hook=unique_members("lock.invalid_json"),
            parse_int=_lock_integer,
            parse_float=_no_fraction,
            parse_constant=_no_constant,
        )
    except json.JSONDecodeError as error:
        fail("lock.invalid_json", str(error))
    # The depth of the parsed value is tested again, and both walks iterate
    # rather than recurse.
    if json_depth(value) > MAX_DEPTH:
        fail("lock.invalid_json", "nesting deeper than the cap")
    _check_surrogates(value)
    return value


def _lock_integer(token: str) -> int:
    """Accept only 0 to 2^53 - 1 as a number.

    The token decides, and its length is tested before it is converted, so an
    integer of any length is rejected and never meets the interpreter's limit
    on the digits of a conversion.
    """
    if token.startswith("-"):
        fail("lock.invalid_json", f"negative number: {_shown(token)}")
    if not in_domain(token):
        fail("lock.invalid_json", "integer above 2**53 - 1")
    return int(token)


def _no_fraction(token: str) -> NoReturn:
    """Reject a fraction or an exponent, whatever value the token would have."""
    fail("lock.invalid_json", f"number with a fraction or exponent: {_shown(token)}")


def _shown(token: str) -> str:
    """Quote a number token in a detail, cut when it is long."""
    return token if len(token) <= 32 else f"{token[:24]}... ({len(token)} characters)"


def _no_constant(token: str) -> NoReturn:
    """Reject NaN, Infinity, and -Infinity."""
    fail("lock.invalid_json", f"non-finite number {token}")


def _check_surrogates(value: object) -> None:
    """Check that no string or key holds a surrogate code point."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and SURROGATE.search(item):
            fail("lock.invalid_json", "lone surrogate in a string")
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


class _Entry(NamedTuple):
    """What later tables need of one record-set entry."""

    name: str
    records: int
    schema_sha256: str
    root_sha256: str
    inputs: str
    refs: list[tuple[str, str]]
    transform: dict[str, object]
    tier: str


def _bad(path: str, message: str) -> NoReturn:
    """Reject a lock that breaks a rule of its structure."""
    fail("lock.invalid_structure", f"{path}: {message}")


def _object(value: object, path: str, members: str) -> dict[str, object]:
    """Check an object's exact member set."""
    expected = sorted(members.split())
    if not isinstance(value, dict) or sorted(value) != expected:
        _bad(path, f"expected exactly the keys {expected}")
    return cast("dict[str, object]", value)


def _array(value: object, path: str) -> list[object]:
    """Check that a member is an array."""
    if not isinstance(value, list):
        _bad(path, "expected an array")
    return cast("list[object]", value)


def _string(value: object, path: str, pattern: re.Pattern[str] | None = None) -> str:
    """Check a string, and its pattern when one is given."""
    if not isinstance(value, str) or (
        pattern is not None and not pattern.fullmatch(value)
    ):
        shape = "a string" if pattern is None else pattern.pattern
        _bad(path, f"{value!r} does not match {shape}")
    return value


def _integer(value: object, path: str, minimum: int = 0) -> int:
    """Check an integer and its lower bound."""
    if type(value) is not int or value < minimum:
        _bad(path, f"expected an integer of at least {minimum}")
    return value


def _choice(value: object, path: str, choices: str) -> str:
    """Check a member of a closed vocabulary."""
    if not isinstance(value, str) or value not in choices.split():
        _bad(path, f"unknown {path.rsplit('.', 1)[-1]} {value!r}")
    return value


def _null(value: object, path: str) -> None:
    """Check a member that must be null."""
    if value is not None:
        _bad(path, "expected null")


def _date(value: object, path: str, *, nullable: bool = False) -> str | None:
    """Check a date string, or a null where one is allowed."""
    if value is None and nullable:
        return None
    try:
        parse_date(value)
    except LockV1Error:
        _bad(path, f"{value!r} is not a date string")
    return str(value)


def _sorted(path: str, keys: Sequence[tuple[str, ...]], *, strict: bool = True) -> None:
    """Check ascending byte order, strictly by default, so with no repeats.

    With `strict` false, a key may equal the one in front of it, and only a key
    that sorts before it is out of order.
    """
    encoded = [tuple(part.encode() for part in key) for key in keys]
    for first, second in pairwise(encoded):
        if first > second or (strict and first == second):
            _bad(path, "not sorted, or not unique")


def _check_arrays(value: object, path: str) -> None:
    """Check every array inside `options` or `params`.

    An array holds strings, sorted by their UTF-8 bytes; integers, sorted by
    value; or objects, whose order only their own specification names. Both
    sorts are strict. Arrays, booleans, nulls, and a mix of kinds are not
    allowed.
    """
    if isinstance(value, dict):
        for key, member in value.items():
            _check_arrays(member, f"{path}.{key}")
    elif isinstance(value, list):
        kinds = {_kind(item) for item in value}
        if len(kinds) > 1 or not kinds <= {"string", "integer", "object"}:
            _bad(path, "an array holds strings, integers, or objects, never a mix")
        if kinds == {"string"}:
            _sorted(path, [(item,) for item in value])
        if kinds == {"integer"} and any(a >= b for a, b in pairwise(value)):
            _bad(path, "not sorted, or not unique")
        for i, item in enumerate(value):
            _check_arrays(item, f"{path}[{i}]")


def _kind(value: object) -> str:
    """Name the JSON kind of a value."""
    if isinstance(value, bool):
        return "boolean"
    kinds = {int: "integer", str: "string", dict: "object", list: "array"}
    return kinds.get(type(value), "null")


def _check_keys(value: object, path: str) -> None:
    """Check that each object key is nonempty printable ASCII."""
    if isinstance(value, dict):
        for key, member in value.items():
            if not _KEY.fullmatch(key):
                _bad(f"{path}.{key}", f"key {key!r} is not non-empty printable ASCII")
            _check_keys(member, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_keys(item, f"{path}[{i}]")


def check_structure(lock: dict[str, object]) -> None:
    """Check a parsed lock against every rule of its structure.

    Args:
        lock: The parsed lock.

    Raises:
        LockV1Error: `lock.invalid_structure`, naming the member that breaks a rule of
            "The Lock Document" in the lock specification; and, only once every
            other rule holds, `lock.unsafe_name`, naming the name that breaks a
            filename rule.
    """
    _object(
        lock, "lock", "lock_version snapshot_id licensing_id content licensing context"
    )
    _check_keys(lock, "lock")
    _string(lock["snapshot_id"], "snapshot_id", DIGEST)
    _string(lock["licensing_id"], "licensing_id", DIGEST)
    entries = _check_content(lock["content"])
    _check_licensing(lock["licensing"], entries)
    _check_context(lock["context"])
    # The filename rules come last, so a lock that also breaks another rule of
    # the structure is `lock.invalid_structure`.
    _check_filenames(lock)


def _check_filenames(lock: dict[str, object]) -> None:
    """Check the filename rules on a lock whose structure is otherwise valid.

    The name of each artifact and the name of the retrieval manifest are
    filenames. No two artifacts of one source have names that are equal after
    ASCII lowercasing, wherever they stand in the array, though the names of two
    sources may be. No name is folded.
    """
    content = cast("dict[str, list[dict[str, str]]]", lock["content"])
    seen: dict[tuple[str, str], str] = {}
    for i, artifact in enumerate(content["artifacts"]):
        source, name = artifact["source"], artifact["name"]
        _filename(name, f"content.artifacts[{i}].name")
        key = (source, ascii_lower(name))
        if key in seen:
            how = "one name" if seen[key] == name else "names that differ only in case"
            _unsafe("content.artifacts", f"two artifacts of {source} have {how}")
        seen[key] = name
    context = cast("dict[str, dict[str, str] | None]", lock["context"])
    manifest = context["retrieval_manifest"]
    if manifest is not None:
        _filename(manifest["name"], "context.retrieval_manifest.name")


def _filename(name: str, path: str) -> None:
    """Check that a name is a filename, which is neither `.` nor `..`."""
    if not _FILE_NAME.fullmatch(name):
        shown = repr(name) if len(name) <= 255 else f"{name[:24]!r}..."
        _unsafe(path, f"{shown} ({len(name)} characters) is not a filename")
    if name in {".", ".."}:
        _unsafe(path, f"{name!r} names a directory and is not a filename")


def _unsafe(path: str, message: str) -> NoReturn:
    """Reject a lock that breaks a filename rule."""
    fail("lock.unsafe_name", f"{path}: {message}")


def _check_content(value: object) -> list[_Entry]:
    """Check `content` and its cross-field rules."""
    content = _object(
        value, "content", "name version parents sources artifacts record_sets"
    )
    _string(content["name"], "content.name", RECIPE_NAME)
    _string(content["version"], "content.version", VERSION)
    parents = [
        _string(p, f"content.parents[{i}]", DIGEST)
        for i, p in enumerate(_array(content["parents"], "content.parents"))
    ]
    _sorted("content.parents", [(p,) for p in parents])
    sources = [
        _check_source(source, f"content.sources[{i}]")
        for i, source in enumerate(_array(content["sources"], "content.sources"))
    ]
    _sorted("content.sources", [(source[0],) for source in sources])
    if bool(sources) == bool(parents):
        _bad("content.sources", "empty exactly when parents is not empty")
    artifacts = []
    for i, item in enumerate(_array(content["artifacts"], "content.artifacts")):
        path = f"content.artifacts[{i}]"
        artifact = _object(item, path, "source name content_sha256")
        source = _string(artifact["source"], f"{path}.source", _SOURCE_ID)
        if source not in {s[0] for s in sources}:
            _bad(f"{path}.source", "not a source of this lock")
        # A name that is a string but not a filename breaks the filename rules,
        # which come last.
        name = _string(artifact["name"], f"{path}.name")
        artifacts.append(
            (
                source,
                name,
                _string(artifact["content_sha256"], f"{path}.content_sha256", DIGEST),
            )
        )
    # Two artifacts of one source with one name break the filename rules, and
    # not the order.
    _sorted("content.artifacts", [artifact[:2] for artifact in artifacts], strict=False)
    entries = [
        _check_record_set(item, f"content.record_sets[{i}]")
        for i, item in enumerate(_array(content["record_sets"], "content.record_sets"))
    ]
    _sorted("content.record_sets", [(entry.name,) for entry in entries])
    derived = [entry for entry in entries if _transform_key(entry) in _VERSION_1]
    if derived and (
        len(parents) != 1 or any(e.transform != entries[0].transform for e in entries)
    ):
        _bad("content", "a provsnap derivation has one parent and one transform")
    listed, used = {artifact[2] for artifact in artifacts}, set()
    roots = Counter(entry.root_sha256 for entry in entries)
    for i, entry in enumerate(entries):
        for kind, ref in entry.refs:
            # With no parent, an input record set is another one of this lock,
            # by its data root; an entry does not count for itself.
            others = roots[ref] - (ref == entry.root_sha256)
            if kind == "record_set" and not parents and others < 1:
                _bad(
                    f"content.record_sets[{i}].derived_from",
                    "with no parent, a record_set reference is the root of another "
                    "record set of this lock",
                )
            if kind != "artifact":
                continue
            if ref not in listed:
                _bad(
                    f"content.record_sets[{i}].derived_from",
                    "artifact is not listed in content.artifacts",
                )
            used.add(ref)
        kinds = {kind for kind, _ in entry.refs}
        if parents and (entry.inputs != "listed" or "record_set" not in kinds):
            _bad(
                f"content.record_sets[{i}]",
                "a derived record set lists a record set input",
            )
    for i, entry in enumerate(entries):
        described = entry.name == "rcsb.files" and any(s[0] == "rcsb" for s in sources)
        if described and (entry.inputs, entry.refs) != ("observed", []):
            _bad(f"content.record_sets[{i}]", "rcsb.files describes its files only")
    if not parents:
        _check_bioactivity_tiers(entries)
    if listed - used:
        _bad("content.artifacts", "every artifact is an input of some record set")
    requested = {f"{s[0]}.{short}" for s in sources for short in s[1]}
    if not parents and {entry.name for entry in entries} != requested:
        _bad("content.record_sets", "one entry for every requested record set")
    declared = {f"{s[0]}.{name}": sha for s in sources for name, sha in s[2].items()}
    for i, entry in enumerate(entries):
        if entry.name in declared and entry.schema_sha256 != declared[entry.name]:
            _bad(
                f"content.record_sets[{i}].schema_sha256",
                "not the hash of the description that the query declares",
            )
    return entries


def _check_bioactivity_tiers(entries: list[_Entry]) -> None:
    """Check the tiers and the inputs of the bioactivity record sets.

    The rule binds a lock with no parent. The responses of both bioactivity
    paths are observed artifacts.
    """
    for i, entry in enumerate(entries):
        tiers = BIOACTIVITY_TIERS.get(entry.name)
        if tiers is None:
            continue
        if entry.inputs != "observed":
            _bad(
                f"content.record_sets[{i}]",
                f"the inputs of {entry.name} are observed artifacts",
            )
        if entry.tier not in tiers:
            _bad(
                f"content.record_sets[{i}].tier",
                f"{entry.name} is {' or '.join(tiers)}",
            )


def _transform_key(entry: _Entry) -> tuple[object, object]:
    """A record set's transform ID and version."""
    return entry.transform["id"], entry.transform["version"]


def _check_source(value: object, path: str) -> tuple[str, list[str], dict[str, str]]:
    """Check one source, its pin, and its selection.

    Returns its ID, its record-set short names, and the schema hash that each
    ChEMBL query declares.
    """
    source = _object(value, path, "id pin select")
    source_id = _string(source["id"], f"{path}.id", _SOURCE_ID)
    pin = _object(source["pin"], f"{path}.pin", "kind as_of release")
    kind = _choice(pin["kind"], f"{path}.pin.kind", "as_of release rolling")
    as_of = None
    if kind == "as_of":
        as_of = _date(pin["as_of"], f"{path}.pin.as_of")
    else:
        _null(pin["as_of"], f"{path}.pin.as_of")
    if kind == "rolling":
        _null(pin["release"], f"{path}.pin.release")
    else:
        _string(pin["release"], f"{path}.pin.release", RELEASE)
    path = f"{path}.select"
    select = _object(source["select"], path, "ids missing record_sets window options")
    ids = None
    if select["ids"] is not None:
        ids = [
            _string(i, f"{path}.ids[{j}]", _TOKEN)
            for j, i in enumerate(_array(select["ids"], f"{path}.ids"))
        ]
        if not ids:
            # A recipe cannot state an empty ID list.
            _bad(f"{path}.ids", "null, or at least one ID")
        _sorted(f"{path}.ids", [(i,) for i in ids])
    missing = _select_missing(select["missing"], f"{path}.missing", ids)
    outside = sum(reason == "outside_window" for _, reason in missing)
    excluded = 0
    if select["window"] is not None:
        excluded = _check_window(select["window"], f"{path}.window", kind, as_of)
    if outside and (ids is None or select["window"] is None):
        _bad(f"{path}.missing", "outside_window needs an ID list and a window")
    if ids is not None and outside < excluded:
        _bad(f"{path}.missing", "every imprecise or undated ID is outside_window")
    shorts = [
        _string(s, f"{path}.record_sets[{j}]", _SHORT_NAME)
        for j, s in enumerate(_array(select["record_sets"], f"{path}.record_sets"))
    ]
    if not shorts:
        _bad(f"{path}.record_sets", "not empty")
    _sorted(f"{path}.record_sets", [(s,) for s in shorts])
    # A reader knows every record set of `rcsb` and `pubchem`.
    known = _BUILT_IN_RECORD_SETS.get(source_id)
    for j, short in enumerate(shorts):
        if known is not None and short not in known:
            _bad(f"{path}.record_sets[{j}]", f"{source_id} has no record set {short}")
    options = select["options"]
    if not isinstance(options, dict):
        _bad(f"{path}.options", "expected an object")
    window = select["window"] is not None
    selection = _Selection(path, ids, missing, shorts, options, window=window)
    hashes = _check_options(source_id, selection)
    # The general rule last, so that a built-in source's own rule names its member.
    _check_arrays(options, f"{path}.options")
    return source_id, shorts, hashes


def _select_missing(
    value: object, path: str, ids: list[str] | None
) -> list[tuple[str, str]]:
    """Check `select.missing`; give each ID with its reason."""
    requested = None if ids is None else set(ids)
    missing = []
    for j, item in enumerate(_array(value, path)):
        entry = _object(item, f"{path}[{j}]", "id reason")
        unit = _string(entry["id"], f"{path}[{j}].id", _TOKEN)
        reason = _choice(entry["reason"], f"{path}[{j}].reason", _MISSING_REASONS)
        if requested is not None and unit not in requested:
            _bad(f"{path}[{j}].id", f"{unit} is not in ids")
        missing.append((unit, reason))
    _sorted(path, [(unit,) for unit, _ in missing])
    return missing


def _check_window(value: object, path: str, kind: str, as_of: str | None) -> int:
    """Check a selection window and its `closed` flag.

    A bare lock does not show whether the public date is an accession date, so
    `closed` may be null, or the value it has when the date is one.

    Returns the number of units it excluded as `imprecise` or `undated`.
    """
    window = _object(value, path, "role since before closed excluded")
    before = _window_bounds(window, path)
    flag = window["closed"]
    if flag is not None:
        if not isinstance(flag, bool):
            _bad(f"{path}.closed", "expected a boolean or null")
        if kind != "as_of":
            _bad(f"{path}.closed", "must be null unless the pin kind is as_of")
        if flag != closed(kind, as_of, accession=True, before=before):
            _bad(
                f"{path}.closed",
                "is null, or true exactly when before is set and on or before"
                " the day after as_of",
            )
    return _counts(window["excluded"], f"{path}.excluded")


def _window_bounds(window: dict[str, object], path: str) -> str | None:
    """Check a window's role and bounds; return `before`."""
    _choice(window["role"], f"{path}.role", "date.public")
    since = _date(window["since"], f"{path}.since", nullable=True)
    before = _date(window["before"], f"{path}.before", nullable=True)
    try:
        check_window(since, before)
    except LockV1Error as error:
        _bad(path, error.detail)
    return before


def _counts(value: object, path: str) -> int:
    """Check the `imprecise` and `undated` counts, and sum them."""
    counts = _object(value, path, "imprecise undated")
    return _integer(counts["imprecise"], f"{path}.imprecise") + _integer(
        counts["undated"], f"{path}.undated"
    )


class _Selection(NamedTuple):
    """The checked members of one `select` object."""

    path: str
    ids: list[str] | None
    missing: list[tuple[str, str]]
    shorts: list[str]
    options: dict[str, object]
    window: bool


def _check_options(source_id: str, selection: _Selection) -> dict[str, str]:
    """Check the options of a built-in source.

    The options of any other source follow only the general rules of
    "Top Level and General Rules" in the lock specification, which `_check_keys`
    and `_check_arrays` check.
    """
    path, ids, missing, shorts, options, _ = selection
    every_id = [(f"{path}.ids[{j}]", i) for j, i in enumerate(ids or [])]
    every_id += [(f"{path}.missing[{j}].id", i) for j, (i, _) in enumerate(missing)]
    if source_id == "rcsb":
        content_types = _check_rcsb(selection)
        for member, i in every_id:
            _string(i, member, _PDB_ID)
            if i.startswith(("AF_", "MA_")) and "computational" not in content_types:
                _bad(member, "CSM ID requires computational in results_content_type")
    elif source_id == "pubchem":
        for member, i in every_id:
            _pubchem_id(i, member)
        _check_pubchem(selection)
    elif source_id == "chembl":
        queries = _array(
            _object(options, f"{path}.options", "queries")["queries"],
            f"{path}.options.queries",
        )
        hashes = dict(
            _check_query(q, f"{path}.options.queries[{j}]")
            for j, q in enumerate(queries)
        )
        _sorted(f"{path}.options.queries", [(name,) for name in hashes])
        if list(hashes) != shorts or len(hashes) != len(queries):
            _bad(f"{path}.record_sets", "equals the list of query names")
        if ids is not None:
            _bad(f"{path}.ids", "null for chembl")
        return hashes
    return {}


def _check_rcsb(selection: _Selection) -> set[str]:
    """Check the options of an `rcsb` selection."""
    path = f"{selection.path}.options"
    options = _object(
        selection.options,
        path,
        "files filters query results_content_type return_type similarity sources",
    )
    kinds = "assembly_mmcif bcif ccd_cif mmcif sf_cif validation_cif validation_xml"
    raw_files = _array(options["files"], f"{path}.files")
    file_vals = [
        _choice(v, f"{path}.files[{j}]", kinds) for j, v in enumerate(raw_files)
    ]
    _sorted(f"{path}.files", [(v,) for v in file_vals])
    if bool(file_vals) != ("files" in selection.shorts):
        _bad(f"{path}.files", "not empty exactly when files is requested")

    _choice(
        options["return_type"],
        f"{path}.return_type",
        "assembly entry non_polymer_entity polymer_entity",
    )

    raw_ct = _array(options["results_content_type"], f"{path}.results_content_type")
    if not raw_ct:
        _bad(f"{path}.results_content_type", "not empty")
    ct_vals = [
        _choice(v, f"{path}.results_content_type[{j}]", "computational experimental")
        for j, v in enumerate(raw_ct)
    ]
    _sorted(f"{path}.results_content_type", [(v,) for v in ct_vals])

    _source_filter(options["sources"], f"{path}.sources")

    filters = options["filters"]
    if filters is not None and (not isinstance(filters, dict) or not filters):
        _bad(f"{path}.filters", "a non-empty object or null")

    similarity = options["similarity"]
    if similarity is not None:
        raw_sim = _array(similarity, f"{path}.similarity")
        if not raw_sim:
            _bad(f"{path}.similarity", "not empty")
        sim_keys: list[bytes] = []
        for j, clause in enumerate(raw_sim):
            if not isinstance(clause, dict):
                _bad(f"{path}.similarity[{j}]", "an object")
            _choice(
                clause.get("kind"),
                f"{path}.similarity[{j}].kind",
                "chemical sequence structure",
            )
            sim_keys.append(jcs(clause))
        if len(sim_keys) != len(set(sim_keys)) or sim_keys != sorted(sim_keys):
            _bad(f"{path}.similarity", "sorted by canonical JSON with no duplicates")

    query = options["query"]
    if query is not None:
        if not isinstance(query, str) or not query:
            _bad(f"{path}.query", "a non-empty string or null")
        if filters is not None or similarity is not None:
            _bad(path, "query is mutually exclusive with filters and similarity")

    return set(ct_vals)


def _check_pubchem(selection: _Selection) -> None:
    """Check the options of a `pubchem` selection, and their rules on `select`.

    The rules are the `pubchem` rules of "Options of the Built-in Sources" in the
    lock specification.
    """
    path = f"{selection.path}.options"
    options = _object(selection.options, path, "assays compounds headings registry")
    whole, linked, linked_missing = _whole_headings(
        options["headings"], f"{path}.headings"
    )
    named, all_headings = _named_compounds(options["compounds"], f"{path}.compounds")
    if (options["compounds"] is None) != (selection.ids is None):
        _bad(f"{path}.compounds", "an object exactly when select.ids is not null")
    if options["assays"] is not None:
        _check_assays(options["assays"], f"{path}.assays")
    if all(options[part] is None for part in ("assays", "compounds", "headings")):
        _bad(path, "at least one of assays, compounds, and headings is an object")
    labeled = any(entry["labels"] is not None for entry in (*whole, *named))
    if (options["registry"] is not None) != labeled:
        _bad(f"{path}.registry", "an object exactly when a heading entry has labels")
    if options["registry"] is not None:
        registry = _object(options["registry"], f"{path}.registry", "version sha256")
        _string(registry["version"], f"{path}.registry.version", VERSION)
        _string(registry["sha256"], f"{path}.registry.sha256", DIGEST)
    ids, reasons = selection.ids, dict(selection.missing)
    named_ids = set(ids or [])
    if ids is None and reasons:
        _bad(path, "select.missing is empty when select.ids is null")
    # A window tests the named compounds alone.
    if selection.window and ids is None:
        _bad(path, "a window tests the named compounds, and select.ids is null")
    if selection.window and linked:
        _bad(path, "a window does not stand beside linked compounds")
    for unit, reason in linked_missing:
        # Upstream gave one answer about one compound.
        if reasons.get(unit, reason) != reason:
            _bad(
                f"{path}.headings.missing",
                f"the compound {unit} has another reason in select.missing",
            )
        if unit in named_ids and unit not in reasons:
            _bad(
                f"{path}.headings.missing",
                f"the compound {unit} is selected as a named compound",
            )
    parts = PubChemParts(
        headings=options["headings"] is not None,
        linked_compounds=linked,
        compounds=options["compounds"] is not None,
        compound_annotations=bool(named) or all_headings,
        assays=options["assays"] is not None,
    )
    fault = pubchem_feeding_fault(selection.shorts, parts)
    if fault is not None:
        _bad(path, fault)


def _whole_headings(
    value: object, path: str
) -> tuple[list[dict[str, object]], bool, list[tuple[str, str]]]:
    """Check the whole-heading part; give its entries, flag, and missing list."""
    if value is None:
        return [], False, []
    part = _object(value, path, "entries linked_compounds missing")
    entries = _heading_entries(part["entries"], f"{path}.entries")
    if not entries:
        _bad(f"{path}.entries", "at least one heading entry")
    linked = part["linked_compounds"]
    if not isinstance(linked, bool):
        _bad(f"{path}.linked_compounds", "expected a boolean")
    missing = _part_missing(part["missing"], f"{path}.missing", "removed not_found")
    if missing and not linked:
        _bad(f"{path}.missing", "empty when linked_compounds is false")
    return entries, linked, missing


def _named_compounds(value: object, path: str) -> tuple[list[dict[str, object]], bool]:
    """Check the named-compound part; give its entries and `all_headings`."""
    if value is None:
        return [], False
    part = _object(value, path, "all_headings headings")
    every = part["all_headings"]
    if not isinstance(every, bool):
        _bad(f"{path}.all_headings", "expected a boolean")
    entries = _heading_entries(part["headings"], f"{path}.headings")
    if every and entries:
        _bad(f"{path}.headings", "empty when all_headings is true")
    return entries, every


def _check_assays(value: object, path: str) -> None:
    """Check the bioactivity part: each requested assay is read or missing."""
    part = _object(value, path, "entries sources missing")
    aids = []
    for j, item in enumerate(_array(part["entries"], f"{path}.entries")):
        member = f"{path}.entries[{j}]"
        entry = _object(item, member, "aid version revision")
        aids.append(_pubchem_id(entry["aid"], f"{member}.aid"))
        _integer(entry["version"], f"{member}.version", minimum=1)
        _integer(entry["revision"], f"{member}.revision", minimum=1)
    _sorted(f"{path}.entries", [(aid,) for aid in aids])
    filtered = _source_filter(part["sources"], f"{path}.sources")
    reasons = "removed not_found excluded_source"
    missing = _part_missing(part["missing"], f"{path}.missing", reasons)
    if not filtered and any(reason == "excluded_source" for _, reason in missing):
        _bad(f"{path}.missing", "excluded_source needs a source filter")
    read = set(aids)
    for unit, _ in missing:
        if unit in read:
            _bad(path, f"the assay {unit} is in entries and in missing")
    if not aids and not missing:
        _bad(path, "entries and missing are not both empty")


def _heading_entries(value: object, path: str) -> list[dict[str, object]]:
    """Check a list of heading entries, sorted by heading and heading type."""
    entries = []
    for j, item in enumerate(_array(value, path)):
        member = f"{path}[{j}]"
        entry = _object(item, member, "heading heading_type sources labels")
        _name(entry["heading"], f"{member}.heading")
        _choice(
            entry["heading_type"], f"{member}.heading_type", " ".join(HEADING_TYPES)
        )
        _source_filter(entry["sources"], f"{member}.sources")
        labels = _names(entry["labels"], f"{member}.labels")
        for k, label in enumerate(labels or []):
            _string(label, f"{member}.labels[{k}]", LICENSE_ID)
            if is_reserved_license(label):
                _bad(f"{member}.labels", "a reserved ID is not a label")
        entries.append(entry)
    _sorted(path, [(str(e["heading"]), str(e["heading_type"])) for e in entries])
    return entries


def _part_missing(value: object, path: str, reasons: str) -> list[tuple[str, str]]:
    """Check the `missing` list of one part, which uses reasons of its own."""
    missing = []
    for j, item in enumerate(_array(value, path)):
        member = f"{path}[{j}]"
        entry = _object(item, member, "id reason")
        unit = _pubchem_id(entry["id"], f"{member}.id")
        reason = entry["reason"]
        if not isinstance(reason, str) or reason not in reasons.split():
            _bad(f"{member}.reason", f"{reason!r} is not a reason of this list")
        missing.append((unit, reason))
    _sorted(path, [(unit,) for unit, _ in missing])
    return missing


def _source_filter(
    value: object, path: str, check: Callable[[str, str], object] | None = None
) -> bool:
    """Check a source filter, and tell whether it filters.

    `check`, where given, checks the form of each value.
    """
    lists = _object(value, path, "exclude include")
    given = [_names(lists[m], f"{path}.{m}", check) for m in ("exclude", "include")]
    if all(names is not None for names in given):
        _bad(path, "at most one of exclude and include is not null")
    return any(names is not None for names in given)


def _names(
    value: object, path: str, check: Callable[[str, str], object] | None = None
) -> list[str] | None:
    """Check a list of labels or of a source filter: null, or sorted names."""
    if value is None:
        return None
    names = [_name(item, f"{path}[{j}]") for j, item in enumerate(_array(value, path))]
    if not names:
        _bad(path, "null, or one or more strings that are not empty")
    for j, name in enumerate(names):
        if check is not None:
            check(name, f"{path}[{j}]")
    _sorted(path, [(name,) for name in names])
    return names


def _src_id(value: str, path: str) -> str:
    """Check a ChEMBL `src_id` in decimal."""
    if not in_domain(_string(value, path, _SRC_ID)):
        _bad(path, "a value above 2**53 - 1")
    return value


def _name(value: object, path: str) -> str:
    """Check a heading or a name, a string that is not empty."""
    if not _string(value, path):
        _bad(path, "a string that is not empty")
    return str(value)


def _pubchem_id(value: object, path: str) -> str:
    """Check a compound ID or an AID in its canonical form."""
    unit = _string(value, path, _CID)
    if not in_domain(unit):
        _bad(path, "an ID above 2**53 - 1")
    return unit


def _check_query(value: object, path: str) -> tuple[str, str]:
    """Check one ChEMBL query and hash the description it declares."""
    members = "name sql id_prefix key public_year source_column sources columns"
    query = _object(value, path, members)
    name = _string(query["name"], f"{path}.name", _SHORT_NAME)
    if not _string(query["sql"], f"{path}.sql"):
        _bad(f"{path}.sql", "not empty")
    _string(query["id_prefix"], f"{path}.id_prefix", RECIPE_NAME)
    columns = _array(query["columns"], f"{path}.columns")
    try:
        # A column whose name starts with "_" is reserved or repeats a
        # standard field, so this also rejects every such name.
        schema = check_schema({"fields": [*columns, *STANDARD_FIELDS]})
    except LockV1Error as error:
        _bad(f"{path}.columns", f"not a valid description: {error}")
    declared = [str(column["name"]) for column in columns if isinstance(column, dict)]
    _sorted(f"{path}.columns", [(column,) for column in declared])
    key = [
        _string(column, f"{path}.key[{j}]")
        for j, column in enumerate(_array(query["key"], f"{path}.key"))
    ]
    if not key:
        _bad(f"{path}.key", "not empty")
    _sorted(f"{path}.key", [(column,) for column in key])
    for j, column in enumerate(key):
        field = schema.fields.get(column)
        if (
            column not in declared
            or field is None
            or field.type_name not in {"int", "string"}
        ):
            _bad(f"{path}.key[{j}]", f"{column} is not a declared int or string column")
        if field.nullable or not field.hashed:
            _bad(f"{path}.key[{j}]", f"{column} is not non-nullable and hashed")
    year = query["public_year"]
    if year is not None and (
        year not in declared or schema.fields[str(year)].type_name != "int"
    ):
        _bad(f"{path}.public_year", "null, or a declared int column")
    _check_query_sources(query, path, declared, schema)
    return name, schema.sha256


def _check_query_sources(
    query: dict[str, object], path: str, declared: list[str], schema: Schema
) -> None:
    """Check a query's source filter, and the column that it tests."""
    filtered = _source_filter(query["sources"], f"{path}.sources", _src_id)
    column = query["source_column"]
    if (column is None) == filtered:
        _bad(
            f"{path}.source_column", "null exactly when both lists of sources are null"
        )
    if column is None:
        return
    field = schema.fields.get(str(column))
    if column not in declared or field is None or field.type_name != "int":
        _bad(f"{path}.source_column", "the name of a hashed int column")
    if not field.hashed:
        _bad(f"{path}.source_column", "the name of a hashed int column")


def _check_record_set(value: object, path: str) -> _Entry:
    """Check one record-set entry and its derivation record."""
    members = "name tier records schema_sha256 root_sha256 inputs derived_from"
    entry = _object(value, path, f"{members} transform recompute excluded")
    name = _string(entry["name"], f"{path}.name", RECORD_SET_NAME)
    source_id, short = name.split(".", 1)
    if short not in _BUILT_IN_RECORD_SETS.get(source_id, {short}):
        _bad(f"{path}.name", f"{source_id} has no record set {short}")
    _choice(entry["tier"], f"{path}.tier", "exact membership dated forward")
    records = _integer(entry["records"], f"{path}.records")
    schema_sha256 = _string(entry["schema_sha256"], f"{path}.schema_sha256", DIGEST)
    root_sha256 = _string(entry["root_sha256"], f"{path}.root_sha256", DIGEST)
    inputs = _choice(entry["inputs"], f"{path}.inputs", "listed observed")
    refs = []
    for j, item in enumerate(_array(entry["derived_from"], f"{path}.derived_from")):
        member = f"{path}.derived_from[{j}]"
        ref = _object(item, member, "kind digest")
        kind = _choice(ref["kind"], f"{member}.kind", "artifact record_set license_map")
        refs.append((kind, _string(ref["digest"], f"{member}.digest", DIGEST)))
    _sorted(f"{path}.derived_from", refs)
    if inputs == "listed" and not refs:
        _bad(f"{path}.derived_from", "not empty when inputs is listed")
    if inputs == "observed" and refs:
        _bad(f"{path}.derived_from", "'observed' inputs have an empty derived_from")
    transform = _object(
        entry["transform"], f"{path}.transform", "id version params seed tools"
    )
    transform_id = _string(transform["id"], f"{path}.transform.id", _TRANSFORM_ID)
    if len(transform_id) > 128:
        _bad(f"{path}.transform.id", "at most 128 characters")
    version = _integer(transform["version"], f"{path}.transform.version", minimum=1)
    if not isinstance(transform["params"], dict):
        _bad(f"{path}.transform.params", "expected an object")
    _check_arrays(transform["params"], f"{path}.transform.params")
    if transform["seed"] is not None:
        _integer(transform["seed"], f"{path}.transform.seed")
    tools = []
    for j, item in enumerate(_array(transform["tools"], f"{path}.transform.tools")):
        member = f"{path}.transform.tools[{j}]"
        tool = _object(item, member, "name version")
        tools.append(
            (
                _string(tool["name"], f"{member}.name", _TOKEN),
                _string(tool["version"], f"{member}.version", _TOKEN),
            )
        )
    _sorted(f"{path}.transform.tools", tools)
    recompute = _choice(entry["recompute"], f"{path}.recompute", "exact pinned")
    if transform_id == "provsnap.window":
        _counts(entry["excluded"], f"{path}.excluded")
    else:
        _null(entry["excluded"], f"{path}.excluded")
    if transform_id in DERIVATIONS and version == 1:
        if (inputs, recompute, transform["seed"], tools) != (
            "listed",
            "exact",
            None,
            [],
        ):
            _bad(
                path,
                f"{transform_id} version 1 is listed and exact, with no seed or tool",
            )
        _check_derivation(transform_id, transform["params"], f"{path}.transform.params")
        kinds = (
            ["record_set"]
            if transform_id == "provsnap.window"
            else ["license_map", "record_set"]
        )
        if [kind for kind, _ in refs] != kinds:
            _bad(
                f"{path}.derived_from",
                f"{transform_id} version 1 names exactly {kinds}",
            )
    tier = str(entry["tier"])
    return _Entry(
        name, records, schema_sha256, root_sha256, inputs, refs, transform, tier
    )


def _check_derivation(transform_id: str, params: object, path: str) -> None:
    """Check the parameters of a version 1 derivation transform."""
    if transform_id == "provsnap.window":
        _window_bounds(_object(params, path, "role since before"), path)
    else:
        given = _array(
            _object(params, path, "licenses")["licenses"], f"{path}.licenses"
        )
        licenses = [
            _string(item, f"{path}.licenses[{j}]", LICENSE_ID)
            for j, item in enumerate(given)
        ]
        if not licenses:
            _bad(f"{path}.licenses", "not empty")
        _sorted(f"{path}.licenses", [(item,) for item in licenses])


def _check_licensing(value: object, entries: list[_Entry]) -> None:
    """Check `licensing` against `content`, and the verdict against its codes."""
    licensing = _object(value, "licensing", "registry record_sets verdict")
    registry = _object(licensing["registry"], "licensing.registry", "version sha256")
    _string(registry["version"], "licensing.registry.version", VERSION)
    _string(registry["sha256"], "licensing.registry.sha256", DIGEST)
    given = _array(licensing["record_sets"], "licensing.record_sets")
    if [entry.name for entry in entries] != [
        item.get("name") if isinstance(item, dict) else None for item in given
    ]:
        _bad(
            "licensing.record_sets",
            "the names of content.record_sets, in the same order",
        )
    reserved = None
    for entry, item in zip(entries, given, strict=True):
        path = f"licensing.record_sets[{entry.name}]"
        assessed = _object(item, path, "name license_root_sha256 licenses")
        _string(assessed["license_root_sha256"], f"{path}.license_root_sha256", DIGEST)
        licenses = assessed["licenses"]
        if not isinstance(licenses, dict):
            _bad(f"{path}.licenses", "expected an object")
        for license_id, count in licenses.items():
            _string(license_id, f"{path}.licenses[{license_id}]", LICENSE_ID)
            _integer(count, f"{path}.licenses[{license_id}]", minimum=1)
            if reserved is None and is_reserved_license(license_id):
                reserved = license_id
        if sum(licenses.values()) != entry.records:
            _bad(f"{path}.licenses", "counts must sum to the record count")
    path = "licensing.verdict"
    verdict = _object(
        licensing["verdict"], path, "verdict commercial_use share_alike reason_codes"
    )
    _choice(verdict["verdict"], f"{path}.verdict", "ok ok-with-obligations blocked")
    _choice(
        verdict["commercial_use"], f"{path}.commercial_use", "allowed forbidden unknown"
    )
    _choice(
        verdict["share_alike"], f"{path}.share_alike", "required not_required unknown"
    )
    codes = [
        _choice(code, f"{path}.reason_codes[{j}]", " ".join(BLOCKING | OBLIGATIONS))
        for j, code in enumerate(
            _array(verdict["reason_codes"], f"{path}.reason_codes")
        )
    ]
    _sorted(f"{path}.reason_codes", [(code,) for code in codes])
    expected = summarize(codes)
    if verdict["verdict"] != expected["verdict"]:
        _bad(f"{path}.verdict", "does not follow from the reason codes")
    if (verdict["commercial_use"], verdict["share_alike"]) != (
        expected["commercial_use"],
        expected["share_alike"],
    ):
        _bad(path, "commercial_use and share_alike do not follow from the codes")
    held = set(codes)
    for combined, parts in _COMBINED_CODES.items():
        if combined in held and not parts <= held:
            member = f"{path}.reason_codes[{codes.index(combined)}]"
            _bad(member, f"{combined} requires {sorted(parts)}")
    # A reserved ID is unverified under every registry.
    if reserved is not None and "unverified" not in held:
        _bad(
            f"{path}.reason_codes",
            f"a record carries {reserved}, so 'unverified' must be present",
        )


def _check_context(value: object) -> None:
    """Check `context`, which no ID covers."""
    path = "context"
    context = _object(
        value,
        path,
        "created_at tool adapters environment retrieval_manifest retrievals",
    )
    if not is_timestamp(context["created_at"]):
        _bad(f"{path}.created_at", "not a real date")
    tool = _object(context["tool"], f"{path}.tool", "name version")
    for member in ("name", "version"):
        _string(tool[member], f"{path}.tool.{member}", _TOKEN)
    adapters = []
    for j, item in enumerate(_array(context["adapters"], f"{path}.adapters")):
        adapter = _object(item, f"{path}.adapters[{j}]", "id distribution version")
        adapters.append(
            tuple(
                _string(
                    adapter[m],
                    f"{path}.adapters[{j}].{m}",
                    _SOURCE_ID if m == "id" else _TOKEN,
                )
                for m in ("id", "distribution", "version")
            )
        )
    _sorted(f"{path}.adapters", [adapter[:1] for adapter in adapters])
    environment = _object(
        context["environment"], f"{path}.environment", "python pyarrow sqlite platform"
    )
    for member, item in environment.items():
        _string(item, f"{path}.environment.{member}", _TOKEN)
    manifest = context["retrieval_manifest"]
    if manifest is not None:
        manifest = _object(manifest, f"{path}.retrieval_manifest", "name rows sha256")
        # The filename rules alone give the form of this name, and they come last.
        _string(manifest["name"], f"{path}.retrieval_manifest.name")
        _integer(manifest["rows"], f"{path}.retrieval_manifest.rows")
        _string(manifest["sha256"], f"{path}.retrieval_manifest.sha256", DIGEST)
    sources = []
    for j, item in enumerate(_array(context["retrievals"], f"{path}.retrievals")):
        member = f"{path}.retrievals[{j}]"
        retrieval = _object(
            item, member, "source started_at finished_at upstream_state"
        )
        sources.append((_string(retrieval["source"], f"{member}.source", _SOURCE_ID),))
        for stamp in ("started_at", "finished_at"):
            if not is_timestamp(retrieval[stamp]):
                _bad(f"{member}.{stamp}", "not a real date")
        if retrieval["upstream_state"] is not None:
            state = retrieval["upstream_state"]
            _string(state, f"{member}.upstream_state", _UPSTREAM_STATE)
    _sorted(f"{path}.retrievals", sources)
