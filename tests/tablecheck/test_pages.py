# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the page-header reader, on headers written by hand and by pyarrow."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tablecheck import Page, PageError, read_pages

STOP = b"\x00"


def varint(value: int) -> bytes:
    """Write an unsigned variable-length integer of the compact protocol.

    Args:
        value: A non-negative integer.

    Returns:
        Its bytes, seven bits each, the lowest first.
    """
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def zigzag(value: int) -> bytes:
    """Write a signed integer of the compact protocol.

    Args:
        value: The integer.

    Returns:
        Its zigzag encoding as a variable-length integer.
    """
    return varint((value << 1) ^ (value >> 63))


def i32(delta: int, value: int) -> bytes:
    """Write an `i32` field whose ID is the last one's plus a delta.

    Args:
        delta: From 1 to 15.
        value: The field's value.

    Returns:
        The field's bytes.
    """
    return bytes([delta << 4 | 5]) + zigzag(value)


def header(
    size: int, *, crc: int | None = 7, kind: int = 0, extra: bytes = b""
) -> bytes:
    """Write a page header with its type, sizes, and checksum.

    Args:
        size: The compressed size, which is also given as the uncompressed one.
        crc: The checksum, or `None` for a header without one.
        kind: The page's type.
        extra: Fields after the checksum, with IDs from 5 on.

    Returns:
        The header's bytes.
    """
    fields = i32(1, kind) + i32(1, size) + i32(1, size)
    if crc is not None:
        fields += i32(1, crc)
    return fields + extra + STOP


def reader(data: bytes) -> Callable[[int, int], bytes]:
    """Read a byte string as `os.pread` reads a file.

    Args:
        data: The file's bytes.

    Returns:
        A function of a size and an offset.
    """
    return lambda size, offset: data[offset : offset + size]


def pages(data: bytes, start: int = 0, length: int | None = None) -> list[Page]:
    """Read the pages of a chunk that spans a byte string from an offset.

    Args:
        data: The file's bytes.
        start: The chunk's first byte.
        length: The chunk's size; the rest of the string by default.

    Returns:
        The pages.
    """
    size = len(data) - start if length is None else length
    return read_pages(reader(data), start, size)


@contextmanager
def refused(message: str) -> Generator[None]:
    """Expect the block to raise `PageError` itself, with exactly one message.

    Args:
        message: The whole message.

    Yields:
        Nothing; the block runs inside.
    """
    with pytest.raises(PageError) as caught:
        yield
    assert type(caught.value) is PageError
    assert str(caught.value) == message


def test_a_page_with_a_checksum() -> None:
    """A header's type, sizes, and checksum are read, and its data skipped."""
    first = header(3, crc=-5)
    data = first + b"abc"
    assert pages(data) == [Page(0, 0, len(first), 3, -5)]


def test_a_page_without_a_checksum() -> None:
    """A header without field 4 has no checksum."""
    first = header(2, crc=None)
    assert pages(first + b"ab") == [Page(0, 0, len(first), 2, None)]


def test_pages_in_a_chunk_after_other_bytes() -> None:
    """Each page of a chunk is read, from the chunk's offset."""
    dictionary, data = header(1, kind=2), header(2, crc=None)
    file = b"PAR1" + dictionary + b"d" + data + b"xy" + b"tail"
    found = pages(file, 4, len(dictionary) + 1 + len(data) + 2)
    assert found == [
        Page(4, 2, len(dictionary), 1, 7),
        Page(4 + len(dictionary) + 1, 0, len(data), 2, None),
    ]


def test_a_field_id_given_in_full() -> None:
    """A field whose delta is 0 gives its ID as a zigzag integer."""
    data = b"\x05" + zigzag(1) + zigzag(0) + i32(1, 1) + i32(1, 1) + STOP + b"z"
    assert pages(data) == [Page(0, 0, len(data) - 1, 1, None)]


