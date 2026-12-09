# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on roots, sequences, and artifacts.

Covers "The Merkle Tree Hash", "The Data Root", "The License Root",
"The Record-Set Digest", "The Sequence Digest", and "Artifacts" in the lock
specification (`docs/spec/lock-v1.md`). They cover the data root and the
license root of index rows in any order, the record-set digest, the sequence
digest and its join key, and an artifact's `raw_sha256` and `content_sha256`,
with gzip decoded. Gzip files are built member by member here, with every
optional header field, so that faults can be planted at known places; provsnap
reads each file in chunks of random sizes.
"""

import itertools
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from hypothesis import given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    BAD_DIGESTS,
    BAD_LICENSE_IDS,
    BAD_RECORD_IDS,
    DIGESTS,
    LICENSE_IDS,
    RECORD_IDS,
    SURROGATES,
    agree,
)

from oracle.lockv1 import content_sha256 as oracle_content_sha256
from oracle.lockv1 import data_root as oracle_data_root
from oracle.lockv1 import join_key, merkle_root
from oracle.lockv1 import license_root as oracle_license_root
from oracle.lockv1 import raw_sha256 as oracle_raw_sha256
from oracle.lockv1 import record_set_digest as oracle_record_set_digest
from oracle.lockv1 import sequence_sha256 as oracle_sequence_sha256
from provsnap._core.artifacts import content_sha256, raw_sha256
from provsnap._core.canonical import format_digest
from provsnap._core.merkle import (
    data_root,
    license_root,
    merkle_tree_hash,
    record_set_digest,
)
from provsnap._core.sequences import sequence_join_key, sequence_sha256

GZIP_INVALID = "artifact.gzip_invalid"
INVALID_VALUE = "record.invalid_value"


@given(st.lists(st.binary(max_size=8), max_size=70))
def test_merkle_tree_hashes_agree(leaves: list[bytes]) -> None:
    """Both build one tree over any number of leaves."""
    agree(
        lambda: format_digest(merkle_tree_hash(leaves)),
        lambda: merkle_root(leaves),
        ACCEPTED,
    )


type Row = dict[str, object]


@st.composite
def index_rows(draw: st.DrawFn) -> list[Row]:
    """Draw the rows of an index, in random order.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        Rows with `_id`, `_record_sha256`, and `_license`, each `_id`
        once.
    """
    ids = draw(st.lists(RECORD_IDS, max_size=20, unique=True))
    return [
        {
            "_id": record_id,
            "_record_sha256": draw(DIGESTS),
            "_license": draw(LICENSE_IDS),
        }
        for record_id in ids
    ]


ROW_FAULTS: dict[str, tuple[st.SearchStrategy[object], str]] = {
    "_id": (BAD_RECORD_IDS, "record.invalid_id"),
    "null _id": (st.none(), "canonical.null_not_allowed"),
    "number _id": (st.sampled_from((1, 1.5, True)), "canonical.type_mismatch"),
    "_record_sha256": (st.none() | st.just(1) | BAD_DIGESTS, INVALID_VALUE),
    "_license": (st.none() | st.just(1) | BAD_LICENSE_IDS, INVALID_VALUE),
}
"""A bad value of one column of an index row, and its condition: an `_id` is
checked as it is in a record, and a bad `_record_sha256` or `_license` is
`record.invalid_value`, whatever the bad value is."""


@st.composite
def faulty_index_rows(draw: st.DrawFn, column: str) -> tuple[list[Row], str]:
    """Draw index rows in random order, with at most one fault.

    Args:
        draw: Hypothesis's draw function.
        column: The leaf column of the root: `_record_sha256` or `_license`.

    Returns:
        The rows, and the condition that the fault gives, or `ACCEPTED`.
    """
    rows = draw(index_rows())
    fault = draw(
        st.sampled_from(("none", "duplicate", "_id", "null _id", "number _id", column))
    )
    if fault == "none" or not rows:
        return rows, ACCEPTED
    at = draw(st.integers(0, len(rows) - 1))
    if fault == "duplicate":
        # The same _id with another leaf value: a repeat is a repeated _id,
        # not a repeated row.
        twin = rows[at] | {
            "_record_sha256": draw(
                DIGESTS.filter(lambda value: value != rows[at]["_record_sha256"])
            ),
            "_license": draw(
                LICENSE_IDS.filter(lambda value: value != rows[at]["_license"])
            ),
        }
        rows.insert(draw(st.integers(0, len(rows))), twin)
        return rows, "record.duplicate_id"
    values, code = ROW_FAULTS[fault]
    rows[at] = rows[at] | {
        fault.removeprefix("null ").removeprefix("number "): draw(values)
    }
    return rows, code


@given(faulty_index_rows("_record_sha256"))
def test_data_roots_agree(case: tuple[list[Row], str]) -> None:
    """Both give index rows one data root in any order."""
    rows, code = case
    agree(
        lambda: data_root([(row["_id"], row["_record_sha256"]) for row in rows]),
        lambda: oracle_data_root(rows),
        code,
    )


@given(faulty_index_rows("_license"))
def test_license_roots_agree(case: tuple[list[Row], str]) -> None:
    """Both give index rows one license root in any order."""
    rows, code = case
    agree(
        lambda: license_root([(row["_id"], row["_license"]) for row in rows]),
        lambda: oracle_license_root(rows),
        code,
    )


@given(DIGESTS, DIGESTS, DIGESTS)
def test_record_set_digests_agree(root: str, schema: str, licenses: str) -> None:
    """Both join a record set's three digests into one."""
    agree(
        lambda: record_set_digest(root, schema, licenses),
        lambda: oracle_record_set_digest(root, schema, licenses),
        ACCEPTED,
    )


