# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Selection IDs: their canonical forms, and the ID files that a recipe names.

Implements "Identifiers" in the lock specification (`docs/spec/lock-v1.md`)
for the two built-in sources that select by ID: an `rcsb` token becomes an
extended PDB ID, and a `pubchem` token a compound ID with no leading zeros.
A `pubchem` assay ID (AID) has the grammar and the canonical form of a
compound ID, and a list of AIDs is an ID list of its own kind. Each token is
matched whole, and an ID list loses its duplicates and is sorted in byte
order, as "General Rules" in the lock specification requires. An ID list
holds at least one ID: an empty list is never read as no list. How the tokens
of an ID file are separated belongs to the recipe model: by ASCII whitespace.
ADR 0024, The Selection Recorded in the Lock, gives the reasons, and ADR 0058,
A PubChem Selection in Two Parts, those of assays by ID.

Any other source states its grammar in its adapter's selection rule (ADR
0031): one anchored ASCII pattern, which `normalize_declared_ids` matches
against each token whole, with no case folded. A token that matches is its
own canonical form, and it must also be an ID that a lock can hold: 1 to 255
printable ASCII characters with no space ("`select`" in the lock
specification).

A message never quotes a token. A recipe may name by mistake a file that
holds a secret, such as a line `API_KEY=...`, and a message may reach a log
that others read. So a message about a token names its place instead, and
the rule that it breaks: its index in a list, or its line and its place on
the line in an ID file (`id_file_place`). A message about an ID file as a
whole names the file, and no error is chained to one that holds its bytes.
"""

import re
from collections.abc import Callable, Iterable
from typing import Protocol

from provsnap._core.canonical import (
    MAX_INTEGER,
    ascii_lowercase,
    ascii_uppercase,
    decode_utf8,
    misuse,
)
from provsnap._core.errors import (
    InternalError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    UnknownSourceError,
)
from provsnap._core.model import PRINTABLE_PATTERN

_PDB_ID_FOUR = re.compile(r"[0-9][0-9A-Za-z]{3}", re.ASCII)
_PDB_ID_EXTENDED = re.compile(r"[Pp][Dd][Bb]_[0-9A-Za-z]{8}", re.ASCII)
_CSM_ID = re.compile(r"([Aa][Ff]|[Mm][Aa])_[0-9A-Za-z_-]{4,64}", re.ASCII)
_CID = re.compile(r"0*[1-9][0-9]*", re.ASCII)
_ID_SEPARATOR = re.compile(r"[ \t\n\r\f\v]+", re.ASCII)
_LOCK_ID = re.compile(PRINTABLE_PATTERN, re.ASCII)
_MAX_CID_DIGITS = len(str(MAX_INTEGER))
_BYTE_ORDER_MARK = b"\xef\xbb\xbf"

DEFAULT_PLACE = "the token"
"""The place of a token whose caller names none, for a message."""

Place = Callable[[int], str]
"""Where the token at an index of an ID list stands, for a message.

