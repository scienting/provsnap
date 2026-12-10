# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the normalization of a source by its adapter's selection rule.

A source that the lock specification does not specify is normalized by the
selection rule that its adapter declares (ADR 0031). Its IDs are matched
whole against the declared pattern, deduplicated, and sorted. Its record sets
are checked against the declared ones, deduplicated, sorted, and defaulted.
It has no window and empty options. A part that the rule does not take is refused, and
the three built-in sources keep their own rules. The tests open no file.
"""

import dataclasses
from random import Random

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.adapters import (
    AdapterDeclarations,
    Ceilings,
    ColumnRole,
    RecordSetDeclaration,
    SelectionRule,
    check_declarations,
)
from provsnap._core.errors import (
    InvalidSelectionError,
    InvalidSelectionIdError,
    UnknownSourceError,
)
from provsnap._core.ids import normalize_declared_ids
from provsnap._core.model import thaw_object
from provsnap._core.recipe import NormalizedSource, normalize_recipe, parse_recipe

HOST = "https://fixtures.provsnap.invalid"
SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
    ]
)
ROLES = {
    "_id": ColumnRole(role="key"),
    "_public_on": ColumnRole(
        role="date.public", basis="first_public", bound="exact", accession=True
    ),
}
ALL_PARTS = frozenset({"ids", "ids_file", "record_sets"})
PATTERN = "^[a-z0-9]{4}$"
NOT_AN_ID = (
    "is not an ID of the source demo: 1 to 255 printable ASCII characters with no"
    " space, matched whole by its adapter's pattern"
)


def declarations(
    source_id: str = "demo",
    *,
    parts: frozenset[str] = ALL_PARTS,
    pattern: str | None = PATTERN,
    defaults: frozenset[str] = frozenset({"items"}),
) -> AdapterDeclarations:
    """Declare an adapter with two record sets, `items` and `notes`.

    Args:
        source_id: The adapter's source ID.
        parts: The parts that its selection rule takes.
        pattern: The pattern of its IDs.
        defaults: Its default record sets.

    Returns:
        The checked declarations.
    """
    record_sets = {
        f"{source_id}.{short}": RecordSetDeclaration(
            schema=SCHEMA,
            roles=ROLES,
            hashed=frozenset(SCHEMA.names),
            id_prefix=f"{source_id}.{short[:-1]}",
            tier="exact",
            inputs="listed",
            selected_by="item",
        )
        for short in ("items", "notes")
    }
    attributes = {
        "id": source_id,
        "hosts": (HOST,),
        "normalize_version": 1,
        "record_sets": record_sets,
        "selection": SelectionRule(
            parts=untyped(parts),
            id_pattern=pattern,
            default_record_sets=defaults,
        ),
        "ceilings": Ceilings(max_requests={HOST: 100}, max_bytes=1 << 20),
    }
    return check_declarations(type("Demo", (), attributes))


DEMO = declarations()


def normalized(
    select: str = "",
    *,
    files: dict[str, bytes] | None = None,
    declared: AdapterDeclarations | None = DEMO,
    head: str = "",
) -> NormalizedSource:
    """Normalize a recipe of one `demo` source.

    Args:
        select: The lines of its `[source.select]` table; none leaves the
            table out.
        files: The bytes of each file that the recipe names.
        declared: The declarations of the `demo` adapter, or `None` for no
            adapter.
        head: Lines of the `[[source]]` table before its selection.

    Returns:
        The normalized source.
    """
    text = f'name = "r"\nversion = "1"\n[[source]]\nid = "demo"\n{head}'
    if select:
        text += f"[source.select]\n{select}\n"
    found = {} if declared is None else {declared.id: declared}
    recipe = normalize_recipe(parse_recipe(text), files or {}, declared=found)
    (source,) = recipe.sources
    return source


def test_a_declared_selection_with_no_table_takes_the_defaults() -> None:
    """No IDs, the default record sets, no window, and empty options."""
    source = normalized(head='as_of = 2026-01-02\nrelease = "r1"\n')
    assert source == NormalizedSource(
        id="demo",
        as_of="2026-01-02",
        release="r1",
        ids=None,
        record_sets=("items",),
        window=None,
        options=source.options,
    )
    assert thaw_object(source.options) == {}


def test_ids_are_matched_deduplicated_and_sorted() -> None:
    """The order and the repeats of the recipe's list do not matter."""
    source = normalized('ids = ["b002", "a001", "b002", "0000"]')
    assert source.ids == ("0000", "a001", "b002")


def test_an_id_file_is_read_by_ascii_whitespace() -> None:
    """The tokens of a file pass the same rules as a list's."""
    files = {"ids.txt": b"b002\n a001\tb002\r\n"}
    source = normalized('ids_file = "ids.txt"', files=files)
    assert source.ids == ("a001", "b002")


