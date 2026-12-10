# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for selection IDs and ID files.

Covers "Identifiers" in the lock specification (`docs/spec/lock-v1.md`), and
ADR 0024. A message about a token names its place and never quotes the
token, since an ID file may hold a secret.
"""

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core import ids
from provsnap._core.errors import (
    InternalError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    InvalidUnicodeError,
    UnknownSourceError,
)
from provsnap._core.ids import (
    DEFAULT_PLACE,
    at_index,
    canonical_aid,
    canonical_cid,
    canonical_pdb_id,
    id_file_place,
    id_tokens,
    is_csm_id,
    normalize_aids,
    normalize_ids,
)


@pytest.mark.parametrize(
    ("token", "canonical"),
    [
        ("PDB_00006OAV", "pdb_00006oav"),
        ("pDb_1000AbCd", "pdb_1000abcd"),
        ("AF_AFP00533F1", "AF_AFP00533F1"),
        ("af_afp00533f1", "AF_AFP00533F1"),
        ("MA_MABAKCE0001", "MA_MABAKCE0001"),
        ("ma_mabakce0001", "MA_MABAKCE0001"),
    ],
)
def test_a_pdb_id_becomes_its_extended_form(token: str, canonical: str) -> None:
    """Extended PDB ID (lowercase) or CSM ID (uppercase)."""
    assert canonical_pdb_id(token) == canonical
    assert is_csm_id(canonical) is canonical.startswith(("AF_", "MA_"))


@pytest.mark.parametrize(
    ("token", "canonical"),
    [
        ("6OAV", "pdb_00006oav"),
        ("6oav", "pdb_00006oav"),
        ("1ABC", "pdb_00001abc"),
        ("9zZz", "pdb_00009zzz"),
    ],
)
def test_legacy_four_char_pdb_ids_are_rejected_in_recipes_but_accepted_upstream(
    token: str, canonical: str
) -> None:
    """Recipes reject legacy 4-char PDB codes; upstream normalization accepts them."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token uses a legacy 4-character PDB code; use the 12-character"
        " extended PDB ID form (pdb_0000xxxx)",
    ):
        canonical_pdb_id(token)
    assert canonical_pdb_id(token, allow_legacy=True) == canonical


@pytest.mark.parametrize(
    "token",
    [
        "6OA",
        "6OAVX",
        "A6OV",
        "pdb_6oav",
        "pdb-00006oav",
        "AF_123",
        "XX_123456",
        " 6OAV",
        "6OAV\n",
        "6\u00d8AV",
    ],
)
def test_a_bad_pdb_id_is_refused(token: str) -> None:
    """Matched whole, with nothing trimmed; the message names the token's place."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token is not an RCSB ID: extended PDB ID (pdb_ and eight"
        " characters) or Computed Structure Model ID (AF_/MA_)",
    ):
        canonical_pdb_id(token)
    with raises_exactly(
        InvalidSelectionIdError,
        "ids[3] is not an RCSB ID: extended PDB ID (pdb_ and eight"
        " characters) or Computed Structure Model ID (AF_/MA_)",
    ):
        canonical_pdb_id(token, "ids[3]")


@pytest.mark.parametrize(
    ("token", "canonical"),
    [
        ("2244", "2244"),
        ("002244", "2244"),
        ("1", "1"),
        ("9007199254740991", "9007199254740991"),
        ("0" * 100 + "7", "7"),
    ],
)
def test_a_cid_loses_its_leading_zeros(token: str, canonical: str) -> None:
    """Its value in decimal, at most 2^53 - 1."""
    assert canonical_cid(token) == canonical


@pytest.mark.parametrize(
    "token", ["0", "000", "+2244", "-1", "22 44", "\u0662\u0662", ""]
)
def test_a_bad_cid_is_refused(token: str) -> None:
    """ASCII digits only, and not all of them 0."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token is not a compound ID: ASCII digits, not all 0",
    ):
        canonical_cid(token)
    with raises_exactly(
        InvalidSelectionIdError,
        "compounds.ids[0] is not a compound ID: ASCII digits, not all 0",
    ):
        canonical_cid(token, "compounds.ids[0]")


