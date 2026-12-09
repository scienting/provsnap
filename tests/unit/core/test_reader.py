# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for strict reading, and the refusals for unknown sources and transforms.

Covers "Strict Reading" and "Unknown Sources and Transforms" in the lock
specification (`docs/spec/lock-v1.md`), and ADR 0028.
"""

import json
from collections.abc import Callable
from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from lock_v1_vectors import load_vectors
from pydantic import ValidationError

from provsnap._core.canonical import licensing_id, snapshot_id
from provsnap._core.errors import (
    InternalError,
    LicensingIdMismatchError,
    LockEncodingError,
    LockJsonError,
    LockStructureError,
    LockTooLargeError,
    SnapshotIdMismatchError,
    UnknownSourceError,
    UnknownTransformError,
    UnsafeNameError,
    UnsupportedLockVersionError,
)
from provsnap._core.model import validation_message
from provsnap._core.reader import (
    MAX_LOCK_SIZE,
    check_lock_ids,
    parse_lock_text,
    read_lock,
    require_sources,
    require_transforms,
)

BY_ID = {vector["id"]: vector for vector in load_vectors()}
MINIMAL: dict[str, Any] = BY_ID["lock-minimal-snapshot-id"]["input"]["lock"]
EXAMPLE: dict[str, Any] = BY_ID["lock-snapshot-id"]["input"]["lock"]


def _text(lock: object) -> bytes:
    return json.dumps(lock).encode()


NOT_UTF_8_AT_7 = (
    "the lock file is not UTF-8 text: the bytes are not well-formed UTF-8 at offset 7"
)


def _surrogate(code: str) -> str:
    return (
        f"a string of the lock file is invalid: U+{code} is a surrogate code"
        " point, not a Unicode scalar value"
    )


def test_a_lock_is_read_from_bytes() -> None:
    """Text is a defect in the caller, who reads the file as bytes."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        parse_lock_text(untyped("{}"))


def test_the_size_cap_is_64_mib() -> None:
    """A file of exactly the cap is read; one byte more is refused."""
    assert MAX_LOCK_SIZE == 67_108_864
    padded = b"{}" + b" " * (MAX_LOCK_SIZE - 2)
    assert parse_lock_text(padded) == {}
    with raises_exactly(
        LockTooLargeError, "the lock file has 67108865 bytes, and the cap is 67108864"
    ):
        parse_lock_text(padded + b" ")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            b"\xef\xbb\xbf{}",
            "the lock file is not UTF-8 text: the text starts with a byte-order mark",
        ),
        (
            b'{"a": "\xff"}',
            NOT_UTF_8_AT_7,
        ),
        (
            b'{"a": "\xed\xa0\x80"}',
            NOT_UTF_8_AT_7,
        ),
    ],
)
def test_the_text_is_utf_8_with_no_byte_order_mark(data: bytes, message: str) -> None:
    """An encoded surrogate is not well-formed UTF-8 either."""
    with raises_exactly(LockEncodingError, message):
        parse_lock_text(data)


@pytest.mark.parametrize(
    ("encoding", "offset"),
    [("utf-16-le", 0), ("utf-16-be", 0), ("utf-32-le", 0), ("utf-32-be", 2)],
)
def test_a_lock_in_utf_16_or_utf_32_with_its_mark_is_not_utf_8(
    encoding: str, offset: int
) -> None:
    """The reader never detects another encoding, as Python's `json` would."""
    data = ("\ufeff" + json.dumps(MINIMAL)).encode(encoding)
    assert json.loads(data) == MINIMAL
    with raises_exactly(
        LockEncodingError,
        "the lock file is not UTF-8 text: the bytes are not well-formed UTF-8 at"
        f" offset {offset}",
    ):
        read_lock(data)


