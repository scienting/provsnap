# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the fixture's response schemas, `provsnap.sources.fixture.responses`.

Each reader accepts the shipped data, and refuses a response that breaks its
schema with a typed error, its exact message, and the upstream origin, so
that the run would end with exit code 6 (ADR 0068). No message holds a value
of the response: each test plants a canary where a value would be echoed.
"""

import datetime as dt
import gzip
import json
from collections.abc import Callable

import pytest
from unit.sources.fake_context import shipped_answers

from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.dates import Precision
from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    DuplicateKeyError,
    FloatNotFiniteError,
    IntegerOutOfDomainError,
    InvalidDateError,
    InvalidGzipError,
    InvalidRecordValueError,
    InvalidUnicodeError,
    NestingTooDeepError,
    Origin,
    TypeMismatchError,
    exit_code,
)
from provsnap.sources.fixture.adapter import (
    LISTING_URL,
    NOTES_URL,
    index_url,
    items_url,
)
from provsnap.sources.fixture.responses import (
    ItemsFile,
    ListedRelease,
    PublicDate,
    read_index,
    read_items,
    read_listing,
    read_notes,
)

CANARY = "canary7f3a"
ANSWERS = shipped_answers()
LISTING = json.loads(ANSWERS[LISTING_URL])
INDEX = json.loads(ANSWERS[index_url("2026.1")])
NOTES = json.loads(ANSWERS[NOTES_URL])
ITEMS_TEXT = gzip.decompress(ANSWERS[items_url("2026.1")]).decode()
ITEM = json.loads(ITEMS_TEXT.split("\n")[0])
LARGE = 1 << 20


def _json(value: object) -> bytes:
    return json.dumps(value).encode()


def _replaced(value: dict[str, object], **members: object) -> dict[str, object]:
    return {**value, **members}


def _renamed(value: dict[str, object], old: str, new: str) -> dict[str, object]:
    return {new if key == old else key: member for key, member in value.items()}


def _without(value: dict[str, object], name: str) -> dict[str, object]:
    return {key: member for key, member in value.items() if key != name}


def _items(*lines: str) -> list[bytes]:
    return [gzip.compress("".join(lines).encode(), mtime=0)]


def _line(**members: object) -> str:
    return json.dumps(_replaced(ITEM, **members)) + "\n"


def test_the_shipped_listing_is_read() -> None:
    """Two releases, in the listing's order, and the state marker."""
    listing = read_listing(ANSWERS[LISTING_URL])
    assert listing.releases == (
        ListedRelease(release="2026.1", date="2026-03-02"),
        ListedRelease(release="2026.2", date="2026-09-01"),
    )
    assert listing.state == "serial 2"


def test_the_shipped_indexes_are_read() -> None:
    """Each release's IDs, its removed IDs, and its items file's declared sizes."""
    first = read_index(ANSWERS[index_url("2026.1")])
    second = read_index(ANSWERS[index_url("2026.2")])
    assert first.ids == {"a001", "a002", "a003", "a004"}
    assert first.removed == {"a000"}
    assert second.ids == {"a001", "a002", "a004", "a005"}
    assert second.removed == {"a000", "a003"}
    for release, index in (("2026.1", first), ("2026.2", second)):
        packed = ANSWERS[items_url(release)]
        assert index.items == ItemsFile(
            size=len(packed), unpacked=len(gzip.decompress(packed))
        )


def test_the_shipped_items_are_read_with_their_precision() -> None:
    """A day, a month, a year, and null give their precisions and first days."""
    packed = ANSWERS[items_url("2026.1")]
    unpacked = len(gzip.decompress(packed))
    items = read_items([packed[:5], packed[5:]], unpacked)
    assert [item.id for item in items] == ["a001", "a002", "a003", "a004"]
    assert [item.first_public for item in items] == [
        PublicDate(day=_day("2025-06-14"), precision=Precision.DAY),
        PublicDate(day=_day("2025-07-01"), precision=Precision.MONTH),
        PublicDate(day=_day("2024-01-01"), precision=Precision.YEAR),
        PublicDate(day=None, precision=Precision.UNKNOWN),
    ]
    assert [item.mass for item in items] == [18.015, None, 44.009, 1.008]
    assert [item.tags for item in items] == [
        ("liquid", "polar"),
        (),
        ("gas",),
        ("gas", "light"),
    ]
    assert [item.comment for item in items] == [None, "mass not measured", None, None]
    assert [item.revision for item in items] == [1, 1, 2, 1]


def _day(text: str) -> dt.date:
    return dt.date.fromisoformat(text)


