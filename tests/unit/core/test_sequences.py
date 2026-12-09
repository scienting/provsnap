# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the sequence digest and the sequence join key.

Covers "The Sequence Digest" in the lock specification (`docs/spec/lock-v1.md`),
and ADR 0022.
"""

import string

import pytest
from exact_errors import raises_exactly

from provsnap._core.canonical import digest
from provsnap._core.errors import (
    EmptySequenceError,
    InvalidRecordValueError,
    InvalidSequenceCharacterError,
    InvalidUnicodeError,
    TypeMismatchError,
)
from provsnap._core.sequences import (
    MOLECULE_TYPES,
    canonical_sequence,
    sequence_join_key,
    sequence_sha256,
)


def test_every_ascii_letter_maps_to_uppercase() -> None:
    """Lowercase ASCII letters become uppercase, and uppercase ones stay."""
    letters = string.ascii_lowercase + string.ascii_uppercase
    assert canonical_sequence(letters) == (string.ascii_uppercase * 2).encode()


@pytest.mark.parametrize("space", [" ", "\t", "\n", "\r", "\f", "\v"])
def test_each_ascii_whitespace_byte_is_removed(space: str) -> None:
    """The six whitespace bytes are dropped wherever they are."""
    assert canonical_sequence(f"{space}MK{space}{space}V{space}") == b"MKV"


@pytest.mark.parametrize(
    ("sequence", "byte"),
    [
        ("MK(MSE)V", "28"),
        ("MKV*", "2a"),
        ("ACGT-ACGT", "2d"),
        ("MKV1", "31"),
        ("MK\xa0V", "c2"),
        ("MK" + chr(0x019B) + "V", "c6"),
        ("MK" + chr(0xFF21) + "V", "ef"),
        ("MK\x00V", "00"),
        ("@", "40"),
        ("[", "5b"),
        ("`", "60"),
        ("{", "7b"),
    ],
)
def test_any_other_byte_is_invalid(sequence: str, byte: str) -> None:
    """The first offending byte is named; nothing is stripped."""
    message = (
        f"the sequence holds the byte 0x{byte}, which is neither an ASCII"
        " letter nor ASCII whitespace"
    )
    with raises_exactly(InvalidSequenceCharacterError, message):
        canonical_sequence(sequence)


@pytest.mark.parametrize("sequence", ["", " ", "\n\t "])
def test_a_sequence_needs_a_letter(sequence: str) -> None:
    """Nothing left is an empty sequence."""
    with raises_exactly(EmptySequenceError, "the sequence holds no letter"):
        canonical_sequence(sequence)


def test_an_invalid_byte_is_reported_before_emptiness() -> None:
    """A byte that is not a letter is reported before an empty sequence."""
    with raises_exactly(
        InvalidSequenceCharacterError,
        "the sequence holds the byte 0x2a, which is neither an ASCII letter nor"
        " ASCII whitespace",
    ):
        canonical_sequence(" * ")


def test_a_sequence_is_a_string_of_scalar_values() -> None:
    """Bytes and surrogates fail before any byte is read."""
    with raises_exactly(TypeMismatchError, "expected a string, not bytes"):
        canonical_sequence(b"MKV")
    with raises_exactly(
        InvalidUnicodeError,
        "U+D800 is a surrogate code point, not a Unicode scalar value",
    ):
        canonical_sequence("MK\ud800")


def test_the_sequence_digest_hashes_the_letters() -> None:
    """Case and whitespace give the same digest."""
    assert sequence_sha256("mqifv KTLTG\n") == digest(b"MQIFVKTLTG")


@pytest.mark.parametrize("molecule_type", MOLECULE_TYPES)
def test_the_join_key_pairs_the_molecule_type_and_the_digest(
    molecule_type: str,
) -> None:
    """The digest alone is not a key."""
    sha = sequence_sha256("ACGT")
    assert sequence_join_key(molecule_type, sha) == (molecule_type, sha)


@pytest.mark.parametrize(("value", "shown"), [("peptide", "'peptide'"), (1, "1")])
def test_a_join_key_needs_a_molecule_type(value: object, shown: str) -> None:
    """Only the five molecule types."""
    message = f"{shown} is not a molecule type: protein, dna, rna, na_hybrid, other"
    with raises_exactly(InvalidRecordValueError, message):
        sequence_join_key(value, sequence_sha256("ACGT"))


def test_a_join_key_needs_a_digest_string() -> None:
    """The second part is a digest string."""
    with raises_exactly(InvalidRecordValueError, "'ACGT' is not a digest string"):
        sequence_join_key("dna", "ACGT")
