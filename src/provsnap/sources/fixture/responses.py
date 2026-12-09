# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The strict schemas of the fixture's four kinds of response (ADR 0068).

Each reader takes the bytes that the fixture's origin served and returns them
as checked values, or raises a typed error with the upstream origin attached,
so that the run ends with exit code 6. The data's `README.md` describes each
file.

- `read_listing`: `releases.json`, the release listing.
- `read_index`: `index-<release>.json`, one release's index.
- `read_items`: `items-<release>.jsonl.gz`, gzip that holds one item per
  line.
- `read_notes`: `notes.json`, the current notes.

Every text is UTF-8 without a byte-order mark, and every JSON text nests at
most 32 deep, which is checked before it is parsed. An object holds one key
once, and `NaN` and `Infinity` are not JSON. An integer lies within
`-(2**53 - 1)` to `2**53 - 1`, and any other number is finite. Under each
schema, a broken rule raises one of four errors:

- `ColumnMismatchError`, `record.column_mismatch`: A member that the schema
  does not name, or a member that it requires and the object lacks.
- `TypeMismatchError`, `canonical.type_mismatch`: A value of the wrong JSON
  type.
- `InvalidDateError`, `date.invalid`: A malformed or impossible date.
- `InvalidRecordValueError`, `record.invalid_value`: Any other value that
  breaks its schema, such as an ID or a release identifier of the wrong
  form.