def test_the_shipped_notes_keep_control_and_bidirectional_characters() -> None:
    """U+001B, U+000D, U+0007, U+202E, and U+2066 come through unchanged."""
    notes = read_notes(ANSWERS[NOTES_URL])
    assert [note.id for note in notes] == ["a001", "a002", "a004", "a005"]
    text = "".join(note.text for note in notes)
    for character in ("\x1b", "\r", "\x07", "\u202e", "\u2066"):
        assert character in text


def test_an_item_mass_given_as_an_integer_is_a_float() -> None:
    """A number token without a fraction is a mass all the same."""
    (item,) = read_items(_items(_line(mass=12)), LARGE)
    assert item.mass == 12.0
    assert type(item.mass) is float


def test_an_empty_items_file_holds_no_item() -> None:
    """Content with no line is a release with no items."""
    assert read_items(_items(), 0) == ()


Case = tuple[Callable[[], object], type[DataError], str]

LISTING_CASES: dict[str, Case] = {
    "renamed-member": (
        lambda: read_listing(_json(_renamed(LISTING, "state", CANARY))),
        ColumnMismatchError,
        "the release listing has a member that its schema does not name",
    ),
    "missing-member": (
        lambda: read_listing(_json(_without(LISTING, "state"))),
        ColumnMismatchError,
        "the release listing lacks the member state",
    ),
    "renamed-release-member": (
        lambda: read_listing(
            _json(
                _replaced(
                    LISTING,
                    releases=[_renamed(LISTING["releases"][0], "date", "day")],
                )
            )
        ),
        ColumnMismatchError,
        "release 1 of the release listing has a member that its schema does not name",
    ),
    "not-an-object": (
        lambda: read_listing(_json([CANARY])),
        TypeMismatchError,
        "the release listing is not a JSON object",
    ),
    "releases-not-an-array": (
        lambda: read_listing(_json(_replaced(LISTING, releases={}))),
        TypeMismatchError,
        "the release listing's releases are not a JSON array",
    ),
    "no-release": (
        lambda: read_listing(_json(_replaced(LISTING, releases=[]))),
        InvalidRecordValueError,
        "the release listing lists no release",
    ),
    "bad-release": (
        lambda: read_listing(
            _json(
                _replaced(
                    LISTING, releases=[{"date": "2026-01-01", "release": f".{CANARY}"}]
                )
            )
        ),
        InvalidRecordValueError,
        (
            "release 1 of the release listing's release is not 1 to 64 letters,"
            " digits, '.', '_', or '-' that start with a letter or digit"
        ),
    ),
    "repeated-release": (
        lambda: read_listing(
            _json(
                _replaced(
                    LISTING,
                    releases=[LISTING["releases"][0], LISTING["releases"][0]],
                )
            )
        ),
        InvalidRecordValueError,
        "release 2 of the release listing repeats the identifier of an earlier release",
    ),
    "release-not-a-string": (
        lambda: read_listing(
            _json(_replaced(LISTING, releases=[{"date": "2026-01-01", "release": 1}]))
        ),
        TypeMismatchError,
        "release 1 of the release listing's release is not a string",
    ),
    "malformed-date": (
        lambda: read_listing(
            _json(_replaced(LISTING, releases=[{"date": CANARY, "release": "r1"}]))
        ),
        InvalidDateError,
        (
            "release 1 of the release listing's date is not a date string of the form"
            " YYYY-MM-DD"
        ),
    ),
    "impossible-date": (
        lambda: read_listing(
            _json(_replaced(LISTING, releases=[{"date": "2026-02-30", "release": "r"}]))
        ),
        InvalidDateError,
        (
            "release 1 of the release listing's date names no day from 0001-01-01 to"
            " 9999-12-31"
        ),
    ),
    "state-not-printable": (
        lambda: read_listing(_json(_replaced(LISTING, state=f"{CANARY}\n"))),
        InvalidRecordValueError,
        "the release listing's state is not 1 to 255 printable ASCII characters",
    ),
    "state-not-a-string": (
        lambda: read_listing(_json(_replaced(LISTING, state=2))),
        TypeMismatchError,
        "the release listing's state is not a string",
    ),
    "surrogate": (
        lambda: read_listing(
            _json(_replaced(LISTING, state="x")).replace(b'"x"', b'"\\ud800"')
        ),
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ),
    "not-utf-8": (
        lambda: read_listing(b"\xff" + CANARY.encode()),
        InvalidUnicodeError,
        "the bytes are not well-formed UTF-8 at offset 0",
    ),
    "not-json": (
        lambda: read_listing(CANARY.encode()),
        TypeMismatchError,
        "the release listing is not JSON",
    ),
    "nan": (
        lambda: read_listing(b'{"releases": NaN}'),
        TypeMismatchError,
        "the release listing is not JSON: NaN and Infinity are not JSON values",
    ),
    "duplicate-key": (
        lambda: read_listing(b'{"state": "a", "state": "b"}'),
        DuplicateKeyError,
        "an object of the release listing has one key twice",
    ),
    "too-deep": (
        lambda: read_listing(b"[" * 33 + b"]" * 33),
        NestingTooDeepError,
        "the JSON text nests more than 32 deep",
    ),
}

