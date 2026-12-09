# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for `raw_sha256`, `content_sha256`, and `decode_gzip`.

Covers "Artifacts" in the lock specification (`docs/spec/lock-v1.md`). Every
rule of "Decoding Gzip" in the lock specification is tested through both
`content_sha256` and `decode_gzip`, the entry that the network edge decodes
response bodies with, and the gzip vectors of the lock specification run
through `decode_gzip` too.
"""

import gzip
import random
import struct
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from exact_errors import raises_exactly, untyped
from lock_v1_vectors import load_vectors

from provsnap._core.artifacts import (
    FIRST_STEP,
    INPUT_LIMIT,
    OUTPUT_LIMIT,
    content_sha256,
    decode_gzip,
    raw_sha256,
)
from provsnap._core.canonical import digest
from provsnap._core.errors import InternalError, InvalidGzipError

DATA = b"ATOM 1 N\nATOM 2 CA\n"
HEADER_TRUNCATED = "the file ends inside a gzip member's header"
TRAILER_TRUNCATED = "the file ends inside a gzip member's trailer"
DEFLATE_TRUNCATED = "the file ends inside a gzip member's deflate stream"
TRAILING_DATA = "data that is not a gzip member follows the last member"


def _member(  # noqa: PLR0913 - one argument per part of a gzip member
    data: bytes,
    *,
    flags: int = 0,
    extra: bytes | None = None,
    name: bytes | None = None,
    comment: bytes | None = None,
    header_crc: bool = False,
    crc_error: int = 0,
    method: int = 8,
    level: int = 6,
) -> bytes:
    # A gzip member written by hand, field by field, as RFC 1952 lays it out.
    flags |= (
        (0x04 if extra is not None else 0)
        | (0x08 if name is not None else 0)
        | (0x10 if comment is not None else 0)
    )
    if header_crc:
        flags |= 0x02
    header = b"\x1f\x8b" + bytes([method, flags]) + b"\x12\x34\x56\x78\x00\x03"
    if extra is not None:
        header += len(extra).to_bytes(2, "little") + extra
    if name is not None:
        header += name + b"\x00"
    if comment is not None:
        header += comment + b"\x00"
    if header_crc:
        header += ((zlib.crc32(header) & 0xFFFF) ^ crc_error).to_bytes(2, "little")
    deflate = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)
    body = deflate.compress(data) + deflate.flush()
    return header + body + struct.pack("<II", zlib.crc32(data), len(data))


def _bytewise(data: bytes) -> Iterator[bytes]:
    for byte in data:
        yield bytes([byte])


def _decoded(chunks: Iterable[bytes]) -> bytes:
    pieces: list[bytes] = []
    decode_gzip(chunks, pieces.append)
    assert all(type(piece) is bytes for piece in pieces)
    assert all(len(piece) <= OUTPUT_LIMIT for piece in pieces)
    return b"".join(pieces)


def _decode(data: bytes) -> bytes:
    # The decoded data must not depend on where the chunks split.
    whole = _decoded([data])
    assert _decoded(_bytewise(data)) == whole
    assert _decoded([b"", data[:3], b"", data[3:], b""]) == whole
    return whole


def _content(data: bytes) -> str:
    # The digest must not depend on where the chunks split, and a gzip file's
    # content is what `decode_gzip` decodes from it.
    whole = content_sha256([data])
    assert content_sha256(_bytewise(data)) == whole
    assert content_sha256([b"", data[:3], b"", data[3:], b""]) == whole
    if data.startswith(b"\x1f\x8b"):
        assert digest(_decode(data)) == whole
    return whole


Decoder = Callable[[Iterable[bytes]], object]

ALL_DECODERS = pytest.mark.parametrize(
    "decode", [content_sha256, _decoded], ids=["content_sha256", "decode_gzip"]
)
"""Runs a test of what the decoder rejects through both of its entries."""


def test_the_raw_digest_hashes_the_bytes_as_served() -> None:
    """Chunks are joined, and a gzip file is not decoded."""
    member = _member(DATA)
    assert raw_sha256([member[:5], member[5:]]) == digest(member)
    assert raw_sha256([]) == digest(b"")
    assert raw_sha256(iter([b"", b""])) == digest(b"")


@pytest.mark.parametrize("function", [raw_sha256, content_sha256])
def test_a_chunk_is_bytes(function: object) -> None:
    """Text and byte arrays are a defect in the caller."""
    assert callable(function)
    with raises_exactly(InternalError, "expected bytes as an artifact chunk, not str"):
        function([b"a", "b"])
    with raises_exactly(
        InternalError, "expected bytes as an artifact chunk, not bytearray"
    ):
        function([bytearray(b"\x1f\x8b")])


@pytest.mark.parametrize("data", [b"", b"\x1f", b"\x1f\x8a", b"\x8b\x1f", DATA])
def test_a_file_that_is_not_gzip_is_its_own_content(data: bytes) -> None:
    """Fewer than two bytes, or another start, is not gzip."""
    assert _content(data) == digest(data) == raw_sha256([data])


@pytest.mark.parametrize("level", [0, 1, 9])
def test_a_member_decodes_to_its_data(level: int) -> None:
    """Stored and compressed blocks give the same content."""
    assert _content(_member(DATA, level=level)) == digest(DATA)


def test_every_member_is_decoded_in_order() -> None:
    """The content joins the members; an empty member adds nothing."""
    joined = _member(b"ATOM 1") + _member(b"") + _member(b" N\n")
    assert _content(joined) == digest(b"ATOM 1 N\n")


def test_one_layer_is_removed() -> None:
    """Content that is itself gzip stays gzip."""
    inner = _member(DATA)
    assert _content(_member(inner)) == digest(inner)


def test_the_optional_header_fields_are_skipped() -> None:
    """`FEXTRA`, `FNAME`, `FCOMMENT`, and `FHCRC`, with the text flag, are skipped."""
    extra = bytes(range(256)) + b"\x01\x02"
    plain = _member(DATA, flags=0x01, extra=extra, name=b"x.cif", comment=b"note")
    checked = _member(
        DATA, flags=0x01, extra=extra, name=b"x.cif", comment=b"note", header_crc=True
    )
    assert _content(plain) == digest(DATA)
    assert _content(checked) == digest(DATA)


def test_an_empty_name_and_comment_are_skipped() -> None:
    """A zero byte at once ends each field."""
    member = _member(DATA, extra=b"", name=b"", comment=b"")
    assert _content(member) == digest(DATA)


def test_output_beyond_one_step_is_decoded_whole() -> None:
    """Decoding runs in bounded steps, and every byte reaches the digest."""
    zeros = bytes(3 * OUTPUT_LIMIT + 7)
    assert _content(_member(zeros, level=9)) == digest(zeros)
    patterned = bytes(range(256)) * (OUTPUT_LIMIT // 128)
    assert content_sha256([_member(patterned, level=0)]) == digest(patterned)


@ALL_DECODERS
def test_a_wrong_header_checksum_is_rejected(decode: Decoder) -> None:
    """`FHCRC` is the low 16 bits of the CRC-32 of the header before it."""
    member = _member(DATA, name=b"x", header_crc=True, crc_error=0x0100)
    message = "a gzip member's header checksum does not match its header"
    with raises_exactly(InvalidGzipError, message):
        decode([member])


@ALL_DECODERS
@pytest.mark.parametrize("flag", [0x20, 0x40, 0x80])
def test_a_reserved_flag_is_rejected(flag: int, decode: Decoder) -> None:
    """Each of the three reserved bits."""
    with raises_exactly(InvalidGzipError, "a gzip member sets a reserved flag bit"):
        decode([_member(DATA, flags=flag)])


@ALL_DECODERS
@pytest.mark.parametrize("method", [0, 7, 9])
def test_a_method_other_than_deflate_is_rejected(method: int, decode: Decoder) -> None:
    """Only method 8."""
    message = "a gzip member's compression method is not deflate"
    with raises_exactly(InvalidGzipError, message):
        decode([_member(DATA, method=method)])


@ALL_DECODERS
@pytest.mark.parametrize(
    ("cut", "part"),
    [
        (2, "header"),
        (9, "header"),
        (11, "header"),
        (13, "header"),
        (14, "header"),
        (17, "header"),
        (20, "header"),
        (21, "header"),
        (-8, "trailer"),
        (-5, "trailer"),
        (-1, "trailer"),
    ],
)
def test_a_member_cut_short_is_rejected(cut: int, part: str, decode: Decoder) -> None:
    """Truncation anywhere in the header or the trailer fails."""
    member = _member(DATA, extra=b"ab", name=b"x.cif", header_crc=True)
    with raises_exactly(
        InvalidGzipError, f"the file ends inside a gzip member's {part}"
    ):
        decode(_bytewise(member[:cut]))


@ALL_DECODERS
@pytest.mark.parametrize(
    "member",
    [
        _member(DATA, name=b"no terminator")[:22],
        _member(DATA, comment=b"no terminator")[:22],
    ],
)
def test_a_name_or_comment_without_its_zero_is_truncated(
    member: bytes, decode: Decoder
) -> None:
    """The file ends inside a zero-terminated field."""
    with raises_exactly(InvalidGzipError, HEADER_TRUNCATED):
        decode([member])


@ALL_DECODERS
def test_a_deflate_stream_cut_short_is_rejected(decode: Decoder) -> None:
    """Every proper prefix of the data fails."""
    member = _member(DATA, level=9)
    message = "the file ends inside a gzip member's deflate stream"
    for end in range(11, len(member) - 8):
        with raises_exactly(InvalidGzipError, message):
            decode([member[:end]])


@ALL_DECODERS
def test_a_corrupt_deflate_stream_is_rejected(decode: Decoder) -> None:
    """A block of the reserved type 3 is corrupt."""
    member = _member(DATA)[:10] + b"\xff\xff\xff" + struct.pack("<II", 0, 0)
    with raises_exactly(InvalidGzipError, "a gzip member's deflate stream is corrupt"):
        decode([member])


@ALL_DECODERS
@pytest.mark.parametrize("offset", [-8, -5, -4, -1])
def test_a_trailer_that_does_not_match_is_rejected(
    offset: int, decode: Decoder
) -> None:
    """Both the CRC-32 and the length are checked."""
    member = bytearray(_member(DATA))
    member[offset] ^= 0x01
    message = "a gzip member's trailer does not match its decoded data"
    with raises_exactly(InvalidGzipError, message):
        decode([bytes(member)])


@ALL_DECODERS
@pytest.mark.parametrize("rest", [b"JUNK", b"\x00", bytes(512), b"\x1f\x00", b"\x8b"])
def test_data_after_the_last_member_is_rejected(rest: bytes, decode: Decoder) -> None:
    """Zero padding and junk are trailing data."""
    message = "data that is not a gzip member follows the last member"
    with raises_exactly(InvalidGzipError, message):
        decode([_member(DATA) + rest])


@ALL_DECODERS
@pytest.mark.parametrize("rest", [b"\x1f", b"\x1f\x8b", b"\x1f\x8b\x08\x00"])
def test_the_start_of_a_member_after_the_last_is_truncated(
    rest: bytes, decode: Decoder
) -> None:
    """A remainder that starts a member must be a whole member."""
    with raises_exactly(InvalidGzipError, HEADER_TRUNCATED):
        decode(_bytewise(_member(DATA) + rest))


@ALL_DECODERS
def test_a_second_member_cut_short_is_rejected(decode: Decoder) -> None:
    """Truncation in a later member fails like truncation in the first."""
    joined = _member(DATA) + _member(DATA)
    message = "the file ends inside a gzip member's deflate stream"
    with raises_exactly(InvalidGzipError, message):
        decode([joined[: len(_member(DATA)) + 12]])


# `decode_gzip`: the same decoder, for bytes that must be gzip.


def test_every_member_reaches_the_sink_in_order() -> None:
    """The sink is given each member's data in turn, in bounded pieces."""
    zeros = bytes(2 * OUTPUT_LIMIT + 3)
    joined = _member(b"ATOM 1") + _member(b"") + _member(zeros, level=9)
    assert _decode(joined) == b"ATOM 1" + zeros