@pytest.mark.parametrize("token", ["9007199254740992", "10000000000000000", "9" * 5000])
def test_a_cid_above_the_domain_is_refused(token: str) -> None:
    """The length is checked before the value."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token is out of range: a compound ID is at most 2^53 - 1",
    ):
        canonical_cid(token)
    with raises_exactly(
        InvalidSelectionIdError,
        "compounds.ids[1] is out of range: a compound ID is at most 2^53 - 1",
    ):
        canonical_cid(token, "compounds.ids[1]")


@pytest.mark.parametrize(
    ("token", "canonical"),
    [("1000", "1000"), ("001000", "1000"), ("9007199254740991", "9007199254740991")],
)
def test_an_aid_has_the_canonical_form_of_a_cid(token: str, canonical: str) -> None:
    """An assay ID loses its leading zeros, as a compound ID does."""
    assert canonical_aid(token) == canonical


@pytest.mark.parametrize("token", ["0", "1000.2", "AID1000", " 1000", ""])
def test_a_bad_aid_is_refused(token: str) -> None:
    """A token names an assay and nothing more, such as a version."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token is not an assay ID: ASCII digits, not all 0",
    ):
        canonical_aid(token)
    with raises_exactly(
        InvalidSelectionIdError,
        "assays.ids[2] is not an assay ID: ASCII digits, not all 0",
    ):
        canonical_aid(token, "assays.ids[2]")


def test_an_aid_above_the_domain_is_refused() -> None:
    """2^53 is not an assay ID."""
    with raises_exactly(
        InvalidSelectionIdError,
        "the token is out of range: an assay ID is at most 2^53 - 1",
    ):
        canonical_aid("9007199254740992")
    with raises_exactly(
        InvalidSelectionIdError,
        "assays.ids[0] is out of range: an assay ID is at most 2^53 - 1",
    ):
        canonical_aid("9007199254740992", "assays.ids[0]")


def test_a_token_whose_caller_names_no_place_is_the_token() -> None:
    """A list's token is named by its index when the caller names no place."""
    assert DEFAULT_PLACE == "the token"
    assert at_index(0) == "the token at index 0"
    assert at_index(12) == "the token at index 12"


def test_a_list_of_aids_is_an_id_list_of_its_own() -> None:
    """Canonical, deduplicated, sorted in byte order, and never empty."""
    assert normalize_aids(["7909", "1000", "01000", "485290"]) == [
        "1000",
        "485290",
        "7909",
    ]
    with raises_exactly(InvalidSelectionError, "an ID list holds at least one ID"):
        normalize_aids([])


def test_an_id_list_is_canonical_unique_and_sorted() -> None:
    """Order, case, and duplicates do not matter; byte order, not numbers."""
    assert normalize_ids(
        "rcsb", ["PDB_00006OAV", "pdb_00006oav", "pdb_00001hhb", "af_afp00533f1"]
    ) == [
        "AF_AFP00533F1",
        "pdb_00001hhb",
        "pdb_00006oav",
    ]
    assert normalize_ids("pubchem", ["2", "10", "010"]) == ["10", "2"]
    assert normalize_ids("pubchem", iter(["7"])) == ["7"]