@pytest.mark.parametrize(
    ("ids", "index"),
    [
        ('["a001", "A001"]', 1),
        ('["a0011"]', 0),
        ('["a01"]', 0),
        ('["a001", " a01"]', 1),
    ],
)
def test_an_id_that_breaks_the_pattern_is_refused_by_its_place(
    ids: str, index: int
) -> None:
    """No case is folded, nothing is trimmed, and the message names the place."""
    message = f"source[0].select.ids[{index}] {NOT_AN_ID}"
    with raises_exactly(InvalidSelectionIdError, message):
        normalized(f"ids = {ids}")


def test_an_id_file_token_is_refused_by_its_line() -> None:
    """A token of a file is named by its line and its place on the line."""
    files = {"ids.txt": b"a001\nb002 SECRET\n"}
    message = f"token 2 on line 2 of the ID file 'ids.txt' {NOT_AN_ID}"
    with raises_exactly(InvalidSelectionIdError, message):
        normalized('ids_file = "ids.txt"', files=files)


@pytest.mark.parametrize(
    "token",
    ["x" * 256, "a b", "café", "", "a\x7f"],
    ids=["too-long", "space", "non-ascii", "empty", "delete"],
)
def test_an_id_that_no_lock_can_hold_is_refused_whatever_the_pattern(
    token: str,
) -> None:
    """A lock's ID is 1 to 255 printable ASCII characters with no space."""
    rule = declarations(pattern="^.{0,300}$").selection
    assert rule is not None
    with raises_exactly(InvalidSelectionIdError, f"the token at index 0 {NOT_AN_ID}"):
        normalize_declared_ids("demo", rule.matches, [token])


def test_an_empty_id_list_is_refused() -> None:
    """An empty list is never read as no list."""
    with raises_exactly(InvalidSelectionError, "an ID list holds at least one ID"):
        normalized("ids = []")


def test_ids_by_both_parts_are_refused() -> None:
    """A selection gives its IDs by `ids` or by `ids_file`, not both."""
    message = "a selection gives its IDs by ids or by ids_file, not both"
    with raises_exactly(InvalidSelectionError, message):
        normalized('ids = ["a001"]\nids_file = "ids.txt"', files={"ids.txt": b"a001"})


def test_record_sets_are_checked_deduplicated_and_sorted() -> None:
    """A stated list replaces the default."""
    source = normalized('record_sets = ["notes", "items", "notes"]')
    assert source.record_sets == ("items", "notes")


def test_the_defaults_are_every_default_record_set_sorted() -> None:
    """The rule's defaults, sorted, when the recipe states none."""
    both = declarations(defaults=frozenset({"notes", "items"}))
    assert normalized(declared=both).record_sets == ("items", "notes")


def test_an_undeclared_record_set_is_refused() -> None:
    """A stated record set is one that the adapter declares."""
    message = "'files' is not a record set of this source: items, notes"
    with raises_exactly(InvalidSelectionError, message):
        normalized('record_sets = ["items", "files"]')


def test_an_empty_list_of_record_sets_is_refused() -> None:
    """A stated list is not empty."""
    with raises_exactly(
        InvalidSelectionError, "a stated list of record sets is not empty"
    ):
        normalized("record_sets = []")


@pytest.mark.parametrize(
    ("parts", "pattern", "select", "key"),
    [
        (frozenset({"record_sets"}), None, 'ids = ["a001"]', "ids"),
        (frozenset({"ids"}), PATTERN, 'ids_file = "ids.txt"', "ids_file"),
        (frozenset({"ids_file"}), PATTERN, 'ids = ["a001"]', "ids"),
        (frozenset({"ids"}), PATTERN, 'record_sets = ["items"]', "record_sets"),
    ],
)
def test_a_part_that_the_rule_does_not_take_is_refused(
    parts: frozenset[str], pattern: str | None, select: str, key: str
) -> None:
    """`ids`, `ids_file`, and `record_sets` are each taken or not."""
    found = declarations(parts=parts, pattern=pattern)
    with raises_exactly(InvalidSelectionError, f"a demo selection takes no {key}"):
        normalized(select, files={"ids.txt": b"a001"}, declared=found)


def test_each_part_that_the_rule_takes_is_taken() -> None:
    """A rule that takes only `ids_file` takes a file of IDs."""
    found = declarations(parts=frozenset({"ids_file"}))
    source = normalized(
        'ids_file = "ids.txt"', files={"ids.txt": b"a001"}, declared=found
    )
    assert source.ids == ("a001",)


QUERY = (
    'query = [{ name = "q", id_prefix = "demo.q", key = ["k"], sql = "x",'
    ' columns = [{ name = "k", type = "int", nullable = false }] }]'
)
"""A query of `chembl`, which no adapter's rule takes."""


@pytest.mark.parametrize(
    ("select", "keys"),
    [
        ('files = ["mmcif"]', "files"),
        ('headings = [{ heading = "h" }]', "headings"),
        ("linked_compounds = true", "linked_compounds"),
        ('sources = { include = ["x"] }', "sources"),
        ("public = { since = 2020-01-01 }", "public"),
        (QUERY, "query"),
    ],
)
def test_a_part_of_a_built_in_source_is_refused(select: str, keys: str) -> None:
    """No adapter's rule takes a window, a filter, or another source's parts."""
    with raises_exactly(InvalidSelectionError, f"a demo selection takes no {keys}"):
        normalized(select)


