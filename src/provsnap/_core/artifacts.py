# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The two digests of an artifact: `raw_sha256` and `content_sha256`.

Implements "`raw_sha256`", "`content_sha256`", and "Decoding Gzip" in the lock
specification (`docs/spec/lock-v1.md`). Both digests read the artifact as an
iterator of byte chunks, so an artifact never has to fit in memory, and the
result never depends on where the chunks split.

Decoding fails closed. A gzip file is decoded member by member with `zlib`,
and the digest is returned only after the last byte has been checked. A
truncated member, a corrupt stream, a checksum that does not match, and
trailing data each reject the artifact with `InvalidGzipError`.

Decoding also takes time in proportion to the artifact's size, whatever its
chunks and members. Each step gives `zlib` at most `INPUT_LIMIT` bytes, cut
from the chunk without copying it, and takes at most `OUTPUT_LIMIT` bytes of
output. Each member starts with a small step that doubles, so that the input
`zlib` copies past the end of a member stays in proportion to the member.

`decode_gzip` is the same decoder, for bytes that must be gzip, such as a
response body served with `Content-Encoding: gzip`. It hands the decoded data
to a sink, so that the network edge decodes with the decoder that the digest
uses and no other (ADR 0032), and can stop it at a cap on the decoded size.
"""

import hashlib
import struct
import zlib
from collections import deque
from collections.abc import Callable, Iterable

from provsnap._core.canonical import format_digest, misuse
from provsnap._core.errors import InvalidGzipError

GZIP_MAGIC = b"\x1f\x8b"
"""The two bytes that start a gzip file, RFC 1952."""

OUTPUT_LIMIT = 1 << 20
"""The most decoded bytes that one step of decoding produces."""

INPUT_LIMIT = 1 << 16
"""The most bytes of an artifact that one step of reading hands on."""

FIRST_STEP = 1 << 5
"""The bytes that the first step of a member, or of a name, reads."""

_HEADER_SIZE = 10
_TRAILER_SIZE = 8
_DEFLATE = 8
_FHCRC = 0x02
_FEXTRA = 0x04
_FNAME = 0x08
_FCOMMENT = 0x10
_RESERVED_FLAGS = 0xE0


class _ByteStream:
    """The bytes of an artifact, read on demand from its chunks.

    The bytes not yet read are kept as views of the chunks, so that taking a
    piece copies nothing.
    """

    def __init__(self, chunks: Iterable[bytes]) -> None:
        """Start before the first byte.

        Args:
            chunks: The artifact's bytes, in order, in chunks of any size.
        """
        self._chunks = iter(chunks)
        self._parts: deque[memoryview] = deque()

    def peek(self, size: int) -> bytes:
        """Return a copy of the next bytes without consuming them.

        Args:
            size: How many bytes to return; a header's few.

        Returns:
            The next `size` bytes, or fewer only at the end of the stream.
        """
        # Reading one chunk more than needed would change no result.
        while sum(len(part) for part in self._parts) < size:  # pragma: no mutate
            if not self._pull():
                break
        copied = bytearray()
        for part in self._parts:
            copied += part[: size - len(copied)]
        return bytes(copied)

    def read(self, size: int, part: str) -> bytes:
        """Consume exactly `size` bytes of one part of a gzip member.

        Args:
            size: How many bytes to consume; a header's few.
            part: The part being read, for the error message.

        Returns:
            A copy of the bytes.

        Raises:
            InvalidGzipError: If the stream ends first.
        """
        data = self.peek(size)
        if len(data) < size:
            msg = f"the file ends inside a gzip member's {part}"
            raise InvalidGzipError(msg)
        while size:
            first = self._parts.popleft()
            if len(first) > size:
                self._parts.appendleft(first[size:])
                break
            size -= len(first)
        return data

    def read_some(self, limit: int) -> memoryview:
        """Consume the next bytes, at most `limit` of them, without copying.

        Args:
            limit: The most bytes to consume.

        Returns:
            At least one byte, or none only at the end of the stream.
        """
        if not self._parts and not self._pull():
            return memoryview(b"")
        first = self._parts.popleft()
        if len(first) > limit:
            self._parts.appendleft(first[limit:])
        return first[:limit]

    def unread(self, data: bytes) -> None:
        """Put bytes back in front of the stream.

        Args:
            data: Bytes that were consumed but belong to what comes next.
        """
        if data:
            self._parts.appendleft(memoryview(data))

    def _pull(self) -> bool:
        for chunk in self._chunks:
            if type(chunk) is not bytes:
                raise misuse(chunk, "bytes as an artifact chunk")
            if chunk:
                self._parts.append(memoryview(chunk))
                return True
        return False


def raw_sha256(chunks: Iterable[bytes]) -> str:
    """Return the digest of an artifact's bytes exactly as served.

    Args:
        chunks: The artifact's bytes, in order, in chunks of any size.

    Returns:
        `raw_sha256`, as a digest string.

    Raises:
        InternalError: If a chunk is not `bytes`.
    """
    stream = _ByteStream(chunks)
    raw = hashlib.sha256()
    while data := stream.read_some(INPUT_LIMIT):
        raw.update(data)
    return format_digest(raw.digest())


def content_sha256(chunks: Iterable[bytes]) -> str:
    """Return the digest of an artifact's content.

    An artifact of at least two bytes that starts with `0x1F 0x8B` is a
    gzip file, and its content is the decoded data of every member, in order.
    Exactly one layer is removed: decoded data that is itself gzip is not
    decoded again. Any other artifact is its own content, and its
    `content_sha256` equals its `raw_sha256`.

    Args:
        chunks: The artifact's bytes, in order, in chunks of any size.

    Returns:
        `content_sha256`, as a digest string.

    Raises:
        InternalError: If a chunk is not `bytes`.
        InvalidGzipError: If a gzip file is truncated or corrupt, a checksum
            or length does not match, or data follows the last member.
    """
    stream = _ByteStream(chunks)
    content = hashlib.sha256()
    if stream.peek(len(GZIP_MAGIC)) != GZIP_MAGIC:
        while data := stream.read_some(INPUT_LIMIT):
            content.update(data)
    else:
        _decode_gzip(stream, content.update)
    return format_digest(content.digest())


def decode_gzip(chunks: Iterable[bytes], sink: Callable[[bytes], object]) -> None:
    """Decode a gzip file, every member in order, into a sink.

    The rules are those of "Decoding Gzip" in the lock specification, which
    `content_sha256` follows. Unlike `content_sha256`, this does not ask
    whether the bytes are gzip: they must start with a member, so an empty
    file is a truncated one, and a file that starts with any other byte is
    rejected.

    The sink is given the decoded data in pieces of at most `OUTPUT_LIMIT`
    bytes, in order, and a piece may be empty. It is given data before the
    end of the file has been checked, so a caller keeps none of it when this
    raises. A sink may raise to stop decoding, as one that counts the bytes
    against a cap does, and its error passes through unchanged.

    Args:
        chunks: The gzip file's bytes, in order, in chunks of any size.
        sink: Called with each piece of the decoded data.

    Raises:
        InternalError: If a chunk is not `bytes`.
        InvalidGzipError: If the file does not start with a gzip member, is
            truncated or corrupt, a checksum or length does not match, or data
            follows the last member.
    """
    stream = _ByteStream(chunks)
    # The rule for what follows a member applies to the first one too: only a
    # start that a member could have goes on, to be checked as a header.
    if not GZIP_MAGIC.startswith(stream.peek(len(GZIP_MAGIC))):
        msg = "the file does not start with a gzip member"
        raise InvalidGzipError(msg)
    _decode_gzip(stream, sink)


def _decode_gzip(stream: _ByteStream, sink: Callable[[bytes], object]) -> None:
    # Every member in turn, until no byte remains.
    while True:
        _skip_member_header(stream)
        _inflate_member(stream, sink)
        rest = stream.peek(len(GZIP_MAGIC))
        if not rest:
            return
        # What follows a member must start another one: a lone 0x1F is the
        # start of a truncated member, and anything else is trailing data.
        if not GZIP_MAGIC.startswith(rest):
            msg = "data that is not a gzip member follows the last member"
            raise InvalidGzipError(msg)


def _skip_member_header(stream: _ByteStream) -> None:
    # The method must be deflate, no reserved flag bit may be set, and a header
    # checksum, when present, must match. The modification time, the extra
    # flags, the operating system, and the text flag are ignored.
    header = stream.read(_HEADER_SIZE, "header")
    if header[2] != _DEFLATE:
        msg = "a gzip member's compression method is not deflate"
        raise InvalidGzipError(msg)
    flags = header[3]
    if flags & _RESERVED_FLAGS:
        msg = "a gzip member sets a reserved flag bit"
        raise InvalidGzipError(msg)
    crc = zlib.crc32(header)
    if flags & _FEXTRA:
        size = stream.read(2, "header")
        extra = stream.read(int.from_bytes(size, "little"), "header")
        crc = zlib.crc32(size + extra, crc)
    if flags & _FNAME:
        crc = _skip_zero_terminated(stream, crc)
    if flags & _FCOMMENT:
        crc = _skip_zero_terminated(stream, crc)
    if flags & _FHCRC:
        stored = stream.read(2, "header")
        if int.from_bytes(stored, "little") != crc & 0xFFFF:
            msg = "a gzip member's header checksum does not match its header"
            raise InvalidGzipError(msg)


def _skip_zero_terminated(stream: _ByteStream, crc: int) -> int:
    # Skips a filename or a comment, and returns the header CRC with its
    # bytes, the terminating zero included. It reads in small steps, so that
    # what it copies stays in proportion to the field.
    while True:
        data = bytes(stream.read_some(FIRST_STEP))
        if not data:
            msg = "the file ends inside a gzip member's header"
            raise InvalidGzipError(msg)
        end = data.find(b"\x00")
        if end >= 0:
            stream.unread(data[end + 1 :])
            return zlib.crc32(data[: end + 1], crc)
        crc = zlib.crc32(data, crc)


def _inflate_member(stream: _ByteStream, sink: Callable[[bytes], object]) -> None:
    # The deflate stream must decode up to and including its final block, and
    # the trailer must match what it decoded.
    # A complete member always ends in its trailer, so input remains for zlib
    # until the stream's final block, even when zlib still holds output for
    # input it has already consumed. Past the final block, zlib keeps the rest
    # of its input as unused_data, which goes back to the stream.
    inflater = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
    crc = 0
    size = 0
    step = FIRST_STEP
    while not inflater.eof:
        data = inflater.unconsumed_tail or stream.read_some(step)
        if not data:
            msg = "the file ends inside a gzip member's deflate stream"
            raise InvalidGzipError(msg)
        # The step doubles up to INPUT_LIMIT; another growth would change only
        # the number of steps.
        step = min(2 * step, INPUT_LIMIT)  # pragma: no mutate
        try:
            output = inflater.decompress(data, OUTPUT_LIMIT)
        except zlib.error as error:
            msg = "a gzip member's deflate stream is corrupt"
            raise InvalidGzipError(msg) from error
        crc = zlib.crc32(output, crc)
        size += len(output)
        sink(output)
    stream.unread(inflater.unused_data)
    trailer = stream.read(_TRAILER_SIZE, "trailer")
    if trailer != struct.pack("<II", crc, size & 0xFFFFFFFF):
        msg = "a gzip member's trailer does not match its decoded data"
        raise InvalidGzipError(msg)
