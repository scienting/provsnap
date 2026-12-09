# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the retrieval manifest, `provsnap._core.manifest`.

A run lists every blob it read, one canonical JSON object per line, sorted by
`raw_sha256` and then by URL. The strict reader refuses any file that breaks a
rule, with an `IntegrityError` whose message names the line and never a byte
of it. The tests open no file.
"""

import hashlib

import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.adapters import (
    ContentEncoding,
    PlannedRequest,
    ResponseClass,
    Retrieved,
)
from provsnap._core.canonical import MAX_INTEGER, canonical_json
from provsnap._core.errors import IntegrityError, InternalError
from provsnap._core.lock import RetrievalManifest
from provsnap._core.manifest import (
    ManifestKind,
    ManifestRow,
    manifest_bytes,
    manifest_row,
    read_manifest,
)

LOW = "sha256:" + "0" * 64
HIGH = "sha256:" + "f" * 64
STARTED = "2026-12-07T10:00:00Z"
FINISHED = "2026-12-07T10:00:01Z"
CANARY = "canary-7f3a9c"
NOT_A_FILE_NAME = (
    "an artifact's name is a filename: 1 to 255 printable ASCII characters with"
    " no space, /, or backslash, and neither . nor .."
)


def row(**changes: object) -> ManifestRow:
    """Build a row of an observed artifact, with some members changed.

    Args:
        **changes: The members to change, by name.

    Returns:
        The row.
    """
    members: dict[str, object] = {
        "source": "fixture",
        "kind": "observed",
        "url": "https://fixtures.provsnap.invalid/notes.json?key=REDACTED",
        "raw_sha256": LOW,
        "content_sha256": HIGH,
        "size": 12,
        "content_encoding": "identity",
        "artifact": None,
        "started_at": STARTED,
        "finished_at": FINISHED,
    }
    members.update(changes)
    return ManifestRow.model_validate(members)


def line(**changes: object) -> bytes:
    """Return a row's canonical line and its linefeed.

    Args:
        **changes: The members to change, by name.

    Returns:
        The line.
    """
    return row(**changes).line() + b"\n"


def reference(data: bytes, rows: int) -> RetrievalManifest:
    """Build what a lock records of a manifest.

    Args:
        data: The manifest's bytes.
        rows: The row count that the lock records.

    Returns:
        The lock's `retrieval_manifest`.
    """
    return RetrievalManifest(
        name="retrieval-run.jsonl",
        rows=rows,
        sha256="sha256:" + hashlib.sha256(data).hexdigest(),
    )


def test_a_row_is_one_canonical_json_object() -> None:
    """Members sorted, no space, the enums as their strings."""
    assert row().line() == (
        b'{"artifact":null,"content_encoding":"identity","content_sha256":"'
        + HIGH.encode()
        + b'","finished_at":"2026-12-07T10:00:01Z","kind":"observed",'
        b'"raw_sha256":"'
        + LOW.encode()
        + b'","size":12,"source":"fixture","started_at":"2026-12-07T10:00:00Z",'
        b'"url":"https://fixtures.provsnap.invalid/notes.json?key=REDACTED"}'
    )


def test_a_row_holds_its_members_as_their_types() -> None:
    """The kind and the encoding are their enums."""
    pinned = row(kind="pinned", artifact="items.json.gz", content_encoding="gzip")
    assert pinned.kind is ManifestKind.PINNED
    assert pinned.content_encoding is ContentEncoding.GZIP


def test_rows_are_sorted_by_raw_digest_then_url_then_bytes() -> None:
    """Every row is kept, two equal ones included."""
    rows = [
        row(raw_sha256=HIGH, url="https://a.example/1"),
        row(url="https://b.example/1"),
        row(url="https://a.example/2", size=2),
        row(url="https://a.example/2", size=1),
        row(url="https://b.example/1"),
    ]
    data = manifest_bytes(rows)
    assert data.splitlines() == [
        line(url="https://a.example/2", size=1)[:-1],
        line(url="https://a.example/2", size=2)[:-1],
        line(url="https://b.example/1")[:-1],
        line(url="https://b.example/1")[:-1],
        line(raw_sha256=HIGH, url="https://a.example/1")[:-1],
    ]
    assert data.endswith(b"}\n")
    assert manifest_bytes(reversed(rows)) == data


def test_no_row_gives_an_empty_file() -> None:
    """A run that read nothing has no line."""
    assert manifest_bytes([]) == b""
    assert read_manifest(b"") == ()
    assert read_manifest(b"", reference(b"", 0)) == ()


def test_the_reader_gives_back_the_rows_in_the_files_order() -> None:
    """What the writer wrote, the reader reads, with the lock's digest and count."""
    rows = [row(raw_sha256=HIGH), row(), row(kind="planning")]
    data = manifest_bytes(rows)
    read = read_manifest(data, reference(data, 3))
    assert read == (row(), row(kind="planning"), row(raw_sha256=HIGH))