ASCII_WHITESPACE = " \t\n\r\x0c\x0b"
RESIDUES = st.text(
    st.sampled_from("ACDEFGHIKLMNPQRSTVWYXUBZJOacdefghiklmnpqrstvwyxuo"), max_size=30
)
NOT_RESIDUES = st.sampled_from(
    (
        "(MSE)",
        "*",
        "-",
        ".",
        "1",
        "\xe9",
        "\uff21",
        "\xa0",
        "\u3000",
        "\u2028",
        "\x00",
        "\x7f",
        "\u0130",
        "\U0001d400",
    )
)


@st.composite
def sequences(draw: st.DrawFn) -> tuple[str, str]:
    """Draw a residue string, perhaps with one kind of fault.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The string, and the condition that its fault gives, or `ACCEPTED`.
    """
    letters = draw(RESIDUES.filter(bool))
    spaced = "".join(
        draw(st.text(ASCII_WHITESPACE, max_size=2)) + letter for letter in letters
    )
    fault = draw(st.sampled_from(("none", "none", "character", "surrogate", "empty")))
    at = draw(st.integers(0, len(spaced)))
    if fault == "character":
        return spaced[:at] + draw(NOT_RESIDUES) + spaced[
            at:
        ], "sequence.invalid_character"
    if fault == "surrogate":
        return spaced[:at] + draw(SURROGATES) + spaced[at:], "canonical.invalid_unicode"
    if fault == "empty":
        return draw(st.text(ASCII_WHITESPACE, max_size=4)), "sequence.empty"
    return spaced, ACCEPTED


@given(sequences())
def test_sequence_digests_agree(case: tuple[str, str]) -> None:
    """Both give a residue string one digest, or reject it alike."""
    sequence, code = case
    agree(
        lambda: sequence_sha256(sequence),
        lambda: oracle_sequence_sha256(sequence),
        code,
    )


MOLECULE_TYPES = ("protein", "dna", "rna", "na_hybrid", "other")


@given(st.data(), sequences())
def test_sequence_join_keys_agree(data: st.DataObject, case: tuple[str, str]) -> None:
    """Both join on the molecule type and the digest, never the digest alone."""
    sequence, code = case
    molecule_type = data.draw(st.sampled_from(MOLECULE_TYPES))
    if code == ACCEPTED and data.draw(st.booleans()):
        molecule_type = data.draw(st.sampled_from(("DNA", "Protein", "", "peptide")))
        code = INVALID_VALUE
    agree(
        lambda: sequence_join_key(molecule_type, sequence_sha256(sequence)),
        lambda: join_key(molecule_type, sequence),
        code,
    )


_FTEXT, _FHCRC, _FEXTRA, _FNAME, _FCOMMENT = 0x01, 0x02, 0x04, 0x08, 0x10