@pytest.mark.parametrize(
    ("source_id", "tokens", "message"),
    [
        (
            "rcsb",
            ["pdb_00006oav", "pdb_00001hhb", "6OA", "6OAVX"],
            (
                "the token at index 2 is not an RCSB ID: extended PDB ID"
                " (pdb_ and eight characters) or Computed Structure Model ID"
                " (AF_/MA_)"
            ),
        ),
        (
            "rcsb",
            ["6OA"],
            (
                "the token at index 0 is not an RCSB ID: extended PDB ID"
                " (pdb_ and eight characters) or Computed Structure Model ID"
                " (AF_/MA_)"
            ),
        ),
        (
            "rcsb",
            ["6OAV"],
            (
                "the token at index 0 uses a legacy 4-character PDB code; use"
                " the 12-character extended PDB ID form (pdb_0000xxxx)"
            ),
        ),
        (
            "pubchem",
            ["7", "x", "0"],
            "the token at index 1 is not a compound ID: ASCII digits, not all 0",
        ),
        (
            "pubchem",
            ["7", "7", "9007199254740992"],
            "the token at index 2 is out of range: a compound ID is at most 2^53 - 1",
        ),
    ],
)
def test_an_id_list_names_the_index_of_its_first_bad_token(
    source_id: str, tokens: list[str], message: str
) -> None:
    """The first token that fails, by its index, and never the token."""
    with raises_exactly(InvalidSelectionIdError, message):
        normalize_ids(source_id, tokens)
    with raises_exactly(InvalidSelectionIdError, message):
        normalize_ids(source_id, iter(tokens))


def test_an_id_list_names_its_bad_token_by_the_callers_place() -> None:
    """The caller says where each index stands."""
    with raises_exactly(
        InvalidSelectionIdError,
        "ids[1] is not an RCSB ID: extended PDB ID (pdb_ and eight characters)"
        " or Computed Structure Model ID (AF_/MA_)",
    ):
        normalize_ids("rcsb", ["pdb_00001hhb", "x"], lambda index: f"ids[{index}]")
    with raises_exactly(
        InvalidSelectionIdError,
        "assays.ids[3] is not an assay ID: ASCII digits, not all 0",
    ):
        normalize_aids(["1", "2", "3", "1.2"], lambda index: f"assays.ids[{index}]")
    with raises_exactly(
        InvalidSelectionIdError,
        "the token at index 1 is not an assay ID: ASCII digits, not all 0",
    ):
        normalize_aids(["1", "AID2"])


@pytest.mark.parametrize("source_id", ["rcsb", "pubchem"])
def test_an_id_list_holds_at_least_one_id(source_id: str) -> None:
    """An empty list is never read as no list."""
    with raises_exactly(InvalidSelectionError, "an ID list holds at least one ID"):
        normalize_ids(source_id, [])
    with raises_exactly(InvalidSelectionError, "an ID list holds at least one ID"):
        normalize_ids(source_id, iter([]))


def test_another_source_has_no_id_grammar_here() -> None:
    """Its adapter's specification states the grammar."""
    with raises_exactly(
        UnknownSourceError, "provsnap defines no ID grammar for the source chembl"
    ):
        normalize_ids("chembl", ["1"])


@pytest.mark.parametrize(
    ("data", "tokens"),
    [
        (b"6OAV 1HHB\n", ["6OAV", "1HHB"]),
        (b" \t6OAV\r\n\x0b1HHB\x0c\n\n", ["6OAV", "1HHB"]),
        ("6OAV\u00a01HHB".encode(), ["6OAV\u00a01HHB"]),
        ("\u00a0".encode(), ["\u00a0"]),
    ],
)
def test_an_id_file_holds_tokens_split_by_ascii_whitespace(
    data: bytes, tokens: list[str]
) -> None:
    """Six ASCII whitespace characters separate tokens; nothing else does."""
    assert id_tokens(data) == tokens


@pytest.mark.parametrize("data", [b"", b"\n\n", b" \t\r\n\x0b\x0c"])
def test_an_id_file_holds_at_least_one_id(data: bytes) -> None:
    """A file of nothing but ASCII whitespace holds no ID."""
    with raises_exactly(InvalidSelectionError, "the ID file holds no ID"):
        id_tokens(data)
    with raises_exactly(InvalidSelectionError, "the ID file 'ids.txt' holds no ID"):
        id_tokens(data, "ids.txt")