INDEX_CASES: dict[str, Case] = {
    "renamed-member": (
        lambda: read_index(_json(_renamed(INDEX, "removed", CANARY))),
        ColumnMismatchError,
        "the release index has a member that its schema does not name",
    ),
    "missing-member": (
        lambda: read_index(_json(_without(INDEX, "ids"))),
        ColumnMismatchError,
        "the release index lacks the member ids",
    ),
    "ids-not-an-array": (
        lambda: read_index(_json(_replaced(INDEX, ids=CANARY))),
        TypeMismatchError,
        "the release index's ids are not a JSON array",
    ),
    "bad-id": (
        lambda: read_index(_json(_replaced(INDEX, ids=["a001", CANARY]))),
        InvalidRecordValueError,
        "entry 2 of the release index's ids is not a fixture ID: four of a-z and 0-9",
    ),
    "repeated-id": (
        lambda: read_index(_json(_replaced(INDEX, removed=["a000", "a000"]))),
        InvalidRecordValueError,
        "entry 2 of the release index's removed IDs repeats an earlier ID",
    ),
    "present-and-removed": (
        lambda: read_index(_json(_replaced(INDEX, removed=["a001"]))),
        InvalidRecordValueError,
        "the release index lists an ID both as present and as removed",
    ),
    "items-lacks-a-size": (
        lambda: read_index(_json(_replaced(INDEX, items={"size": 1}))),
        ColumnMismatchError,
        "the release index's items lacks the member unpacked",
    ),
    "negative-size": (
        lambda: read_index(_json(_replaced(INDEX, items={"size": -1, "unpacked": 1}))),
        InvalidRecordValueError,
        f"the release index's items' size is not from 0 to {MAX_INTEGER}",
    ),
    "fractional-size": (
        lambda: read_index(_json(_replaced(INDEX, items={"size": 1.5, "unpacked": 1}))),
        TypeMismatchError,
        "the release index's items' size is not an integer",
    ),
    "size-out-of-domain": (
        lambda: read_index(
            _json(_replaced(INDEX, items={"size": 1, "unpacked": MAX_INTEGER + 1}))
        ),
        IntegerOutOfDomainError,
        "an integer lies outside the domain -(2^53 - 1) to 2^53 - 1",
    ),
}