@pytest.mark.parametrize(
    "encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"]
)
def test_a_lock_in_utf_16_or_utf_32_without_a_mark_is_not_json(encoding: str) -> None:
    """Its ASCII text is UTF-8 with `U+0000` between the characters."""
    data = json.dumps(MINIMAL).encode(encoding)
    assert json.loads(data) == MINIMAL
    assert "\x00" in data.decode()
    with raises_exactly(LockJsonError, "the lock file is not one JSON value"):
        read_lock(data)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"a": 1, "a": 1}', "the key 'a' occurs twice in one object"),
        ('{"a": 1, "\\u0061": 2}', "the key 'a' occurs twice in one object"),
        (
            '{"' + "k" * 50 + '": 1, "' + "k" * 50 + '": 1}',
            "the key '" + "k" * 40 + "...' occurs twice in one object",
        ),
        ('{"a": NaN}', "NaN is not JSON"),
        ('{"a": Infinity}', "Infinity is not JSON"),
        ('{"a": -Infinity}', "-Infinity is not JSON"),
        ('{"a": 1.0}', "a number in a lock is an integer, not 1.0"),
        ('{"a": 1e0}', "a number in a lock is an integer, not 1e0"),
        ('{"a": 1E5}', "a number in a lock is an integer, not 1E5"),
        ('{"a": -0.5}', "a number in a lock is an integer, not -0.5"),
        (
            '{"a": 1.' + "0" * 50 + "}",
            "a number in a lock is an integer, not 1." + "0" * 38 + "...",
        ),
        ('{"a": -1}', "a number in a lock has no sign: -1"),
        ('{"a": -0}', "a number in a lock has no sign: -0"),
        ('{"a": 9007199254740992}', "an integer in a lock is at most 2^53 - 1"),
        ('{"a": 10000000000000000}', "an integer in a lock is at most 2^53 - 1"),
        ('{"a": 1' + "0" * 5000 + "}", "an integer in a lock is at most 2^53 - 1"),
        ('{"a": 1e400}', "a number in a lock is an integer, not 1e400"),
        (
            '{"a": -9007199254740992}',
            "a number in a lock has no sign: -9007199254740992",
        ),
        (
            '{"a": -1' + "0" * 5000 + "}",
            "a number in a lock has no sign: -1" + "0" * 38 + "...",
        ),
        (
            '{"a": "\\ud800"}',
            _surrogate("D800"),
        ),
        (
            '{"\\udfff": 1}',
            _surrogate("DFFF"),
        ),
        (
            '[["\\udc00"]]',
            _surrogate("DC00"),
        ),
        ("[" * 33 + "]" * 33, "the JSON text nests more than 32 deep"),
        ("[" * 100_000 + "]" * 100_000, "the JSON text nests more than 32 deep"),
        (
            '{"a":' * 100_000 + "1" + "}" * 100_000,
            "the JSON text nests more than 32 deep",
        ),
        ("[" * 1_000_000, "the JSON text nests more than 32 deep"),
        ('{"a": 1} {}', "the lock file is not one JSON value"),
        ("{'a': 1}", "the lock file is not one JSON value"),
        ('// a comment\n{"a": 1}', "the lock file is not one JSON value"),
        ("", "the lock file is not one JSON value"),
        ('{"a": "\x01"}', "the lock file is not one JSON value"),
    ],
)
def test_the_text_is_restricted_json(text: str, message: str) -> None:
    """The text is one JSON value, under the six restrictions of strict reading."""
    with raises_exactly(LockJsonError, message):
        parse_lock_text(text.encode())


def _nested(depth: int) -> list[object]:
    value: list[object] = []
    for _ in range(depth - 1):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"a": 0}', {"a": 0}),
        ('{"a": 9007199254740991}', {"a": 9007199254740991}),
        ('{"a": "\\ud83d\\ude00"}', {"a": "\U0001f600"}),
        ('{"a": "\\ufeff"}', {"a": "\ufeff"}),
        (" \t\r\n[]\n", []),
        ("[" * 32 + "]" * 32, _nested(32)),
        ('{"b": 1, "a": {"b": 2}}', {"b": 1, "a": {"b": 2}}),
    ],
)
def test_restricted_json_that_is_read(text: str, value: object) -> None:
    """Integers in range, a surrogate pair, `U+FEFF` in a value, 32 levels."""
    assert parse_lock_text(text.encode()) == value


def _with(**members: object) -> dict[str, Any]:
    return {**MINIMAL, **members}


@pytest.mark.parametrize(
    "value",
    [
        [],
        "lock",
        {},
        _with(lock_version="1"),
        _with(lock_version=True),
        _with(lock_version=None),
    ],
)
def test_the_value_is_an_object_with_an_integer_version(value: object) -> None:
    """Anything else is a structure error, never a version error."""
    with raises_exactly(
        LockStructureError, "a lock is a JSON object whose lock_version is an integer"
    ):
        check_lock_ids(untyped(value))


@pytest.mark.parametrize("version", [0, 2, 10])
def test_another_version_is_unsupported(version: int) -> None:
    """Only lock version 1 is read."""
    with raises_exactly(
        UnsupportedLockVersionError,
        f"lock_version {version} is not a version that this reader reads: only 1",
    ):
        check_lock_ids(_with(lock_version=version))