def test_an_id_file_has_no_byte_order_mark() -> None:
    """It is refused, never dropped, and the file is named."""
    with raises_exactly(
        InvalidUnicodeError, "the ID file starts with a byte-order mark"
    ):
        id_tokens(b"\xef\xbb\xbf6OAV")
    with raises_exactly(
        InvalidUnicodeError, "the ID file 'a/ids.txt' starts with a byte-order mark"
    ):
        id_tokens(b"\xef\xbb\xbf6OAV", "a/ids.txt")


@pytest.mark.parametrize(
    ("data", "offset", "line"),
    [
        (b"\xff6OAV\n1HHB\n", 0, 1),
        (b"6OAV\n1HHB\n\xff\n\n", 10, 3),
        (b"6OAV\r\n1HHB\x0b\r4HHB\xed\xa0\x80\n\n7XYZ\n", 16, 2),
        (b"6OAV\n\n\n\n1HH\xc3", 11, 5),
    ],
)
def test_an_id_file_that_is_not_utf_8_names_the_line(
    data: bytes, offset: int, line: int
) -> None:
    """The offset of the first bad byte, and its line, counted at linefeeds."""
    with raises_exactly(
        InvalidUnicodeError,
        f"the ID file 'ids.txt' is not well-formed UTF-8 at offset {offset},"
        f" on line {line}",
    ):
        id_tokens(data, "ids.txt")
    with raises_exactly(
        InvalidUnicodeError,
        f"the ID file is not well-formed UTF-8 at offset {offset}, on line {line}",
    ):
        id_tokens(data)


def test_an_id_file_is_bytes() -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected bytes, not str"):
        id_tokens(untyped("6OAV"))


def test_a_token_that_passes_its_second_check_is_a_defect() -> None:
    """A check that fails once and then passes is never trusted."""
    checked: list[str] = []

    def flaky(text: str, place: str = DEFAULT_PLACE, /) -> str:
        checked.append(f"{text}, {place}")
        if text == "b" and len(checked) == 2:
            msg = f"{place} is not an ID"
            raise InvalidSelectionIdError(msg)
        return text

    with raises_exactly(
        InternalError, "the token at index 1 failed its check, and then passed it"
    ):
        ids._normalized(flaky, ["a", "b"], at_index)  # noqa: SLF001 - no public way in
    assert checked == ["a, the token", "b, the token", "b, the token at index 1"]


ID_FILE = b"6OAV 1HHB\r\n\n  2XYZ\tBAD\x0bX\r9ZZZ \x0c\n\nlast"
"""An ID file whose lines end in a linefeed, with other whitespace between."""


@pytest.mark.parametrize(
    ("index", "place"),
    [
        (0, "token 1 on line 1"),
        (1, "token 2 on line 1"),
        (2, "token 1 on line 3"),
        (3, "token 2 on line 3"),
        (4, "token 3 on line 3"),
        (5, "token 4 on line 3"),
        (6, "token 1 on line 5"),
    ],
)
def test_the_place_of_a_token_in_an_id_file_is_its_line(index: int, place: str) -> None:
    """Lines end at linefeeds alone; tokens are counted on their line."""
    assert id_tokens(ID_FILE) == ["6OAV", "1HHB", "2XYZ", "BAD", "X", "9ZZZ", "last"]
    assert id_file_place(ID_FILE, "ids/pdb.txt")(index) == (
        f"{place} of the ID file 'ids/pdb.txt'"
    )


def test_an_id_file_has_no_place_past_its_last_token() -> None:
    """Asking for one is a defect in the caller."""
    with raises_exactly(
        InternalError, "the ID file 'ids.txt' holds no token at index 7"
    ):
        id_file_place(ID_FILE, "ids.txt")(7)


def test_a_bad_token_of_an_id_file_is_named_by_its_line() -> None:
    """The place of the first token that fails, and never the token."""
    data = b"2244\n\n10 0 7\n"
    with raises_exactly(
        InvalidSelectionIdError,
        "token 2 on line 3 of the ID file 'cids.txt' is not a compound ID:"
        " ASCII digits, not all 0",
    ):
        normalize_ids("pubchem", id_tokens(data), id_file_place(data, "cids.txt"))