@pytest.mark.parametrize(
    "data",
    [b"x", b"\x8b\x1f", b"\x1f\x8a\x08\x00", DATA, b"\x00" + _member(DATA)],
)
def test_a_file_that_does_not_start_with_a_member_is_rejected(data: bytes) -> None:
    """Without the magic bytes, the bytes are not gzip and nothing is decoded."""
    pieces: list[bytes] = []
    with raises_exactly(InvalidGzipError, "the file does not start with a gzip member"):
        decode_gzip(_bytewise(data), pieces.append)
    assert pieces == []


@pytest.mark.parametrize("data", [b"", b"\x1f"])
def test_a_file_too_short_to_start_a_member_is_truncated(data: bytes) -> None:
    """A gzip file holds one member or more, so an empty one is truncated."""
    with raises_exactly(InvalidGzipError, HEADER_TRUNCATED):
        _decoded([data])


def test_a_chunk_of_a_gzip_file_is_bytes() -> None:
    """Text is a defect in the caller, wherever it comes."""
    with raises_exactly(InternalError, "expected bytes as an artifact chunk, not str"):
        _decoded([b"\x1f", untyped("\x8b")])


def test_an_error_of_the_sink_passes_through_and_stops_decoding() -> None:
    """A sink that raises, as one at a cap does, ends decoding at once."""
    calls: list[int] = []

    def full(data: bytes) -> None:
        calls.append(len(data))
        msg = "the sink is full"
        raise InternalError(msg)

    with raises_exactly(InternalError, "the sink is full"):
        decode_gzip([_member(bytes(4 * OUTPUT_LIMIT), level=9)], full)
    assert len(calls) == 1