IDS_NEED = (
    "a lock has the objects content and licensing, and the members snapshot_id"
    " and licensing_id"
)


@pytest.mark.parametrize(
    "value",
    [
        _with(content=[]),
        _with(licensing="x"),
        {k: v for k, v in MINIMAL.items() if k != "content"},
        {k: v for k, v in MINIMAL.items() if k != "licensing"},
        {k: v for k, v in MINIMAL.items() if k != "snapshot_id"},
        {k: v for k, v in MINIMAL.items() if k != "licensing_id"},
    ],
)
def test_the_ids_need_their_members(value: dict[str, Any]) -> None:
    """The two sections are objects and the two IDs are present."""
    with raises_exactly(LockStructureError, IDS_NEED):
        check_lock_ids(untyped(value))


@pytest.mark.parametrize(
    "stated",
    ["sha256:" + "0" * 64, None, 1, MINIMAL["snapshot_id"].upper()],
)
def test_the_snapshot_id_is_the_digest_of_content(stated: object) -> None:
    """A value that is not a string fails this check too."""
    expected = snapshot_id(MINIMAL["content"])
    with raises_exactly(
        SnapshotIdMismatchError,
        f"snapshot_id is not the digest of content, which is {expected}",
    ):
        check_lock_ids(_with(snapshot_id=stated))


@pytest.mark.parametrize("stated", ["sha256:" + "0" * 64, None, []])
def test_the_licensing_id_is_the_digest_of_licensing(stated: object) -> None:
    """Checked after the snapshot ID."""
    expected = licensing_id(MINIMAL["licensing"])
    with raises_exactly(
        LicensingIdMismatchError,
        f"licensing_id is not the digest of licensing, which is {expected}",
    ):
        check_lock_ids(_with(licensing_id=stated))


def test_the_ids_are_checked_before_the_structure() -> None:
    """A wrong ID is reported before an unknown member of content."""
    lock = _with(content={**MINIMAL["content"], "extra": 1})
    with raises_exactly(
        SnapshotIdMismatchError,
        "snapshot_id is not the digest of content, which is"
        f" {snapshot_id(lock['content'])}",
    ):
        read_lock(_text(lock))
    lock["snapshot_id"] = snapshot_id(lock["content"])
    with raises_exactly(
        LockStructureError, "content.extra: Extra inputs are not permitted"
    ):
        read_lock(_text(lock))


def test_the_version_is_checked_before_the_ids() -> None:
    """An unknown version is reported whatever the IDs are."""
    with raises_exactly(
        UnsupportedLockVersionError,
        "lock_version 2 is not a version that this reader reads: only 1",
    ):
        read_lock(_text(_with(lock_version=2, snapshot_id="x")))


def _named(name: str) -> dict[str, Any]:
    lock = json.loads(_text(EXAMPLE))
    lock["content"]["artifacts"][0]["name"] = name
    return lock


def test_the_filename_rules_are_checked_after_both_ids() -> None:
    """A stale ID is reported before a name that is no filename."""
    lock = _named("..")
    with raises_exactly(
        SnapshotIdMismatchError,
        "snapshot_id is not the digest of content, which is"
        f" {snapshot_id(lock['content'])}",
    ):
        read_lock(_text(lock))
    lock["snapshot_id"] = snapshot_id(lock["content"])
    lock["licensing_id"] = "sha256:" + "0" * 64
    with raises_exactly(
        LicensingIdMismatchError,
        "licensing_id is not the digest of licensing, which is"
        f" {EXAMPLE['licensing_id']}",
    ):
        read_lock(_text(lock))
    lock["licensing_id"] = EXAMPLE["licensing_id"]
    with raises_exactly(
        UnsafeNameError,
        "lock: content.artifacts[0].name: '..' names a directory and is not a filename",
    ):
        read_lock(_text(lock))


def test_no_id_covers_the_name_of_the_retrieval_manifest() -> None:
    """Only the filename rules see it."""
    lock = json.loads(_text(EXAMPLE))
    lock["context"]["retrieval_manifest"]["name"] = "../../x"
    with raises_exactly(
        UnsafeNameError,
        "lock: context.retrieval_manifest.name: '../../x' is not a filename, which"
        " is 1 to 255 printable ASCII characters with no space, /, or backslash",
    ):
        read_lock(_text(lock))


def test_the_minimal_lock_is_read() -> None:
    """Its layout and its member order do not matter."""
    lock = read_lock(json.dumps(MINIMAL, indent=4, sort_keys=True).encode())
    assert lock.snapshot_id == MINIMAL["snapshot_id"]
    assert lock == read_lock(_text(MINIMAL))


