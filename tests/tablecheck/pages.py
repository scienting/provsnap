# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The page headers of a Parquet column chunk, read to see their checksums.

The record-set table format writes a CRC-32 checksum in the header of every
page and checks it on every read. A read that verifies checksums fails on a
page whose checksum disagrees with its bytes, but passes a page that carries
none, so the witness reads each page's header itself to see that it carries
one.

The Parquet format stores a column chunk as a run of pages. Each page is a
`PageHeader` written in Thrift's compact protocol, followed by its
`compressed_page_size` bytes; the header's field 1 is the page's type, 2 and
3 its uncompressed and compressed sizes, and 4, which is optional, its `crc`
([`parquet.thrift`](https://github.com/apache/parquet-format/blob/master/src/main/thrift/parquet.thrift)).
This module decodes just enough of the compact protocol
([Thrift's compact protocol](https://github.com/apache/thrift/blob/master/doc/specs/thrift-compact-protocol.md))
to read those four fields and to skip every other one, so it reads a header
whatever else the writer put in it.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

_STOP = 0
_TRUE = 1
_FALSE = 2
_BYTE = 3
_I16 = 4
_I32 = 5
_I64 = 6
_DOUBLE = 7
_BINARY = 8
_LIST = 9
_SET = 10
_MAP = 11
_STRUCT = 12
_VARINTS = frozenset({_I16, _I32, _I64})
_FIXED_SIZES = {_TRUE: 0, _FALSE: 0, _BYTE: 1, _DOUBLE: 8}
"""The bytes that a field of each fixed-size compact type takes."""

_TYPE = 1
_UNCOMPRESSED = 2
_COMPRESSED = 3
_CRC = 4

_MAX_DEPTH = 64
"""How deep the structures of one header may nest; Parquet's nest two deep."""

_MAX_VARINT_BYTES = 10
_FIRST_WINDOW = 64
"""How many bytes of a header are read first; a larger header is read again."""


class PageError(Exception):
    """A column chunk's bytes do not hold the pages that its metadata gives."""


@dataclass(frozen=True, slots=True)
class Page:
    """One page's header.

    Attributes:
        offset: Where the header starts in the file.
        kind: The page's type: 0 for a data page, 2 for a dictionary page, and
            3 for a data page of the second version.
        header_size: How many bytes the header takes.
        compressed_size: How many bytes of page data follow the header.
        crc: The checksum that the header carries, or `None` when it carries
            none.
    """

    offset: int
    kind: int
    header_size: int
    compressed_size: int
    crc: int | None


def read_pages(
    read: Callable[[int, int], bytes], start: int, length: int
) -> list[Page]:
    """Read the header of every page of one column chunk.

    Args:
        read: Reads at most a given number of bytes at a given offset of the
            file, as `os.pread` does with the size first.
        start: The chunk's first byte: its dictionary page's offset when it
            has one, and its first data page's otherwise.
        length: The chunk's size in bytes, its `total_compressed_size`.

    Returns:
        Each page's header, in the file's order.

    Raises:
        PageError: For a header that cannot be decoded, or pages that do not
            fill the chunk exactly.
    """
    pages: list[Page] = []
    offset, end = start, start + length
    while offset < end:
        page = _read_header(read, offset, end)
        pages.append(page)
        offset += page.header_size + page.compressed_size
    if offset != end:
        msg = "the last page runs past the end of its column chunk"
        raise PageError(msg)
    return pages


def _read_header(read: Callable[[int, int], bytes], offset: int, end: int) -> Page:
    window = _FIRST_WINDOW
    while True:
        size = min(window, end - offset)
        data = read(size, offset)
        try:
            return _decode(data, offset)
        except _ShortError:
            if size == end - offset or len(data) < size:
                msg = "a page header runs past the end of its column chunk"
                raise PageError(msg) from None
            window *= 4


class _ShortError(Exception):
    """The bytes read so far end inside the header."""


class _Reader:
    """A position in a header's bytes."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.position = 0

    def byte(self) -> int:
        if self.position >= len(self._data):
            raise _ShortError
        value = self._data[self.position]
        self.position += 1
        return value

    def skip(self, count: int) -> None:
        if self.position + count > len(self._data):
            raise _ShortError
        self.position += count

    def varint(self) -> int:
        value = 0
        for index in range(_MAX_VARINT_BYTES):
            byte = self.byte()
            value |= (byte & 0x7F) << (7 * index)
            if not byte & 0x80:
                return value
        msg = "a variable-length integer is longer than ten bytes"
        raise PageError(msg)


def _zigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def _decode(data: bytes, offset: int) -> Page:
    reader = _Reader(data)
    found: dict[int, int] = {}
    for field, kind in _fields(reader):
        if field in {_TYPE, _UNCOMPRESSED, _COMPRESSED, _CRC} and kind == _I32:
            found[field] = _zigzag(reader.varint())
        else:
            _skip(reader, kind, depth=1)
    if not {_TYPE, _UNCOMPRESSED, _COMPRESSED} <= found.keys():
        msg = "a page header lacks its type or one of its sizes"
        raise PageError(msg)
    if found[_COMPRESSED] < 0:
        msg = "a page header gives a negative size"
        raise PageError(msg)
    return Page(
        offset=offset,
        kind=found[_TYPE],
        header_size=reader.position,
        compressed_size=found[_COMPRESSED],
        crc=found.get(_CRC),
    )


def _fields(reader: _Reader) -> Iterator[tuple[int, int]]:
    # Each field's ID is the last one's plus the delta in the high four bits
    # of its header byte, or follows as a zigzag integer when the delta is 0.
    last = 0
    while (head := reader.byte()) != _STOP:
        delta, kind = head >> 4, head & 0x0F
        last = last + delta if delta else _zigzag(reader.varint())
        yield last, kind


def _skip(reader: _Reader, kind: int, *, depth: int) -> None:
    if depth > _MAX_DEPTH:
        msg = "a page header nests too deep"
        raise PageError(msg)
    if kind in _FIXED_SIZES:
        # A boolean field holds its value in its type, and takes no byte.
        reader.skip(_FIXED_SIZES[kind])
    elif kind in _VARINTS:
        reader.varint()
    elif kind == _BINARY:
        reader.skip(reader.varint())
    elif kind in {_LIST, _SET, _MAP}:
        _skip_container(reader, kind, depth=depth + 1)
    elif kind == _STRUCT:
        for _, inner in _fields(reader):
            _skip(reader, inner, depth=depth + 1)
    else:
        msg = f"a page header holds a value of the unknown compact type {kind}"
        raise PageError(msg)


def _skip_container(reader: _Reader, kind: int, *, depth: int) -> None:
    # A list or a set gives its size and its elements' type in one byte, or
    # its size after it when that is 15 or more. A map gives its size, then,
    # unless it is empty, its keys' and values' types in one byte.
    if kind == _MAP:
        count = reader.varint()
        if count:
            head = reader.byte()
            for _ in range(count):
                _skip_element(reader, head >> 4, depth=depth)
                _skip_element(reader, head & 0x0F, depth=depth)
        return
    head = reader.byte()
    count, element = head >> 4, head & 0x0F
    if count == 0x0F:
        count = reader.varint()
    for _ in range(count):
        _skip_element(reader, element, depth=depth)


def _skip_element(reader: _Reader, kind: int, *, depth: int) -> None:
    # Inside a list, a set, or a map, a boolean takes one byte of its own.
    if kind in {_TRUE, _FALSE}:
        reader.skip(1)
    else:
        _skip(reader, kind, depth=depth)