ARTIFACT_VECTORS = [
    vector for vector in load_vectors() if vector["id"].startswith("art-gzip-")
]
"""The gzip vectors of "Artifacts" in the lock specification."""

REJECTIONS = {
    "truncated header": HEADER_TRUNCATED,
    "truncated deflate stream": DEFLATE_TRUNCATED,
    "truncated trailer": TRAILER_TRUNCATED,
    "trailing data after the last member": TRAILING_DATA,
    "trailer mismatch": "a gzip member's trailer does not match its decoded data",
    "header checksum mismatch": (
        "a gzip member's header checksum does not match its header"
    ),
    "reserved flag bits set": "a gzip member sets a reserved flag bit",
    "compression method is not deflate": (
        "a gzip member's compression method is not deflate"
    ),
}
"""The message of each kind of rejection that a vector names in its detail."""

ACCEPTED = [vector for vector in ARTIFACT_VECTORS if "rejected" not in vector]
REJECTED = [vector for vector in ARTIFACT_VECTORS if "rejected" in vector]


def test_the_gzip_vectors_are_all_here() -> None:
    """Seven files that decode and eleven that do not."""
    assert len(ACCEPTED) == 7
    assert len(REJECTED) == 11


@pytest.mark.parametrize("vector", ACCEPTED, ids=[v["id"] for v in ACCEPTED])
def test_a_gzip_vector_decodes_to_its_content(vector: dict[str, Any]) -> None:
    """The decoded data is the content that the vector's digest covers."""
    data = bytes.fromhex(vector["input"]["raw_bytes_hex"])
    decoded = _decode(data)
    assert digest(decoded) == vector["sha256"] == content_sha256([data])