PRINTABLE = st.text(st.characters(min_codepoint=0x21, max_codepoint=0x7E), min_size=1)
DIGESTS = st.from_regex(r"sha256:[0-9a-f]{64}", fullmatch=True)


@given(
    st.lists(
        st.builds(
            row,
            url=PRINTABLE,
            raw_sha256=DIGESTS,
            size=st.integers(0, MAX_INTEGER),
            kind=st.sampled_from(["observed", "planning"]),
        ),
        max_size=8,
    )
)
def test_any_rows_survive_a_round_trip(rows: list[ManifestRow]) -> None:
    """The order of the rows given never matters."""
    data = manifest_bytes(rows)
    assert manifest_bytes(read_manifest(data)) == data
    assert sorted(read_manifest(data), key=lambda one: one.line()) == sorted(
        rows, key=lambda one: one.line()
    )


def retrieved(request: PlannedRequest | None, body: bytes | None = b"{}") -> Retrieved:
    """Build what a context returns for a read.

    Args:
        request: The planned request, or `None` for a read outside a plan.
        body: The body of an API response, or `None` for a file.

    Returns:
        The retrieved artifact.
    """
    return Retrieved(
        request=request,
        shown_url="https://fixtures.provsnap.invalid/x?k=REDACTED",
        raw_sha256=LOW,
        content_sha256=HIGH,
        size=3,
        content_encoding=ContentEncoding.GZIP,
        body=body,
    )


PINNED = PlannedRequest(
    url="https://fixtures.provsnap.invalid/items.json.gz",
    response_class=ResponseClass.FILE,
    normalized=True,
    artifact="items.json.gz",
)
OBSERVED = PlannedRequest(
    url="https://fixtures.provsnap.invalid/notes.json",
    response_class=ResponseClass.API,
    normalized=True,
)


@pytest.mark.parametrize(
    ("read", "planning", "kind", "artifact"),
    [
        (retrieved(PINNED, None), False, ManifestKind.PINNED, "items.json.gz"),
        (retrieved(OBSERVED), False, ManifestKind.OBSERVED, None),
        (retrieved(None), False, ManifestKind.OBSERVED, None),
        (retrieved(None), True, ManifestKind.PLANNING, None),
        (retrieved(PINNED, None), True, ManifestKind.PLANNING, None),
    ],
    ids=["pinned", "observed", "outside-a-plan", "planning", "planning-a-file"],
)
def test_a_reads_kind_follows_its_phase_and_its_request(
    read: Retrieved,
    planning: bool,  # noqa: FBT001 - a parametrized flag
    kind: ManifestKind,
    artifact: str | None,
) -> None:
    """A planning read is one by its phase; a planned one by its artifact."""
    made = manifest_row(
        "fixture", read, planning=planning, started_at=STARTED, finished_at=FINISHED
    )
    assert made == row(
        kind=kind,
        artifact=artifact,
        url="https://fixtures.provsnap.invalid/x?k=REDACTED",
        size=3,
        content_encoding="gzip",
    )