@st.composite
def gzip_members(draw: st.DrawFn, data: bytes) -> bytes:
    """Write one gzip member (RFC 1952) of some data.

    Every optional header field may be present, and the DEFLATE stream may be
    flushed in the middle, which splits it into more blocks.

    Args:
        draw: Hypothesis's draw function.
        data: The member's decoded data.

    Returns:
        The member's bytes.
    """
    flags = draw(st.integers(0, 0x1F))
    header = b"\x1f\x8b\x08" + bytes([flags]) + draw(st.binary(min_size=6, max_size=6))
    if flags & _FEXTRA:
        extra = draw(st.binary(max_size=12))
        header += struct.pack("<H", len(extra)) + extra
    for flag in (_FNAME, _FCOMMENT):
        if flags & flag:
            header += draw(st.binary(max_size=10)).replace(b"\x00", b"") + b"\x00"
    if flags & _FHCRC:
        header += struct.pack("<H", zlib.crc32(header) & 0xFFFF)
    level = draw(st.integers(0, 9))
    compressor = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)
    cut = draw(st.integers(0, len(data)))
    stream = compressor.compress(data[:cut])
    if draw(st.booleans()):
        stream += compressor.flush(zlib.Z_FULL_FLUSH)
    stream += compressor.compress(data[cut:]) + compressor.flush()
    trailer = struct.pack("<II", zlib.crc32(data), len(data) % 2**32)
    return header + stream + trailer


@dataclass(frozen=True, slots=True)
class GzipFile:
    """A valid gzip file, and where each of its members ends.

    Attributes:
        data: The file's bytes.
        ends: The offset just past each member, in order.
    """

    data: bytes
    ends: tuple[int, ...]

    def member(self, draw: st.DrawFn) -> tuple[int, int]:
        """Draw one member.

        Args:
            draw: Hypothesis's draw function.

        Returns:
            The offsets at which it starts and just past where it ends.
        """
        index = draw(st.integers(0, len(self.ends) - 1))
        return (0, *self.ends)[index], self.ends[index]

    def flipped(self, draw: st.DrawFn, at: int) -> bytes:
        """Change one byte of the file.

        Args:
            draw: Hypothesis's draw function.
            at: The offset of the byte.

        Returns:
            The file with that byte changed to another value.
        """
        return _set_byte(self.data, at, self.data[at] ^ draw(st.integers(1, 255)))


@st.composite
def gzip_files(draw: st.DrawFn) -> GzipFile:
    """Draw a valid gzip file of one or more members, some perhaps empty.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The file.
    """
    parts = draw(
        st.lists(st.binary(max_size=300) | st.just(b""), min_size=1, max_size=3)
    )
    if draw(st.booleans()):
        # Content that is itself gzip: exactly one layer is removed.
        parts[0] = draw(gzip_members(parts[0]))
    members = [draw(gzip_members(part)) for part in parts]
    ends = tuple(itertools.accumulate(len(member) for member in members))
    return GzipFile(b"".join(members), ends)


def _set_byte(data: bytes, at: int, value: int) -> bytes:
    return data[:at] + bytes([value]) + data[at + 1 :]


type Expected = str | frozenset[str]
type GzipFault = Callable[[st.DrawFn, GzipFile], tuple[bytes, Expected]]


def _truncated(draw: st.DrawFn, file: GzipFile) -> tuple[bytes, Expected]:
    # Cut short: valid only before the magic is complete, or between members.
    cut = draw(st.integers(0, len(file.data) - 1))
    return file.data[:cut], ACCEPTED if cut < 2 or cut in file.ends else GZIP_INVALID


TRAILING = st.sampled_from(
    (
        b"\x00",
        b"\x00" * 8,
        b"x",
        b"\n",
        b"\x1f",
        b"\x1f\x8b",
        b"\x1f\x8b\x08\x00",
        b"\x8b\x1f",
    )
) | st.binary(min_size=1, max_size=9).filter(lambda tail: tail[:1] != b"\x1f")
"""Bytes after the last member that make the file invalid: trailing data, zero
padding, or the start of a member that is not complete."""


def _header_crc(draw: st.DrawFn, file: GzipFile) -> tuple[bytes, Expected]:
    start, _ = file.member(draw)
    if not file.data[start + 3] & _FHCRC:
        return file.data, ACCEPTED
    return file.flipped(draw, _header_crc_offset(file.data, start)), GZIP_INVALID