ITEM_CASES: dict[str, Case] = {
    "renamed-member": (
        lambda: read_items(
            _items(json.dumps(_renamed(ITEM, "mass", CANARY)) + "\n"), LARGE
        ),
        ColumnMismatchError,
        "line 1 of the items file has a member that its schema does not name",
    ),
    "missing-member": (
        lambda: read_items(_items(json.dumps(_without(ITEM, "tags")) + "\n"), LARGE),
        ColumnMismatchError,
        "line 1 of the items file lacks the member tags",
    ),
    "line-not-an-object": (
        lambda: read_items(_items(_line(), "[]\n"), LARGE),
        TypeMismatchError,
        "line 2 of the items file is not a JSON object",
    ),
    "empty-line": (
        lambda: read_items(_items(_line(), "\n"), LARGE),
        TypeMismatchError,
        "line 2 of the items file is not JSON",
    ),
    "no-final-line-feed": (
        lambda: read_items(_items(_line().rstrip("\n")), LARGE),
        TypeMismatchError,
        "the items file does not end with a newline",
    ),
    "mass-not-a-number": (
        lambda: read_items(_items(_line(mass=CANARY)), LARGE),
        TypeMismatchError,
        "line 1 of the items file's mass is not a number or null",
    ),
    "mass-overflows": (
        lambda: read_items(_items(_line().replace("18.015", "1e400")), LARGE),
        FloatNotFiniteError,
        "inf is not a finite float64",
    ),
    "revision-zero": (
        lambda: read_items(_items(_line(revision=0)), LARGE),
        InvalidRecordValueError,
        f"line 1 of the items file's revision is not from 1 to {MAX_INTEGER}",
    ),
    "tags-not-an-array": (
        lambda: read_items(_items(_line(tags=CANARY)), LARGE),
        TypeMismatchError,
        "line 1 of the items file's tags are not a JSON array",
    ),
    "tag-not-a-string": (
        lambda: read_items(_items(_line(tags=["a", None])), LARGE),
        TypeMismatchError,
        "tag 2 of line 1 of the items file is not a string",
    ),
    "comment-not-a-string": (
        lambda: read_items(_items(_line(comment=7)), LARGE),
        TypeMismatchError,
        "line 1 of the items file's comment is not a string",
    ),
    "bad-id": (
        lambda: read_items(_items(_line(id="A001")), LARGE),
        InvalidRecordValueError,
        "line 1 of the items file's id is not a fixture ID: four of a-z and 0-9",
    ),
    "public-date-with-a-time": (
        lambda: read_items(_items(_line(first_public="2025-06-14T00:00:00Z")), LARGE),
        InvalidDateError,
        (
            "line 1 of the items file's first_public is not YYYY, YYYY-MM, YYYY-MM-DD,"
            " or null"
        ),
    ),
    "public-month-out-of-range": (
        lambda: read_items(_items(_line(first_public="2025-13")), LARGE),
        InvalidDateError,
        (
            "line 1 of the items file's first_public names no day from 0001-01-01 to"
            " 9999-12-31"
        ),
    ),
    "public-year-zero": (
        lambda: read_items(_items(_line(first_public="0000")), LARGE),
        InvalidDateError,
        (
            "line 1 of the items file's first_public names no day from 0001-01-01 to"
            " 9999-12-31"
        ),
    ),
    "public-date-not-a-string": (
        lambda: read_items(_items(_line(first_public=2025)), LARGE),
        TypeMismatchError,
        "line 1 of the items file's first_public is not a string",
    ),
    "not-gzip": (
        lambda: read_items([_line().encode()], LARGE),
        InvalidGzipError,
        "the file does not start with a gzip member",
    ),
    "decodes-past-its-declared-size": (
        lambda: read_items(_items(_line()), len(_line()) - 1),
        InvalidRecordValueError,
        "the items file decodes to more bytes than its release index declares",
    ),
    "content-not-utf-8": (
        lambda: read_items([gzip.compress(b'{"a": "\xff"}\n', mtime=0)], LARGE),
        InvalidUnicodeError,
        "the bytes are not well-formed UTF-8 at offset 7",
    ),
}

NOTE_CASES: dict[str, Case] = {
    "renamed-member": (
        lambda: read_notes(_json(_renamed(NOTES, "notes", CANARY))),
        ColumnMismatchError,
        "the notes response has a member that its schema does not name",
    ),
    "missing-member": (
        lambda: read_notes(
            _json(_replaced(NOTES, notes=[_without(NOTES["notes"][0], "text")]))
        ),
        ColumnMismatchError,
        "note 1 of the notes response lacks the member text",
    ),
    "renamed-note-member": (
        lambda: read_notes(
            _json(_replaced(NOTES, notes=[_renamed(NOTES["notes"][0], "text", CANARY)]))
        ),
        ColumnMismatchError,
        "note 1 of the notes response has a member that its schema does not name",
    ),
    "notes-not-an-array": (
        lambda: read_notes(_json(_replaced(NOTES, notes=None))),
        TypeMismatchError,
        "the notes response's notes are not a JSON array",
    ),
    "text-not-a-string": (
        lambda: read_notes(
            _json(_replaced(NOTES, notes=[_replaced(NOTES["notes"][0], text=[])]))
        ),
        TypeMismatchError,
        "note 1 of the notes response's text is not a string",
    ),
    "bad-id": (
        lambda: read_notes(
            _json(_replaced(NOTES, notes=[_replaced(NOTES["notes"][0], id=CANARY)]))
        ),
        InvalidRecordValueError,
        "note 1 of the notes response's id is not a fixture ID: four of a-z and 0-9",
    ),
}

CASES = {
    **{f"listing-{name}": case for name, case in LISTING_CASES.items()},
    **{f"index-{name}": case for name, case in INDEX_CASES.items()},
    **{f"items-{name}": case for name, case in ITEM_CASES.items()},
    **{f"notes-{name}": case for name, case in NOTE_CASES.items()},
}


@pytest.mark.parametrize(("read", "error", "message"), CASES.values(), ids=CASES)
def test_a_response_that_breaks_its_schema_is_refused_from_upstream(
    read: Callable[[], object], error: type[DataError], message: str
) -> None:
    """The exact error and message, the upstream origin, and no echoed value.

    The upstream origin gives exit code 6, and no message holds the canary
    that the response does.
    """
    with pytest.raises(error) as caught:
        read()
    assert type(caught.value) is error
    assert str(caught.value) == message
    assert caught.value.origin is Origin.UPSTREAM
    assert exit_code(caught.value, Origin.UPSTREAM) == 6
    assert CANARY not in message