def test_a_row_that_breaks_a_rule_is_misuse() -> None:
    """The engine builds each row from what it read and its clock."""
    message = (
        "a retrieval manifest's row.started_at: String should match pattern"
        " '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'"
    )
    with raises_exactly(InternalError, message):
        manifest_row(
            "fixture",
            retrieved(None),
            planning=True,
            started_at="2026-12-07 10:00:00",
            finished_at=FINISHED,
        )


def test_a_manifest_is_bytes() -> None:
    """Text is refused as misuse."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        read_manifest(untyped(""))


def test_a_manifest_whose_digest_is_not_the_locks_is_refused() -> None:
    """The digest is checked first, whatever the bytes are."""
    data = manifest_bytes([row()])
    message = "the retrieval manifest's SHA-256 is not the one that its lock records"
    with raises_exactly(IntegrityError, message):
        read_manifest(data + b"x", reference(data, 1))


def test_a_manifest_whose_row_count_is_not_the_locks_is_refused() -> None:
    """The lock records the number of lines."""
    data = manifest_bytes([row(), row()])
    message = "the retrieval manifest has 2 rows, and its lock records 3"
    with raises_exactly(IntegrityError, message):
        read_manifest(data, reference(data, 3))


def test_a_last_line_without_a_line_feed_is_refused() -> None:
    """Every line ends with a linefeed."""
    message = "the retrieval manifest's last line does not end with a linefeed"
    with raises_exactly(IntegrityError, message):
        read_manifest(manifest_bytes([row()])[:-1])


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (b"\n", "lock.invalid_json"),
        (b"[\n", "lock.invalid_json"),
        (b'{"a":1,"a":1}\n', "lock.invalid_json"),
        (b'{"size":1.0}\n', "lock.invalid_json"),
        (b'{"size":-1}\n', "lock.invalid_json"),
        (b'{"size":NaN}\n', "lock.invalid_json"),
        (b'{"url":"\xff"}\n', "lock.invalid_encoding"),
        (b'\xef\xbb\xbf{"size":1}\n', "lock.invalid_encoding"),
        (b"[" * 40 + b"]" * 40 + b"\n", "lock.invalid_json"),
    ],
    ids=[
        "empty",
        "truncated",
        "repeated-key",
        "fraction",
        "negative",
        "nan",
        "not-utf-8",
        "byte-order-mark",
        "too-deep",
    ],
)
def test_a_line_that_is_not_strict_json_is_refused_by_its_code(
    text: bytes, code: str
) -> None:
    """The message names the line and the condition, never the line's text."""
    message = (
        f"line 2 of the retrieval manifest is not JSON as a lock's text is read: {code}"
    )
    with raises_exactly(IntegrityError, message):
        read_manifest(line() + text)


