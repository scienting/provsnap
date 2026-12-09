# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The sequence digest and the sequence join key.

Implements "The Digest" and "The Join Key" in the lock specification
(`docs/spec/lock-v1.md`): `sequence_sha256`, and the pair on which two records
hold the same sequence. Every step works on ASCII bytes with a stated list, so
no digest depends on the Unicode tables of the interpreter. ADR 0022, The
Sequence Digest and Its Alphabet, gives the reasons.
"""

import re

from provsnap._core.canonical import check_string, digest, is_digest_string
from provsnap._core.errors import (
    EmptySequenceError,
    InvalidRecordValueError,
    InvalidSequenceCharacterError,
)

MOLECULE_TYPES = ("protein", "dna", "rna", "na_hybrid", "other")
"""The closed list of molecule types."""

_ASCII_WHITESPACE = b" \t\n\r\f\v"
_ASCII_UPPERCASE = bytes.maketrans(
    b"abcdefghijklmnopqrstuvwxyz", b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"
)
_NOT_AN_UPPERCASE_LETTER = re.compile(rb"[^A-Z]")


def canonical_sequence(sequence: object) -> bytes:
    """Return the bytes that the sequence digest hashes.

    The UTF-8 bytes of the sequence lose the six ASCII whitespace bytes, and
    `a` to `z` become `A` to `Z`. Every byte left must then be `A`
    to `Z`: nothing is stripped or replaced to make a sequence pass.

    Args:
        sequence: The residue string, in the source's canonical one-letter
            form.

    Returns:
        The uppercase letters, in order.

    Raises:
        TypeMismatchError: If `sequence` is not a `str`.
        InvalidUnicodeError: If it holds a surrogate.
        InvalidSequenceCharacterError: If a byte is neither an ASCII letter
            nor ASCII whitespace, such as `(`, `*`, `-`, a digit, or any
            byte of a non-ASCII character.
        EmptySequenceError: If no letter is left.
    """
    letters = (
        check_string(sequence).encode().translate(_ASCII_UPPERCASE, _ASCII_WHITESPACE)
    )
    invalid = _NOT_AN_UPPERCASE_LETTER.search(letters)
    if invalid is not None:
        msg = (
            f"the sequence holds the byte 0x{invalid.group()[0]:02x}, which is"
            " neither an ASCII letter nor ASCII whitespace"
        )
        raise InvalidSequenceCharacterError(msg)
    if not letters:
        msg = "the sequence holds no letter"
        raise EmptySequenceError(msg)
    return letters


def sequence_sha256(sequence: object) -> str:
    """Return the sequence digest of a residue string.

    Args:
        sequence: The residue string.

    Returns:
        The digest string of `canonical_sequence` of `sequence`.

    Raises:
        TypeMismatchError: As `canonical_sequence` does.
        InvalidUnicodeError: As `canonical_sequence` does.
        InvalidSequenceCharacterError: As `canonical_sequence` does.
        EmptySequenceError: As `canonical_sequence` does.

    Examples:
        >>> sequence_sha256("mqifv ktltg")
        'sha256:aef30a9dda76399edc3db77708a9ac05f27b8d4e26216dae5c879ac3583de511'
    """
    return digest(canonical_sequence(sequence))


def sequence_join_key(
    molecule_type: object, sequence_digest: object
) -> tuple[str, str]:
    """Return the key on which two records hold the same sequence.

    The digest alone is not a key: the DNA strand `ACGT` and the peptide
    `ACGT` have one digest and two keys.

    Args:
        molecule_type: One of `protein`, `dna`, `rna`, `na_hybrid`,
            and `other`.
        sequence_digest: A sequence digest, as a digest string.

    Returns:
        The pair `(molecule_type, sequence_digest)`.

    Raises:
        InvalidRecordValueError: If the molecule type is not one of the five,
            or the digest is not a digest string.
    """
    if type(molecule_type) is not str or molecule_type not in MOLECULE_TYPES:
        msg = f"{molecule_type!r} is not a molecule type: {', '.join(MOLECULE_TYPES)}"
        raise InvalidRecordValueError(msg)
    if not is_digest_string(sequence_digest):
        msg = f"{sequence_digest!r} is not a digest string"
        raise InvalidRecordValueError(msg)
    return molecule_type, sequence_digest