@pytest.mark.parametrize("vector", REJECTED, ids=[v["id"] for v in REJECTED])
def test_a_rejected_gzip_vector_is_rejected_by_the_decoder(
    vector: dict[str, Any],
) -> None:
    """Each vector fails with the message of the rule it breaks."""
    data = bytes.fromhex(vector["input"]["raw_bytes_hex"])
    assert vector["error"] == InvalidGzipError.code
    message = REJECTIONS[vector["detail"]]
    with raises_exactly(InvalidGzipError, message):
        _decoded([data])
    with raises_exactly(InvalidGzipError, message):
        _decoded(_bytewise(data))


# The files on which decoders in common use disagree, from the design review's
# probe of gzip: two members, a member followed by junk or by zero padding, and
# a member cut short, each as a vector of what provsnap decodes.

FIRST = gzip.compress(b"first member\n", mtime=0)
SECOND = gzip.compress(b"second member\n", mtime=0)


def test_two_members_decode_to_both() -> None:
    """A decoder that stops after the first member would get another answer."""
    assert _decode(FIRST + SECOND) == b"first member\nsecond member\n"
    assert content_sha256([FIRST + SECOND]) == digest(b"first member\nsecond member\n")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (FIRST + b"JUNK", TRAILING_DATA),
        (FIRST + bytes(512), TRAILING_DATA),
        (FIRST[:-6], TRAILER_TRUNCATED),
    ],
    ids=["trailing-junk", "zero-padding", "truncated"],
)
def test_the_files_that_decoders_disagree_on_are_rejected(
    data: bytes, message: str
) -> None:
    """Junk and zero padding are trailing data, and a cut member is truncated."""
    with raises_exactly(InvalidGzipError, message):
        _decoded([data])


