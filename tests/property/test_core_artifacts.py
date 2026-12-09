# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of `content_sha256`, `decode_gzip`, and the sequence digest.

Covers "Artifacts" and "The Sequence Digest" in the lock specification
(`docs/spec/lock-v1.md`).
"""

import gzip
import io
import itertools
import string

from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.artifacts import content_sha256, decode_gzip
from provsnap._core.canonical import digest
from provsnap._core.errors import InvalidGzipError
from provsnap._core.sequences import canonical_sequence

PARTS = st.lists(st.binary(max_size=300), min_size=1, max_size=4)
LEVELS = st.integers(0, 9)


def _chunks(data: bytes, cuts: list[int]) -> list[bytes]:
    points = sorted({cut % (len(data) + 1) for cut in cuts})
    edges = [0, *points, len(data)]
    return [data[start:end] for start, end in itertools.pairwise(edges)]


@given(PARTS, LEVELS, st.lists(st.integers(0, 10_000), max_size=8))
def test_the_content_of_gzip_members_is_their_joined_data(
    parts: list[bytes], level: int, cuts: list[int]
) -> None:
    """Members of any size and level, in chunks split anywhere."""
    file = b"".join(gzip.compress(part, compresslevel=level, mtime=0) for part in parts)
    expected = digest(b"".join(parts))
    assert content_sha256(_chunks(file, cuts)) == expected


MEMBERS = st.lists(
    st.tuples(
        st.binary(max_size=300),
        LEVELS,
        st.integers(0, 2**32 - 1),
        st.text(alphabet=string.ascii_letters + string.digits + "._-", max_size=12),
    ),
    min_size=1,
    max_size=4,
)
"""Members as the standard library writes them: data, level, time, and name."""


def _member(data: bytes, level: int, mtime: int, name: str) -> bytes:
    # A name, when there is one, sets the `FNAME` field.
    buffer = io.BytesIO()
    with gzip.GzipFile(
        filename=name, mode="wb", fileobj=buffer, compresslevel=level, mtime=mtime
    ) as file:
        file.write(data)
    return buffer.getvalue()


@given(MEMBERS, st.lists(st.integers(0, 10_000), max_size=8))
def test_the_decoder_agrees_with_the_standard_library_on_valid_gzip(
    members: list[tuple[bytes, int, int, str]], cuts: list[int]
) -> None:
    """Valid gzip decodes to what `gzip.decompress` gives, in chunks split anywhere."""
    file = b"".join(_member(*member) for member in members)
    pieces: list[bytes] = []
    decode_gzip(_chunks(file, cuts), pieces.append)
    assert b"".join(pieces) == gzip.decompress(file)
    assert b"".join(pieces) == b"".join(member[0] for member in members)
    assert content_sha256([file]) == digest(b"".join(pieces))


@given(st.binary(max_size=300), st.lists(st.integers(0, 10_000), max_size=8))
def test_a_file_that_does_not_start_as_gzip_is_its_own_content(
    data: bytes, cuts: list[int]
) -> None:
    """Without the magic bytes, `content_sha256` equals `raw_sha256`."""
    if data.startswith(b"\x1f\x8b"):
        data = b"x" + data
    assert content_sha256(_chunks(data, cuts)) == digest(data)


@given(st.binary(max_size=200), LEVELS, st.data())
def test_every_truncated_member_is_rejected(
    data: bytes, level: int, draw: st.DataObject
) -> None:
    """A proper prefix of a member, of at least two bytes, never passes."""
    member = gzip.compress(data, compresslevel=level, mtime=0)
    end = draw.draw(st.integers(2, len(member) - 1))
    try:
        content_sha256([member[:end]])
    except InvalidGzipError:
        return
    raise AssertionError(end)


@given(st.binary(max_size=200), st.binary(min_size=1, max_size=20))
def test_any_trailing_data_is_rejected(data: bytes, rest: bytes) -> None:
    """Bytes after the last member must be a whole member."""
    member = gzip.compress(data, mtime=0)
    try:
        content_sha256([member + rest])
    except InvalidGzipError:
        return
    raise AssertionError(rest)


SEQUENCES = st.text(alphabet=string.ascii_letters + " \t\n\r\f\v", max_size=40)


@given(SEQUENCES.filter(lambda text: any(c in string.ascii_letters for c in text)))
def test_case_and_whitespace_never_change_a_sequence(sequence: str) -> None:
    """Only the letters count, in uppercase."""
    letters = "".join(c for c in sequence if c in string.ascii_letters)
    assert canonical_sequence(sequence) == bytes(letters, "ascii").translate(
        bytes.maketrans(
            string.ascii_lowercase.encode(), string.ascii_uppercase.encode()
        )
    )
    assert canonical_sequence(sequence.swapcase()) == canonical_sequence(sequence)