A message names the place, such as line 2 of the items file and the member
`mass`. It holds no string value of the response, nor a member that the
schema does not name. A message of the core that a reader passes on may
quote a short token that it refused, such as an integer's text or a
surrogate's code point.
"""

import datetime as dt
import json
import re
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from provsnap._core.artifacts import decode_gzip
from provsnap._core.canonical import (
    MAX_INTEGER,
    check_string,
    decode_utf8,
)
from provsnap._core.dates import Precision
from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    DuplicateKeyError,
    InvalidDateError,
    InvalidRecordValueError,
    Origin,
    TypeMismatchError,
)
from provsnap._core.json_text import check_text_depth
from provsnap._core.selection import RELEASE_PATTERN
from provsnap._core.values import float64_from_decimal_text, int_from_integer_text

__all__ = [
    "ID_PATTERN",
    "Item",
    "ItemsFile",
    "ListedRelease",
    "Listing",
    "Note",
    "PublicDate",
    "ReleaseIndex",
    "read_index",
    "read_items",
    "read_listing",
    "read_notes",
]

ID_PATTERN = "^[a-z0-9]{4}$"
"""The pattern of a fixture ID, which a selection and every response follow."""

_ID = re.compile(ID_PATTERN, re.ASCII)
_RELEASE = re.compile(RELEASE_PATTERN, re.ASCII)
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
# A public date: a year, a year and a month, or a whole date.
_PUBLIC = re.compile(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?", re.ASCII)
_STATE = re.compile(r"[\x20-\x7e]{1,255}", re.ASCII)

_LISTING = frozenset({"releases", "state"})
_LISTED_RELEASE = frozenset({"release", "date"})
_INDEX = frozenset({"ids", "items", "removed"})
_ITEMS_FILE = frozenset({"size", "unpacked"})
_ITEM = frozenset({"id", "name", "first_public", "mass", "tags", "revision", "comment"})
_NOTES = frozenset({"notes"})
_NOTE = frozenset({"id", "first_public", "text"})


@dataclass(frozen=True, slots=True)
class ListedRelease:
    """One release of the release listing.

    Attributes:
        release: The release identifier, as "Sources and Pins" in the lock
            specification writes one.
        date: The release date, as a date string.
    """

    release: str
    date: str


@dataclass(frozen=True, slots=True)
class Listing:
    """The release listing.

    Attributes:
        releases: The releases, in the listing's order: at least one, each
            identifier once.
        state: The marker of the fixture's state, 1 to 255 printable ASCII
            characters, spaces included, which the lock records as the
            upstream state.
    """

    releases: tuple[ListedRelease, ...]
    state: str


@dataclass(frozen=True, slots=True)
class ItemsFile:
    """What one release's index declares about its items file.

    Attributes:
        size: The file's size in bytes, as served.
        unpacked: The size in bytes of its content, once decoded.
    """

    size: int
    unpacked: int


@dataclass(frozen=True, slots=True)
class ReleaseIndex:
    """One release's index.

    Attributes:
        ids: The IDs of the items in the release.
        removed: The IDs that were public at an earlier time and that the
            release no longer serves; none is in `ids`.
        items: The declared sizes of the release's items file.
    """

    ids: frozenset[str]
    removed: frozenset[str]
    items: ItemsFile


@dataclass(frozen=True, slots=True)
class PublicDate:
    """The first day that a record was public, with its precision.

    Attributes:
        day: The first day of the interval that the date stands for, or
            `None` for the precision `unknown`.
        precision: `day`, `month`, `year`, or `unknown`, by how much of the
            date the response gives.
    """

    day: dt.date | None
    precision: Precision


@dataclass(frozen=True, slots=True)
class Item:
    """One item of an items file.

    Attributes:
        id: The item's fixture ID.
        name: Its name.
        first_public: When it was first public.
        mass: Its mass in the unit `Da`, or `None` when it has none.
        tags: Its tags, in the file's order.
        revision: Its revision, from 1.
        comment: A comment on it, or `None`.
    """

    id: str
    name: str
    first_public: PublicDate
    mass: float | None
    tags: tuple[str, ...]
    revision: int
    comment: str | None


@dataclass(frozen=True, slots=True)
class Note:
    """One note of the notes response.

    Attributes:
        id: The fixture ID of the item that the note is about.
        first_public: When the note was first public.
        text: The note, exactly as served: it may hold control and
            bidirectional characters, which only printing escapes.
    """

    id: str
    first_public: PublicDate
    text: str


def read_listing(body: bytes) -> Listing:
    """Read the release listing.

    Args:
        body: The response's bytes.

    Returns:
        The listing.

    Raises:
        DataError: As this module's docstring says, with the upstream origin.
    """
    where = "the release listing"
    with _from_upstream():
        members = _object(_parse(body, where), _LISTING, where)
        entries = _array(members["releases"], f"{where}'s releases")
        if not entries:
            msg = f"{where} lists no release"
            raise InvalidRecordValueError(msg)
        releases: list[ListedRelease] = []
        for number, entry in enumerate(entries, start=1):
            place = f"release {number} of {where}"
            release = _object(entry, _LISTED_RELEASE, place)
            identifier = _string(release["release"], f"{place}'s release")
            if _RELEASE.fullmatch(identifier) is None:
                msg = (
                    f"{place}'s release is not 1 to 64 letters, digits, '.', '_',"
                    " or '-' that start with a letter or digit"
                )
                raise InvalidRecordValueError(msg)
            if any(known.release == identifier for known in releases):
                msg = f"{place} repeats the identifier of an earlier release"
                raise InvalidRecordValueError(msg)
            date = _date_string(release["date"], f"{place}'s date")
            releases.append(ListedRelease(release=identifier, date=date))
        state = _string(members["state"], f"{where}'s state")
        if _STATE.fullmatch(state) is None:
            msg = f"{where}'s state is not 1 to 255 printable ASCII characters"
            raise InvalidRecordValueError(msg)
        return Listing(releases=tuple(releases), state=state)


def read_index(body: bytes) -> ReleaseIndex:
    """Read one release's index.

    Args:
        body: The response's bytes.

    Returns:
        The index.

    Raises:
        DataError: As this module's docstring says, with the upstream origin.
    """
    where = "the release index"
    with _from_upstream():
        members = _object(_parse(body, where), _INDEX, where)
        ids = _id_set(members["ids"], f"{where}'s ids")
        removed = _id_set(members["removed"], f"{where}'s removed IDs")
        if ids & removed:
            msg = f"{where} lists an ID both as present and as removed"
            raise InvalidRecordValueError(msg)
        place = f"{where}'s items"
        declared = _object(members["items"], _ITEMS_FILE, place)
        items = ItemsFile(
            size=_count(declared["size"], f"{place}' size"),
            unpacked=_count(declared["unpacked"], f"{place}' unpacked size"),
        )
        return ReleaseIndex(ids=ids, removed=removed, items=items)


def read_items(chunks: Iterable[bytes], unpacked: int) -> tuple[Item, ...]:
    """Read an items file: gzip, whose content is JSON Lines, one item per line.

    The file is decoded by the rules of "Decoding Gzip" in the lock
    specification. Its content may not exceed the size that the release
    index declares, so that a file which decodes to far more is refused
    before it fills the memory. Every line of the content ends with a
    newline, U+000A, so the content is empty or ends with one, and no line
    is empty.

    Args:
        chunks: The file's bytes as served, in chunks of any size.
        unpacked: The size of its content that the release index declares.

    Returns:
        The items, in the file's order.

    Raises:
        InvalidGzipError: If the file is not gzip, or is truncated, corrupt,
            or followed by other data, with the upstream origin.
        InvalidRecordValueError: If its content exceeds `unpacked` bytes,
            with the upstream origin.
        DataError: As this module's docstring says, with the upstream origin.
    """
    where = "the items file"
    content = bytearray()

    def keep(piece: bytes) -> None:
        content.extend(piece)
        if len(content) > unpacked:
            msg = f"{where} decodes to more bytes than its release index declares"
            raise InvalidRecordValueError(msg)

    with _from_upstream():
        decode_gzip(chunks, keep)
        text = decode_utf8(bytes(content))
        if text and not text.endswith("\n"):
            msg = f"{where} does not end with a newline"
            raise TypeMismatchError(msg)
        lines = text.split("\n")[:-1]
        return tuple(
            _item(_parse_text(line, f"line {number} of {where}"), number)
            for number, line in enumerate(lines, start=1)
        )


def read_notes(body: bytes) -> tuple[Note, ...]:
    """Read the notes response.

    Args:
        body: The response's bytes.

    Returns:
        The notes, in the response's order.

    Raises:
        DataError: As this module's docstring says, with the upstream origin.
    """
    where = "the notes response"
    with _from_upstream():
        members = _object(_parse(body, where), _NOTES, where)
        notes: list[Note] = []
        for number, entry in enumerate(
            _array(members["notes"], f"{where}'s notes"), start=1
        ):
            place = f"note {number} of {where}"
            note = _object(entry, _NOTE, place)
            notes.append(
                Note(
                    id=_fixture_id(note["id"], f"{place}'s id"),
                    first_public=_public_date(
                        note["first_public"], f"{place}'s first_public"
                    ),
                    text=_string(note["text"], f"{place}'s text"),
                )
            )
        return tuple(notes)


@contextmanager
def _from_upstream() -> Generator[None]:
    # Every data error of a response comes from upstream: exit code 6.
    try:
        yield
    except DataError as error:
        error.attach_origin(Origin.UPSTREAM)
        raise


def _parse(body: bytes, where: str) -> object:
    return _parse_text(decode_utf8(body), where)


def _parse_text(text: str, where: str) -> object:
    # The depth is checked before the parser sees the text, so that no text
    # can exhaust its stack. An integer token becomes an int within the
    # domain, and any other number the nearest finite `float64`.
    check_text_depth(text)
    try:
        return json.loads(
            text,
            object_pairs_hook=lambda pairs: _members(pairs, where),
            parse_constant=lambda _: _not_json(where),
            parse_float=float64_from_decimal_text,
            parse_int=int_from_integer_text,
        )
    except json.JSONDecodeError as error:
        # The parser's message and position vary between Python versions, so
        # they stay in the chained cause. The cause's message holds no text of
        # the response, while its `doc` attribute holds the whole text, which
        # nothing prints.
        msg = f"{where} is not JSON"
        raise TypeMismatchError(msg) from error


def _members(pairs: list[tuple[str, object]], where: str) -> dict[str, object]:
    members: dict[str, object] = {}
    for key, value in pairs:
        if key in members:
            msg = f"an object of {where} has one key twice"
            raise DuplicateKeyError(msg)
        members[key] = value
    return members


def _not_json(where: str) -> None:
    msg = f"{where} is not JSON: NaN and Infinity are not JSON values"
    raise TypeMismatchError(msg)


def _object(value: object, names: frozenset[str], where: str) -> Mapping[str, object]:
    if type(value) is not dict:
        msg = f"{where} is not a JSON object"
        raise TypeMismatchError(msg)
    if not value.keys() <= names:
        msg = f"{where} has a member that its schema does not name"
        raise ColumnMismatchError(msg)
    missing = sorted(names - value.keys())
    if missing:
        msg = f"{where} lacks the member {missing[0]}"
        raise ColumnMismatchError(msg)
    members: dict[str, object] = dict(value)
    return members


def _array(value: object, where: str) -> list[object]:
    if type(value) is not list:
        msg = f"{where} are not a JSON array"
        raise TypeMismatchError(msg)
    entries: list[object] = list(value)
    return entries


def _string(value: object, where: str) -> str:
    if type(value) is not str:
        msg = f"{where} is not a string"
        raise TypeMismatchError(msg)
    return check_string(value)


def _optional_string(value: object, where: str) -> str | None:
    return None if value is None else _string(value, where)


def _fixture_id(value: object, where: str) -> str:
    text = _string(value, where)
    if _ID.fullmatch(text) is None:
        msg = f"{where} is not a fixture ID: four of a-z and 0-9"
        raise InvalidRecordValueError(msg)
    return text


def _id_set(value: object, where: str) -> frozenset[str]:
    ids: set[str] = set()
    for number, entry in enumerate(_array(value, where), start=1):
        identifier = _fixture_id(entry, f"entry {number} of {where}")
        if identifier in ids:
            msg = f"entry {number} of {where} repeats an earlier ID"
            raise InvalidRecordValueError(msg)
        ids.add(identifier)
    return frozenset(ids)


def _count(value: object, where: str, *, minimum: int = 0) -> int:
    # The parser has refused an integer beyond the domain, so only the
    # minimum is left to check.
    if type(value) is not int:
        msg = f"{where} is not an integer"
        raise TypeMismatchError(msg)
    if value < minimum:
        msg = f"{where} is not from {minimum} to {MAX_INTEGER}"
        raise InvalidRecordValueError(msg)
    return value


def _date_string(value: object, where: str) -> str:
    text = _string(value, where)
    match = _DATE.fullmatch(text)
    if match is None:
        msg = f"{where} is not a date string of the form YYYY-MM-DD"
        raise InvalidDateError(msg)
    _day(match, where)
    return text


def _public_date(value: object, where: str) -> PublicDate:
    # A year, a month, or a whole date stands for that interval from its
    # first day, and null is a date of no precision.
    if value is None:
        return PublicDate(day=None, precision=Precision.UNKNOWN)
    match = _PUBLIC.fullmatch(_string(value, where))
    if match is None:
        msg = f"{where} is not YYYY, YYYY-MM, YYYY-MM-DD, or null"
        raise InvalidDateError(msg)
    if match[3] is not None:
        precision = Precision.DAY
    elif match[2] is not None:
        precision = Precision.MONTH
    else:
        precision = Precision.YEAR
    return PublicDate(day=_day(match, where), precision=precision)


def _day(match: re.Match[str], where: str) -> dt.date:
    # The first day that the matched year, month, and day name; a part that
    # the match lacks is 1.
    year, month, day = (int(part) if part else 1 for part in match.groups())
    try:
        return dt.date(year, month, day)
    except ValueError:
        msg = f"{where} names no day from 0001-01-01 to 9999-12-31"
        raise InvalidDateError(msg) from None


def _item(value: object, number: int) -> Item:
    place = f"line {number} of the items file"
    item = _object(value, _ITEM, place)
    mass = item["mass"]
    if mass is not None:
        # The parser has made a number token an int in the domain or a
        # finite `float64`, and an int converts exactly.
        if type(mass) is int:
            mass = float(mass)
        elif type(mass) is not float:
            msg = f"{place}'s mass is not a number or null"
            raise TypeMismatchError(msg)
    revision = _count(item["revision"], f"{place}'s revision", minimum=1)
    tags = tuple(
        _string(tag, f"tag {index} of {place}")
        for index, tag in enumerate(_array(item["tags"], f"{place}'s tags"), start=1)
    )
    return Item(
        id=_fixture_id(item["id"], f"{place}'s id"),
        name=_string(item["name"], f"{place}'s name"),
        first_public=_public_date(item["first_public"], f"{place}'s first_public"),
        mass=mass,
        tags=tags,
        revision=revision,
        comment=_optional_string(item["comment"], f"{place}'s comment"),
    )