Given the index, from 0, it returns a phrase such as `compounds.ids[2]`,
which a message about the token names in place of the token itself.
"""


def at_index(index: int) -> str:
    """Name the place of a token by its index alone.

    It is the place of a token in a list whose caller names none.

    Args:
        index: The token's index in its list, from 0.

    Returns:
        The place, such as `the token at index 2`.
    """
    return f"{DEFAULT_PLACE} at index {index}"


def is_csm_id(canonical_id: str) -> bool:
    """Return whether a canonical `rcsb` ID names a Computed Structure Model.

    Args:
        canonical_id: Canonical `rcsb` identifier.

    Returns:
        `True` for `AF_*` and `MA_*` identifiers, `False` for experimental
        `pdb_*` identifiers.
    """
    return canonical_id.startswith(("AF_", "MA_"))


def canonical_pdb_id(
    token: str, place: str = DEFAULT_PLACE, *, allow_legacy: bool = False
) -> str:
    """Return the canonical form of an `rcsb` ID token.

    Recipes strictly require an extended PDB ID (`pdb_` in any case followed by
    eight of `0-9A-Za-z`, canonicalized to ASCII lowercase) or a Computed
    Structure Model ID (`AF_` or `MA_` in any case followed by 4 to 64 of
    `0-9A-Za-z_-`, canonicalized to ASCII uppercase). Legacy four-character PDB
    codes are rejected unless `allow_legacy=True` (used solely when normalizing
    upstream RCSB API responses during wwPDB's transition). The token is
    matched whole: nothing is trimmed.

    Args:
        token: The ID token.
        place: Where the token stands, which a message names in place of the
            token.
        allow_legacy: Whether to accept legacy four-character PDB codes and
            expand them to `pdb_0000<lowercase>` (for upstream responses only).

    Returns:
        The canonical `rcsb` ID, such as `pdb_00006oav` or `AF_AFP00533F1`.

    Raises:
        InvalidSelectionIdError: If the token matches none of the allowed forms.

    Examples:
        >>> canonical_pdb_id("PDB_00006OAV")
        'pdb_00006oav'
        >>> canonical_pdb_id("af_afp00533f1")
        'AF_AFP00533F1'
    """
    if _PDB_ID_EXTENDED.fullmatch(token) is not None:
        return ascii_lowercase(token)
    if _CSM_ID.fullmatch(token) is not None:
        return ascii_uppercase(token)
    if _PDB_ID_FOUR.fullmatch(token) is not None:
        if allow_legacy:
            return "pdb_0000" + ascii_lowercase(token)
        msg = (
            f"{place} uses a legacy 4-character PDB code; use the 12-character"
            " extended PDB ID form (pdb_0000xxxx)"
        )
        raise InvalidSelectionIdError(msg)
    msg = (
        f"{place} is not an RCSB ID: extended PDB ID (pdb_ and eight"
        " characters) or Computed Structure Model ID (AF_/MA_)"
    )
    raise InvalidSelectionIdError(msg)


def canonical_cid(token: str, place: str = DEFAULT_PLACE) -> str:
    """Return the canonical form of a `pubchem` ID token.

    A token is ASCII digits with at least one that is not 0. Its canonical
    form is its value in decimal with no leading zeros, at most 2^53 - 1.

    Args:
        token: The ID token.
        place: Where the token stands, which a message names in place of the
            token.

    Returns:
        The compound ID, such as `2244`.

    Raises:
        InvalidSelectionIdError: If the token is not of that form, or its
            value is above 2^53 - 1.

    Examples:
        >>> canonical_cid("002244")
        '2244'
    """
    return _canonical_number(token, "a compound ID", place)


def canonical_aid(token: str, place: str = DEFAULT_PLACE) -> str:
    """Return the canonical form of a `pubchem` assay ID token.

    An assay ID has the grammar and the canonical form of a compound ID. A
    token names an assay and nothing more: `1000.2`, an assay with a
    version, is not an assay ID.

    Args:
        token: The ID token.
        place: Where the token stands, which a message names in place of the
            token.

    Returns:
        The assay ID, such as `1000`.

    Raises:
        InvalidSelectionIdError: If the token is not ASCII digits with one that
            is not 0, or its value is above 2^53 - 1.

    Examples:
        >>> canonical_aid("001000")
        '1000'
    """
    return _canonical_number(token, "an assay ID", place)


def _canonical_number(token: str, kind: str, place: str) -> str:
    if _CID.fullmatch(token) is None:
        msg = f"{place} is not {kind}: ASCII digits, not all 0"
        raise InvalidSelectionIdError(msg)
    # The token is ASCII digits, so stripping any other character too would
    # change nothing.
    digits = token.lstrip("0")  # pragma: no mutate
    # The length first: int() refuses text of more than 4300 digits.
    if len(digits) > _MAX_CID_DIGITS or int(digits) > MAX_INTEGER:
        msg = f"{place} is out of range: {kind} is at most 2^53 - 1"
        raise InvalidSelectionIdError(msg)
    return digits


class Canonical(Protocol):
    """The canonical form of one kind of ID token, such as `canonical_cid`."""

    def __call__(self, token: str, place: str = DEFAULT_PLACE, /) -> str:
        """Return the canonical form of a token.

        Args:
            token: The ID token.
            place: Where the token stands, for a message.

        Returns:
            The canonical ID.
        """
        ...


_CANONICAL_IDS: dict[str, Canonical] = {
    "rcsb": canonical_pdb_id,
    "pubchem": canonical_cid,
}


def normalize_ids(
    source_id: str, tokens: Iterable[str], place: Place = at_index
) -> list[str]:
    """Normalize a list of ID tokens.

    Each token is put in its canonical form; then the list loses its
    duplicates and is sorted in byte order. The order, case, and duplicates
    of the recipe's list do not matter.

    Args:
        source_id: `rcsb` or `pubchem`.
        tokens: The ID tokens.
        place: Where the token at each index stands, which the message about
            a token that breaks its grammar names in place of the token.

    Returns:
        The canonical IDs, sorted, each once.

    Raises:
        UnknownSourceError: If the source defines no ID grammar here.
        InvalidSelectionError: If the list holds no token.
        InvalidSelectionIdError: If a token breaks its source's grammar.
    """
    canonical = _CANONICAL_IDS.get(source_id)
    if canonical is None:
        msg = f"provsnap defines no ID grammar for the source {source_id}"
        raise UnknownSourceError(msg)
    return _normalized(canonical, tokens, place)


def normalize_aids(tokens: Iterable[str], place: Place = at_index) -> list[str]:
    """Normalize a list of `pubchem` assay ID tokens.

    A list of AIDs is normalized as an ID list is, and holds at least one
    ID. It is not the ID list of the selection, which holds compound IDs:
    `1000` in one list and `1000` in the other name two things.

    Args:
        tokens: The assay ID tokens.
        place: Where the token at each index stands, which the message about
            a token that is not an assay ID names in place of the token.

    Returns:
        The canonical AIDs, sorted in byte order, each once.

    Raises:
        InvalidSelectionError: If the list holds no token.
        InvalidSelectionIdError: If a token is not an assay ID.
    """
    return _normalized(canonical_aid, tokens, place)


def normalize_declared_ids(
    source_id: str,
    matches: Callable[[str], bool],
    tokens: Iterable[str],
    place: Place = at_index,
) -> list[str]:
    """Normalize a list of ID tokens by the pattern that a source's adapter declares.

    Each token is matched whole, with no case folded and nothing trimmed, and
    a token that matches is its own canonical form. The list then loses its
    duplicates and is sorted in byte order, as an ID list of a built-in source
    is.

    Args:
        source_id: The source ID, which a message names.
        matches: Whether a token matches the pattern of the adapter's
            selection rule, such as `SelectionRule.matches` of
            `provsnap._core.adapters`.
        tokens: The ID tokens.
        place: Where the token at each index stands, which the message about
            a token that is not an ID of the source names in place of the
            token.

    Returns:
        The IDs, sorted in byte order, each once.

    Raises:
        InvalidSelectionError: If the list holds no token.
        InvalidSelectionIdError: If a token does not match the pattern, or is
            not 1 to 255 printable ASCII characters with no space, which is
            every ID that a lock can hold.

    Examples:
        >>> pattern = re.compile("[a-z0-9]{4}")
        >>> normalize_declared_ids(
        ...     "fixture", lambda token: pattern.fullmatch(token) is not None,
        ...     ["b002", "a001", "b002"],
        ... )
        ['a001', 'b002']
    """

    def canonical(token: str, place: str = DEFAULT_PLACE, /) -> str:
        # The lock's form is tested first, so the adapter's pattern never sees
        # a token that no lock could hold.
        if _LOCK_ID.fullmatch(token) is not None and matches(token):
            return token
        msg = (
            f"{place} is not an ID of the source {source_id}: 1 to 255 printable"
            " ASCII characters with no space, matched whole by its adapter's"
            " pattern"
        )
        raise InvalidSelectionIdError(msg)

    return _normalized(canonical, tokens, place)


def _normalized(canonical: Canonical, tokens: Iterable[str], place: Place) -> list[str]:
    stated = list(tokens)
    if not stated:
        msg = "an ID list holds at least one ID"
        raise InvalidSelectionError(msg)
    found: set[str] = set()
    for index, token in enumerate(stated):
        try:
            found.add(canonical(token))
        except InvalidSelectionIdError:
            failed = index
            break
    else:
        # The canonical forms are ASCII, so the order of `str` is byte order.
        return sorted(found)
    # The place is worked out only for the token that failed, so that the
    # tokens that pass, perhaps millions in one file, never pay for it. The
    # check runs again, outside the handler so that one error is raised and
    # not two, and fails again, naming the place.
    canonical(stated[failed], place(failed))
    msg = f"{place(failed)} failed its check, and then passed it"
    raise InternalError(msg)


def id_tokens(data: bytes, path: str | None = None) -> list[str]:
    """Read the ID tokens of an ID file that a recipe names.

    The file is UTF-8 text with no byte-order mark. Its tokens are separated
    by runs of the six ASCII whitespace characters: space, tab, line feed,
    carriage return, form feed, and vertical tab. Any other character, a
    no-break space included, is part of a token. A message names the file,
    and no part of what it holds.

    Args:
        data: The bytes of the file.
        path: The path of the file, as the recipe writes it, or `None`.

    Returns:
        The tokens, in the file's order: at least one.

    Raises:
        InternalError: If `data` is not `bytes`.
        InvalidUnicodeError: If the file starts with a byte-order mark, or is
            not UTF-8: the message gives the offset of the first byte that is
            not, and its line, counted as `id_file_place` counts lines.
        InvalidSelectionError: If the file holds no token: it is empty, or
            holds nothing but ASCII whitespace.
    """
    file = "the ID file" if path is None else f"the ID file {path!r}"
    tokens: list[str] = [
        token for token in _ID_SEPARATOR.split(_id_file_text(data, file)) if token
    ]
    if not tokens:
        msg = f"{file} holds no ID"
        raise InvalidSelectionError(msg)
    return tokens


def _id_file_text(data: bytes, file: str) -> str:
    # The text of an ID file, read as `decode_utf8` reads a whole text input,
    # with the file and the line of the first bad byte in the message.
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    if data.startswith(_BYTE_ORDER_MARK):
        msg = f"{file} starts with a byte-order mark"
        raise InvalidUnicodeError(msg)
    try:
        # bytes.decode() is strict UTF-8 whatever the locale, and it rejects
        # encoded surrogates and overlong forms.
        return data.decode()
    except UnicodeDecodeError as error:
        offset = error.start
    # Raised outside the handler, so that the error is not chained to the
    # decoding error, whose arguments hold every byte of the file.
    line = data[:offset].count(b"\n") + 1
    msg = f"{file} is not well-formed UTF-8 at offset {offset}, on line {line}"
    raise InvalidUnicodeError(msg)


def id_file_place(data: bytes, path: str) -> Place:
    """Name the place of each token of an ID file, for a message.

    A line ends at each linefeed, so a carriage return before one is
    whitespace at the end of its line. The lines of the file are counted from
    1, and so are the tokens on each line.

    Args:
        data: The bytes of the file, whose tokens `id_tokens` gives.
        path: The path of the file, as the recipe writes it.

    Returns:
        The place of the token at each index of the list that `id_tokens`
        gives, such as `token 2 on line 3 of the ID file 'ids.txt'`. It reads
        the file again each time, since a message needs it once.
    """

    def place(index: int) -> str:
        before = index
        for number, line in enumerate(decode_utf8(data).split("\n"), start=1):
            count = len([token for token in _ID_SEPARATOR.split(line) if token])
            if before < count:
                return f"token {before + 1} on line {number} of the ID file {path!r}"
            before -= count
        msg = f"the ID file {path!r} holds no token at index {index}"
        raise InternalError(msg)

    return place