def test_the_lock_example_is_read() -> None:
    """A complete lock, with all three built-in sources."""
    lock = read_lock(_text(EXAMPLE))
    assert [source.id for source in lock.content.sources] == [
        "chembl",
        "pubchem",
        "rcsb",
    ]


def test_a_fetch_needs_every_source() -> None:
    """A source with no adapter is refused, named, in the lock's order."""
    lock = read_lock(_text(EXAMPLE))
    require_sources(lock, ["rcsb", "pubchem", "chembl", "uniprot"])
    with raises_exactly(
        UnknownSourceError, "no adapter for the source pubchem is installed"
    ):
        require_sources(lock, ["chembl"])
    with raises_exactly(
        UnknownSourceError, "no adapter for the source chembl is installed"
    ):
        require_sources(lock, iter(()))


def test_a_derived_lock_needs_no_source() -> None:
    """A derived lock has no source to fetch."""
    require_sources(read_lock(_text(MINIMAL)), [])


def test_re_deriving_needs_every_transform_and_version() -> None:
    """An unknown version is refused like an unknown transform."""
    lock = read_lock(_text(BY_ID["lock-derived-window"]["input"]["lock"]))
    require_transforms(lock, [("provsnap.window", 1)])
    with raises_exactly(
        UnknownTransformError,
        "provsnap.window version 1, which made chembl.egfr_activities, is not"
        " implemented; the lock was written by provsnap 0.1.0",
    ):
        require_transforms(
            lock, [("provsnap.window", 2), ("provsnap.license_filter", 1)]
        )


def test_re_deriving_a_lock_with_no_record_set_needs_nothing() -> None:
    """The minimal lock has no transform."""
    require_transforms(read_lock(_text(MINIMAL)), [])


def test_a_key_of_40_characters_is_shown_whole() -> None:
    """Only a longer key or token is cut short."""
    key = "k" * 40
    with raises_exactly(LockJsonError, f"the key '{key}' occurs twice in one object"):
        parse_lock_text(f'{{"{key}": 1, "{key}": 1}}'.encode())


def test_a_read_lock_is_hashable_and_cannot_change() -> None:
    """Every member is frozen, so the IDs that were checked stay true."""
    first = read_lock(_text(EXAMPLE))
    second = read_lock(json.dumps(EXAMPLE, indent=1).encode())
    assert first == second
    assert hash(first) == hash(second)
    assert len({first, second}) == 1
    entry = first.licensing.record_sets[0]
    with pytest.raises(TypeError):
        untyped(entry.licenses)["CC0-1.0"] = 5
    query = untyped(first.content.sources[0]).select.options.queries[0]
    with pytest.raises(TypeError):
        untyped(query.columns[0])["type"] = "string"
    with pytest.raises(AttributeError):
        untyped(first.content.parents).append("x")
    foreign = read_lock(_text(BY_ID["lock-unknown-source"]["input"]["lock"]))
    options = untyped(foreign.content.sources[0]).select.options
    with pytest.raises(TypeError):
        options["reviewed_only"] = False
    with pytest.raises(AttributeError):
        options["fields"].append("x")
    assert hash(foreign) == hash(
        read_lock(_text(BY_ID["lock-unknown-source"]["input"]["lock"]))
    )


def _invalid_copy(copy: Callable[[], object], message: str) -> None:
    with pytest.raises(ValidationError) as caught:
        copy()
    assert type(caught.value) is ValidationError
    assert validation_message(caught.value, "copy") == message


def test_a_copy_of_a_lock_is_validated() -> None:
    """`model_copy` checks its result as a new lock is checked."""
    lock = read_lock(_text(EXAMPLE))
    assert lock.model_copy() == lock
    assert lock.model_copy(deep=True) == lock
    other = read_lock(_text(MINIMAL))
    _invalid_copy(
        lambda: lock.model_copy(update={"content": other.content}),
        "copy: licensing.record_sets must name the record sets of content, in the"
        " same order",
    )
    _invalid_copy(
        lambda: lock.content.model_copy(update={"name": "Not A Name"}),
        "name: String should match pattern '^[a-z0-9][a-z0-9._-]{0,63}$'",
    )
    _invalid_copy(
        lambda: lock.model_copy(update={"lock_version": 2}),
        "lock_version: Input should be 1",
    )
    source = lock.content.sources[0]
    _invalid_copy(
        lambda: source.model_copy(update={"id": "pubchem"}),
        "id: Input should be 'chembl'",
    )
    assert source.model_copy(update={"id": source.id}) == source