def test_every_kind_of_value_is_skipped() -> None:
    """Fields of every compact type that the reader does not need are skipped."""
    extra = b"".join(
        [
            b"\x11",  # Field 5 is true.
            b"\x12",  # Field 6 is false.
            b"\x13\x7f",  # Field 7 is a byte.
            b"\x14" + zigzag(-300),  # Field 8 is an `i16`.
            b"\x16" + zigzag(2**40),  # Field 9 is an `i64`.
            b"\x17" + bytes(8),  # Field 10 is a double.
            b"\x18" + varint(3) + b"abc",  # Field 11 is a binary.
            b"\x19\x25" + zigzag(1) + zigzag(2),  # Field 12 is a list of two `i32`.
            b"\x19\xf5" + varint(16) + zigzag(0) * 16,  # Field 13 is a long list.
            b"\x1a\x11\x01",  # Field 14 is a set of one bool, which takes a byte.
            b"\x1b\x00",  # Field 15 is an empty map.
            # Field 16, by its full ID, is a map of one binary key to an `i32`.
            b"\x0b" + zigzag(16) + varint(1) + b"\x85" + varint(1) + b"k" + zigzag(1),
            b"\x1c" + b"\x15" + zigzag(1) + b"\x1c\x11\x00" + STOP,  # Field 17.
        ]
    )
    first = header(2, extra=extra)
    assert pages(first + b"ok") == [Page(0, 0, len(first), 2, 7)]


def test_a_header_longer_than_the_first_read() -> None:
    """A header with a long field is read again, whole."""
    first = header(1, extra=b"\x18" + varint(300) + bytes(300))
    assert pages(first + b"x") == [Page(0, 0, len(first), 1, 7)]


def test_a_header_that_nests_too_deep() -> None:
    """Structures nested past the reader's bound are refused."""
    extra = b"\x1c" + b"\x1c" * 64 + STOP * 65
    with refused("a page header nests too deep"):
        pages(header(0, extra=extra))


def test_a_value_of_an_unknown_type() -> None:
    """A compact type that the protocol does not define is refused."""
    with refused("a page header holds a value of the unknown compact type 13"):
        pages(header(0, extra=b"\x1d"))


def test_a_variable_length_integer_that_is_too_long() -> None:
    """A variable-length integer of more than ten bytes is refused."""
    with refused("a variable-length integer is longer than ten bytes"):
        pages(b"\x15" + b"\x80" * 11 + b"\x00")


def test_a_header_without_its_sizes() -> None:
    """A header that lacks a size is refused."""
    with refused("a page header lacks its type or one of its sizes"):
        pages(i32(1, 0) + i32(1, 4) + STOP + b"data")


def test_a_header_with_a_negative_size() -> None:
    """A header that gives a negative size is refused."""
    with refused("a page header gives a negative size"):
        pages(header(-1) + b"data")


def test_a_page_that_runs_past_its_chunk() -> None:
    """A page whose data runs past the chunk's end is refused."""
    with refused("the last page runs past the end of its column chunk"):
        pages(header(5) + b"abc")


@pytest.mark.parametrize("cut", [1, 5, 8])
def test_a_header_cut_short(cut: int) -> None:
    """A header that the chunk's end cuts short is refused."""
    with refused("a page header runs past the end of its column chunk"):
        pages(header(0)[:cut])


def test_a_header_cut_short_by_the_end_of_the_file() -> None:
    """A chunk that its metadata makes longer than the file is refused."""
    data = header(0, extra=b"\x18" + varint(200) + bytes(10))
    with refused("a page header runs past the end of its column chunk"):
        pages(data, 0, 4096)


def test_pages_that_pyarrow_writes(tmp_path: Path) -> None:
    """Every page of a file written with checksums carries one, and without, none."""
    table = pa.table({"name": ["a", "b", "a"] * 100, "count": list(range(300))})
    for checksums in (True, False):
        path = tmp_path / f"{checksums}.parquet"
        pq.write_table(
            table,
            path,
            compression="zstd",
            write_page_checksum=checksums,
            data_page_size=256,
        )
        data = path.read_bytes()
        with path.open("rb") as file:
            parquet = pq.ParquetFile(
                file, pre_buffer=False, page_checksum_verification=True
            )
            group = parquet.metadata.row_group(0)
            chunks = [group.column(index) for index in range(group.num_columns)]
        for chunk in chunks:
            start = (
                chunk.dictionary_page_offset
                if chunk.has_dictionary_page
                else chunk.data_page_offset
            )
            found = pages(data, int(start), int(chunk.total_compressed_size))
            assert len(found) > 1
            assert all((page.crc is not None) is checksums for page in found)
            assert (found[0].kind == 2) is chunk.has_dictionary_page
