# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The artifact digests and strict gzip decoding.

This module implements "Artifacts" in the lock specification
(`docs/spec/lock-v1.md`).

The header, the member boundaries, the trailer, and trailing data are read
here, byte by byte, from RFC 1952. Only the DEFLATE blocks between them go to
`zlib` as a raw stream, whose end and leftover bytes are checked here too.
"""

import zlib

from .canonical import digest
from .errors import fail

_GZIP_MAGIC = b"\x1f\x8b"
_RESERVED_FLAGS = 0xE0
_FHCRC, _FEXTRA, _FNAME, _FCOMMENT = 0x02, 0x04, 0x08, 0x10


def raw_sha256(data: bytes) -> str:
    """Compute `raw_sha256`, the digest of the bytes as served.

    Args:
        data: The artifact's bytes.

    Returns:
        Their digest string.
    """
    return digest(data)


def content_bytes(data: bytes) -> bytes:
    """Find the bytes `C` that `content_sha256` covers.

    Args:
        data: The artifact's bytes `B`.

    Returns:
        One layer of gzip removed when `B` starts with `0x1F 0x8B`;
        otherwise `B` itself.

    Raises:
        LockV1Error: `artifact.gzip_invalid` for a gzip file that is truncated,
            corrupt, or followed by other data.
    """
    return gunzip(data) if data[:2] == _GZIP_MAGIC else data


def content_sha256(data: bytes) -> str:
    """Compute `content_sha256`, the digest of `content_bytes`.

    Args:
        data: The artifact's bytes.

    Returns:
        The digest string of `content_bytes`.

    Raises:
        LockV1Error: `artifact.gzip_invalid` for a gzip file that is truncated,
            corrupt, or followed by other data.
    """
    return digest(content_bytes(data))


def gunzip(data: bytes) -> bytes:
    """Decode every member of a gzip file, failing closed.

    The checks are those of "Decoding Gzip" in the lock specification.

    Args:
        data: A gzip file: one or more members and nothing else.

    Returns:
        The decoded data of every member, concatenated in order.

    Raises:
        LockV1Error: `artifact.gzip_invalid` for a gzip file that is truncated,
            corrupt, or followed by other data, or that does not start with a member.
    """
    view, out, pos = memoryview(data), [], 0
    while True:
        pos = _skip_header(data, pos)
        inflater = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
        try:
            member = inflater.decompress(view[pos:]) + inflater.flush()
        except zlib.error as error:
            fail("artifact.gzip_invalid", f"corrupt deflate stream: {error}")
        if not inflater.eof:
            fail("artifact.gzip_invalid", "truncated deflate stream")
        trailer = inflater.unused_data[:8]
        if len(trailer) < 8:
            fail("artifact.gzip_invalid", "truncated trailer")
        crc, size = (
            int.from_bytes(trailer[:4], "little"),
            int.from_bytes(trailer[4:], "little"),
        )
        if crc != zlib.crc32(member) or size != len(member) % 2**32:
            fail("artifact.gzip_invalid", "trailer mismatch")
        out.append(member)
        pos = len(data) - len(inflater.unused_data) + 8
        if pos == len(data):
            return b"".join(out)
        if data[pos] != _GZIP_MAGIC[0] or data[pos + 1 : pos + 2] not in {b"", b"\x8b"}:
            fail("artifact.gzip_invalid", "trailing data after the last member")


def _skip_header(data: bytes, start: int) -> int:
    """Check one member header, as RFC 1952 lays it out; find its DEFLATE data."""
    if len(data) < start + 10:
        fail("artifact.gzip_invalid", "truncated header")
    if data[start : start + 2] != _GZIP_MAGIC:
        fail("artifact.gzip_invalid", "a member starts with 0x1F 0x8B")
    method, flags = data[start + 2], data[start + 3]
    if method != 8:
        fail("artifact.gzip_invalid", "compression method is not deflate")
    if flags & _RESERVED_FLAGS:
        fail("artifact.gzip_invalid", "reserved flag bits set")
    pos = start + 10
    if flags & _FEXTRA:
        pos += 2 + int.from_bytes(data[pos : pos + 2], "little")
    for flag in (_FNAME, _FCOMMENT):
        if flags & flag and pos <= len(data):
            end = data.find(b"\x00", pos)
            pos = len(data) + 1 if end < 0 else end + 1
    if flags & _FHCRC:
        if len(data) >= pos + 2:
            expected = zlib.crc32(data[start:pos]) & 0xFFFF
            if int.from_bytes(data[pos : pos + 2], "little") != expected:
                fail("artifact.gzip_invalid", "header checksum mismatch")
        pos += 2
    if pos > len(data):
        fail("artifact.gzip_invalid", "truncated header")
    return pos