def test_the_first_part_in_byte_order_is_reported() -> None:
    """Of two parts not taken, the message names the first in byte order."""
    found = declarations(parts=frozenset({"ids"}))
    select = 'record_sets = ["items"]\npublic = { since = 2020-01-01 }'
    with raises_exactly(InvalidSelectionError, "a demo selection takes no public"):
        normalized(select, declared=found)


@pytest.mark.parametrize("table", ["compounds", "assays"])
def test_a_table_of_pubchem_is_refused_even_when_empty(table: str) -> None:
    """A misplaced table is reported and never read as nothing."""
    with raises_exactly(
        InvalidSelectionError, f"a demo selection takes no {table} table"
    ):
        normalized(f"[source.select.{table}]")


def test_a_source_with_no_adapter_is_unknown() -> None:
    """With no declarations for the source, it is `lock.unknown_source`."""
    message = "provsnap has no adapter for the source 'demo'"
    with raises_exactly(UnknownSourceError, message):
        normalized(declared=None)
    with raises_exactly(UnknownSourceError, message):
        normalized(declared=declarations("other"))


def test_a_source_whose_declarations_have_no_rule_is_unknown() -> None:
    """Only a selection rule lets the core normalize a source it does not know."""
    ruleless = dataclasses.replace(DEMO, selection=None)
    with raises_exactly(
        UnknownSourceError, "provsnap has no adapter for the source 'demo'"
    ):
        normalized(declared=ruleless)


def test_a_built_in_source_keeps_its_own_rules() -> None:
    """A rule handed in for `rcsb` changes nothing of its normalization."""
    text = 'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\nas_of = 2026-01-01\n'
    recipe = parse_recipe(text + '[source.select]\nids = ["PDB_00006OAV"]\n')
    plain = normalize_recipe(recipe, {})
    ruled = dataclasses.replace(DEMO, id="rcsb")
    handed = normalize_recipe(recipe, {}, declared={"rcsb": ruled})
    assert handed == plain
    assert plain.sources[0].ids == ("pdb_00006oav",)


def test_a_recipe_of_built_in_and_declared_sources_is_sorted_by_id() -> None:
    """Each source goes by its own rules, and the sources by their IDs."""
    text = (
        'name = "r"\nversion = "1"\n[[source]]\nid = "rcsb"\nas_of = 2026-01-01\n'
        '[[source]]\nid = "demo"\n[source.select]\nids = ["a001"]\n'
    )
    recipe = normalize_recipe(parse_recipe(text), {}, declared={"demo": DEMO})
    assert [source.id for source in recipe.sources] == ["demo", "rcsb"]
    assert recipe.sources[0].ids == ("a001",)


@given(
    st.lists(st.from_regex(r"[a-z0-9]{4}", fullmatch=True), min_size=1, max_size=20),
    st.randoms(use_true_random=False),
)
def test_normalization_ignores_order_and_repeats(
    tokens: list[str], random: Random
) -> None:
    """Two lists with one set of IDs give one normalized list."""
    shuffled = [*tokens, *tokens]
    random.shuffle(shuffled)
    rule = DEMO.selection
    assert rule is not None
    assert normalize_declared_ids("demo", rule.matches, shuffled) == sorted(set(tokens))


def test_a_declared_selection_accepts_window_and_options_when_declared() -> None:
    """When `SelectionRule.parts` includes `window` and `options`, both normalize."""
    extended = declarations(
        parts=frozenset({"ids", "record_sets", "window", "options"}),
    )
    source = normalized(
        'ids = ["a001"]\n'
        "public = { since = 2020-01-01, before = 2025-01-01 }\n"
        "[source.select.options]\n"
        'vault = "assay_warehouse"\n'
        "limit = 100\n"
        'tags = ["alpha", "beta"]\n',
        declared=extended,
    )
    assert source.window is not None
    assert (source.window.since, source.window.before) == ("2020-01-01", "2025-01-01")
    assert thaw_object(source.options) == {
        "vault": "assay_warehouse",
        "limit": 100,
        "tags": ["alpha", "beta"],
    }


def test_a_declared_selection_refuses_invalid_options_values() -> None:
    """Free-form `options` must obey the lock's general JSON rules."""
    extended = declarations(parts=frozenset({"options"}), pattern=None)
    with pytest.raises(InvalidSelectionError):
        normalized(
            "[source.select.options]\nratio = 1.5\n",
            declared=extended,
        )


def test_a_declared_selection_refuses_options_unless_declared() -> None:
    """A `SelectionRule` omitting `options` refuses `[source.select.options]`."""
    with raises_exactly(InvalidSelectionError, "a demo selection takes no options"):
        normalized('[source.select.options]\nvault = "x"\n')