def test_recompressed_bytes_decode_to_the_same_content() -> None:
    """The bytes as served change with the level and the time; the content does not."""
    payload = b"ATOM      1  N   VAL A   1       6.204  16.869   4.854\n" * 2000
    files = {
        gzip.compress(payload, 6, mtime=0),
        gzip.compress(payload, 9, mtime=0),
        gzip.compress(payload, 6, mtime=1),
    }
    assert len(files) > 1
    assert {_decode(file) for file in files} == {payload}


# Cost: the lock specification asks for nothing here, but a hostile file must
# not make decoding slower than its size. These tests count the bytes that zlib
# is given and the output it hands back in one step, which never depends on the
# machine.


@dataclass
class _Tally:
    """What every inflater of one decoding was given and gave back."""

    fed: int = 0
    steps: int = 0
    largest_input: int = 0
    largest_output: int = 0
    inflaters: list[object] = field(default_factory=list)


class _CountingInflater:
    """A zlib decompressor that records each step into a tally."""

    def __init__(self, tally: _Tally, inner: "zlib._Decompress") -> None:
        self._tally = tally
        self._inner = inner

    def decompress(self, data: bytes, max_length: int = 0) -> bytes:
        output = self._inner.decompress(data, max_length)
        self._tally.fed += len(data)
        self._tally.steps += 1
        self._tally.largest_input = max(self._tally.largest_input, len(data))
        self._tally.largest_output = max(self._tally.largest_output, len(output))
        return output

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def unconsumed_tail(self) -> bytes:
        return self._inner.unconsumed_tail

    @property
    def unused_data(self) -> bytes:
        return self._inner.unused_data


def _tally(monkeypatch: pytest.MonkeyPatch, chunks: list[bytes]) -> _Tally:
    tally = _Tally()
    real = zlib.decompressobj

    def counting(*, wbits: int) -> _CountingInflater:
        inflater = _CountingInflater(tally, real(wbits=wbits))
        tally.inflaters.append(inflater)
        return inflater

    monkeypatch.setattr(zlib, "decompressobj", counting)
    content_sha256(chunks)
    monkeypatch.undo()
    return tally


def _chunked(data: bytes, size: int) -> list[bytes]:
    return [data[start : start + size] for start in range(0, len(data), size)]


def test_the_limits_are_positive_and_bounded() -> None:
    """Each step reads a bounded input and writes a bounded output."""
    assert 0 < FIRST_STEP <= INPUT_LIMIT <= 1 << 20
    assert 0 < OUTPUT_LIMIT <= 1 << 24


def test_no_step_writes_more_than_the_output_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that expands a thousandfold is decoded in bounded steps."""
    zeros = bytes(5 * OUTPUT_LIMIT)
    tally = _tally(monkeypatch, [_member(zeros, level=9)])
    assert tally.largest_output == OUTPUT_LIMIT
    assert tally.largest_input <= INPUT_LIMIT


def test_one_large_chunk_costs_what_small_chunks_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each byte goes to zlib about once, however the chunks fall."""
    # Seeded noise, which deflate cannot shrink.
    data = random.Random(7).randbytes(4 * OUTPUT_LIMIT)  # noqa: S311 - seeded test data, not a secret
    member = _member(data, level=0)
    counts = []
    for size in (len(member), 1 << 16, 1 << 10):
        tally = _tally(monkeypatch, _chunked(member, size))
        assert tally.largest_input <= INPUT_LIMIT
        counts.append(tally.fed)
    assert max(counts) <= len(member) + 2 * INPUT_LIMIT


def test_many_members_in_one_chunk_cost_their_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The input zlib copies past each member stays in proportion to it."""
    members = [_member(b"") for _ in range(4000)]
    file = b"".join(members)
    tally = _tally(monkeypatch, [file])
    assert len(tally.inflaters) == 4000
    assert tally.fed <= 3 * len(file)
    assert content_sha256([file]) == digest(b"")


def test_a_long_name_is_read_in_small_steps() -> None:
    """A name of 100 KiB decodes, whatever the chunks."""
    member = _member(DATA, name=b"n" * 100_000, comment=b"c" * 3000)
    assert _content(member) == digest(DATA)