def _ignored_header_byte(draw: st.DrawFn, file: GzipFile) -> tuple[bytes, Expected]:
    # The modification time, the extra flags, and the operating system, which a
    # decoder ignores unless a header checksum covers them.
    start, _ = file.member(draw)
    if file.data[start + 3] & _FHCRC:
        return file.data, ACCEPTED
    at = start + draw(st.integers(4, 9))
    return _set_byte(file.data, at, draw(st.integers(0, 255))), ACCEPTED


def _reserved_flag(draw: st.DrawFn, file: GzipFile) -> tuple[bytes, Expected]:
    at = file.member(draw)[0] + 3
    bit = draw(st.sampled_from((0x20, 0x40, 0x80, 0xE0)))
    return _set_byte(file.data, at, file.data[at] | bit), GZIP_INVALID


def _method(draw: st.DrawFn, file: GzipFile) -> tuple[bytes, Expected]:
    method = draw(st.integers(0, 255).filter(lambda value: value != 8))
    return _set_byte(file.data, file.member(draw)[0] + 2, method), GZIP_INVALID


GZIP_FAULTS: dict[str, GzipFault] = {
    "none": lambda _, file: (file.data, ACCEPTED),
    "truncated": _truncated,
    "trailing": lambda draw, file: (file.data + draw(TRAILING), GZIP_INVALID),
    "crc": lambda draw, file: (
        file.flipped(draw, file.member(draw)[1] - 8 + draw(st.integers(0, 3))),
        GZIP_INVALID,
    ),
    "size": lambda draw, file: (
        file.flipped(draw, file.member(draw)[1] - 4 + draw(st.integers(0, 3))),
        GZIP_INVALID,
    ),
    "header crc": _header_crc,
    "reserved flag": _reserved_flag,
    "method": _method,
    "ignored header byte": _ignored_header_byte,
    "flipped": lambda draw, file: (
        file.flipped(draw, draw(st.integers(2, len(file.data) - 1))),
        frozenset({ACCEPTED, GZIP_INVALID}),
    ),
}
"""Each fault of a gzip file, and its outcome. A byte flipped at random may leave
the file valid or not, which only a decoder can tell."""

PLAIN = st.binary(max_size=200).filter(
    lambda raw: raw[:2] != b"\x1f\x8b"
) | st.sampled_from((b"", b"\x1f", b"\x8b\x1f", b"\x1f\x8a\x08"))
"""Bytes that are not a gzip file, which are their own content."""


@st.composite
def artifacts(draw: st.DrawFn) -> tuple[bytes, Expected]:
    """Draw an artifact's bytes, perhaps with one fault in its gzip encoding.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The bytes, and their outcome.
    """
    kind = draw(st.sampled_from(("plain", "none", *sorted(GZIP_FAULTS))))
    if kind == "plain":
        return draw(PLAIN), ACCEPTED
    return GZIP_FAULTS[kind](draw, draw(gzip_files()))


def _header_crc_offset(data: bytes, start: int) -> int:
    flags, at = data[start + 3], start + 10
    if flags & _FEXTRA:
        at += 2 + struct.unpack("<H", data[at : at + 2])[0]
    for flag in (_FNAME, _FCOMMENT):
        if flags & flag:
            at = data.index(b"\x00", at) + 1
    return at


@st.composite
def chunked(draw: st.DrawFn, data: bytes) -> list[bytes]:
    """Split bytes into chunks of random sizes, empty chunks among them.

    Args:
        draw: Hypothesis's draw function.
        data: The bytes.

    Returns:
        The chunks, which join to `data`.
    """
    cuts = sorted(draw(st.lists(st.integers(0, len(data)), max_size=6)))
    bounds = [0, *cuts, len(data)]
    return [data[start:end] for start, end in itertools.pairwise(bounds)]


@given(st.data(), artifacts())
def test_content_digests_agree(
    data: st.DataObject, case: tuple[bytes, Expected]
) -> None:
    """Both give an artifact one `content_sha256`, or reject it alike."""
    artifact, code = case
    chunks = data.draw(chunked(artifact))
    agree(lambda: content_sha256(chunks), lambda: oracle_content_sha256(artifact), code)


@given(st.data(), st.binary(max_size=300))
def test_raw_digests_agree(data: st.DataObject, artifact: bytes) -> None:
    """Both hash an artifact's bytes as served, in any chunks."""
    chunks = data.draw(chunked(artifact))
    agree(lambda: raw_sha256(chunks), lambda: oracle_raw_sha256(artifact), ACCEPTED)