@pytest.mark.parametrize(
    "text",
    [
        b'{"a": 1}',
        b'{"b":1,"a":2}',
        b'{"a":"\\u0041"}',
        b'{"a":1} ',
    ],
    ids=["space", "order", "escape", "trailing-space"],
)
def test_a_line_that_is_not_canonical_is_refused(text: bytes) -> None:
    """Each line equals its canonical form byte for byte."""
    message = "line 1 of the retrieval manifest is not in canonical form"
    with raises_exactly(IntegrityError, message):
        read_manifest(text + b"\n")


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        (
            {"kind": "pinned"},
            "row: a row names an artifact exactly when its kind is pinned",
        ),
        (
            {"artifact": "x.gz"},
            "row: a row names an artifact exactly when its kind is pinned",
        ),
        ({"kind": "pinned", "artifact": ".."}, f"row: {NOT_A_FILE_NAME}"),
        ({"kind": "pinned", "artifact": "a/b"}, f"row: {NOT_A_FILE_NAME}"),
        (
            {"kind": "fetched"},
            "row.kind: Input should be an instance of ManifestKind",
        ),
        (
            {"content_encoding": "br"},
            "row.content_encoding: Input should be an instance of ContentEncoding",
        ),
        (
            {"url": f"https://x.example/?key={CANARY} x"},
            "row.url: String should match pattern '^[\\x21-\\x7e]+$'",
        ),
        ({"size": "12"}, "row.size: Input should be a valid integer"),
        (
            {"source": "Fixture"},
            "row.source: String should match pattern '^[a-z][a-z0-9_]{0,31}$'",
        ),
        (
            {"finished_at": "2026-02-30T00:00:00Z"},
            "row.finished_at: names no real date and time",
        ),
        ({"extra": 1}, "row: a member is not one of the ten of a row"),
        (
            {"extra": 1, "more": 2},
            "row: a member is not one of the ten of a row (and 1 more)",
        ),
    ],
    ids=[
        "pinned-without-artifact",
        "artifact-not-pinned",
        "dot-dot",
        "slash",
        "kind",
        "encoding",
        "url",
        "size",
        "source",
        "timestamp",
        "extra",
        "two-extra",
    ],
)
def test_a_line_that_breaks_a_rule_of_a_row_is_refused(
    changes: dict[str, object], problem: str
) -> None:
    """Each member is checked, and the message never quotes the value."""
    members = row().model_dump(mode="json") | changes
    text = _canonical(members)
    message = f"line 1 of the retrieval manifest breaks a rule of a row: {problem}"
    with raises_exactly(IntegrityError, message):
        read_manifest(text + b"\n")


def test_a_line_that_is_no_object_is_refused() -> None:
    """A row is an object."""
    message = (
        "line 1 of the retrieval manifest breaks a rule of a row: row: Input should"
        " be a valid dictionary or instance of ManifestRow"
    )
    with raises_exactly(IntegrityError, message):
        read_manifest(b"[]\n")


def test_a_missing_member_is_counted() -> None:
    """The first failure is named, and the others are counted."""
    members = row().model_dump(mode="json")
    del members["url"], members["size"]
    message = (
        "line 1 of the retrieval manifest breaks a rule of a row: row.url: Field"
        " required (and 1 more)"
    )
    with raises_exactly(IntegrityError, message):
        read_manifest(_canonical(members) + b"\n")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"raw_sha256": HIGH}, {"raw_sha256": LOW}),
        ({"url": "https://b.example/"}, {"url": "https://a.example/"}),
        ({"size": 2}, {"size": 1}),
    ],
    ids=["digest", "url", "bytes"],
)
def test_lines_out_of_order_are_refused(
    first: dict[str, object], second: dict[str, object]
) -> None:
    """The order is by digest, then URL, then the line's bytes."""
    message = (
        "line 2 of the retrieval manifest is out of order: rows are sorted by"
        " raw_sha256, then by url, then by their bytes"
    )
    with raises_exactly(IntegrityError, message):
        read_manifest(line(**first) + line(**second))


def test_a_message_never_shows_a_byte_of_the_line() -> None:
    """A secret in a URL that breaks a rule stays out of the message."""
    members = row().model_dump(mode="json") | {"url": f"{CANARY} "}
    with pytest.raises(IntegrityError) as caught:
        read_manifest(_canonical(members) + b"\n")
    assert CANARY not in str(caught.value)


def test_a_message_never_shows_a_key_of_the_line() -> None:
    """A member that a row does not have is not named by its key."""
    members = row().model_dump(mode="json") | {f"\x1b[31m{CANARY}": 1}
    message = (
        "line 1 of the retrieval manifest breaks a rule of a row: row: a member is"
        " not one of the ten of a row"
    )
    with raises_exactly(IntegrityError, message):
        read_manifest(_canonical(members) + b"\n")


def _canonical(members: dict[str, object]) -> bytes:
    # The canonical JSON of a JSON object that may break a row's rules.
    return canonical_json(untyped(members))
