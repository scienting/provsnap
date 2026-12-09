# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the base model, its field types, and the lock's general rules.

Covers "Top Level and General Rules" in the lock specification
(`docs/spec/lock-v1.md`).
"""

import tracemalloc
from typing import Annotated

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import AfterValidator, Discriminator, Field, ValidationError
from pydantic_core import PydanticCustomError

from provsnap._core.canonical import JsonValue
from provsnap._core.errors import InternalError, RoleRuleError
from provsnap._core.model import (
    RULE,
    TAG_MARK,
    Array,
    DateString,
    FrozenObject,
    Model,
    NonEmptyText,
    One,
    Options,
    Params,
    Text,
    Timestamp,
    ascending,
    at_most_max,
    check_ascending,
    check_json_native,
    first_error_type,
    freeze,
    freeze_object,
    is_ascending,
    json_object,
    provsnap_error_message,
    rule_error,
    same_json,
    tag,
    thaw,
    thaw_object,
    validation_message,
)


def _odd(value: int) -> int:
    if value % 2 == 0:
        msg = f"{value} is even"
        raise ValueError(msg)
    return value


class Plain(Model):
    """A model with one member."""

    name: str


class Pair(Model):
    """A model to sort by two keys."""

    a: int
    b: str


class Sorted(Model):
    """A model with sorted arrays."""

    items: Annotated[Array[int], ascending()]
    pairs: Annotated[Array[Pair], ascending(lambda p: (p.a, p.b), "by a, then b")]


class Typed(Model):
    """A model with each shared field type."""

    one: One
    day: DateString
    stamp: Timestamp
    text: Text
    word: NonEmptyText
    options: Options
    params: Params


def _typed(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "one": 1,
        "day": "2021-09-29",
        "stamp": "2021-09-29T03:14:15Z",
        "text": "",
        "word": "w",
        "options": {},
        "params": {},
    }
    value.update(changes)
    return value


def _message(model: type[Model], value: object, root: str = "value") -> str:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(value)
    return validation_message(caught.value, root)


def _rule(value: object, where: str = "options") -> str:
    with pytest.raises(PydanticCustomError) as caught:
        check_json_native(value, where)
    assert caught.value.type == RULE
    return caught.value.message()


def test_a_model_is_strict() -> None:
    """Nothing is converted: an integer is never read from a string."""
    assert _message(Pair, {"a": "1", "b": "x"}) == "a: Input should be a valid integer"
    assert _message(Pair, {"a": True, "b": "x"}) == "a: Input should be a valid integer"


def test_a_model_is_frozen() -> None:
    """A built model cannot change."""
    plain = Plain(name="x")
    with pytest.raises(ValidationError, match="frozen"):
        plain.name = "y"  # ty: ignore[invalid-assignment]


def test_a_model_takes_no_other_member() -> None:
    """A member that the model does not declare is an error."""
    message = _message(Plain, {"name": "x", "extra": 1})
    assert message == "extra: Extra inputs are not permitted"


def test_the_configuration_is_strict_frozen_and_closed() -> None:
    """The settings of ADR 0010, which the mutation tester cannot reach."""
    assert Model.model_config == {"strict": True, "frozen": True, "extra": "forbid"}


def test_a_rule_error_keeps_its_message_exactly() -> None:
    """Braces in a message are not a template."""
    error = rule_error("a {b} c")
    assert (error.type, error.message()) == (RULE, "a {b} c")
    assert rule_error("x", "date.invalid").type == "date.invalid"


def test_a_tag_starts_with_the_mark() -> None:
    """The name of a union member is marked, so a location can drop it."""
    assert tag("rcsb").tag == "@rcsb"
    assert TAG_MARK == "@"


class Left(Model):
    """One member of a tagged union."""

    kind: str
    left: int


class Right(Model):
    """The other member of a tagged union."""

    kind: str
    right: int


class Tagged(Model):
    """A model whose member is a tagged union."""

    items: Array[
        Annotated[
            Annotated[Left, tag("left")] | Annotated[Right, tag("right")],
            Discriminator(lambda value: TAG_MARK + value["kind"]),
        ]
    ]


def test_a_message_names_the_place_of_the_first_failure() -> None:
    """Members are joined by dots, and indexes are bracketed."""
    message = _message(Sorted, {"items": [1, "x"], "pairs": []})
    assert message == "items[1]: Input should be a valid integer"
    message = _message(Sorted, {"items": [], "pairs": [{"a": 1}]})
    assert message == "pairs[0].b: Field required"


def test_a_message_leaves_the_tags_of_a_union_out() -> None:
    """The tag of the member that was chosen is not a place in the document."""
    value = {"items": [{"kind": "left", "left": 1}, {"kind": "right", "right": "x"}]}
    assert _message(Tagged, value) == "items[1].right: Input should be a valid integer"


def test_a_message_counts_the_other_failures() -> None:
    """Only the first failure is described."""
    message = _message(Pair, {"a": "x", "b": 1})
    assert message == "a: Input should be a valid integer (and 1 more)"
    message = _message(Pair, {})
    assert message == "a: Field required (and 1 more)"


def test_a_failure_of_the_whole_value_is_named_by_its_root() -> None:
    """A value that is not an object has no member to name."""
    assert _message(Plain, [], "lock") == (
        "lock: Input should be a valid dictionary or instance of Plain"
    )


def test_the_type_of_the_first_failure() -> None:
    """The type of a rule is the one that raised it."""
    with pytest.raises(ValidationError) as caught:
        Typed.model_validate(_typed(day="2021-02-30", one=2))
    assert first_error_type(caught.value) == "literal_error"
    with pytest.raises(ValidationError) as caught:
        Typed.model_validate(_typed(day="2021-02-30"))
    assert first_error_type(caught.value) == RULE


def test_a_core_error_is_described_with_its_code() -> None:
    """A model that checks a value with a core function names the condition."""
    message = provsnap_error_message(RoleRuleError("the schema needs a key"))
    assert message == "schema.role_rule: the schema needs a key"


def test_an_array_arrives_as_a_list_and_is_held_as_a_tuple() -> None:
    """A JSON array is a list; the model holds a tuple."""
    value = Sorted.model_validate({"items": [1, 2], "pairs": ()})
    assert value.items == (1, 2)
    assert value.pairs == ()


def test_an_array_is_never_a_set_or_a_string() -> None:
    """Only a list or a tuple is an array."""
    message = _message(Sorted, {"items": {1, 2}, "pairs": []})
    assert message == "items: Input should be a valid tuple"
    message = _message(Sorted, {"items": "12", "pairs": []})
    assert message == "items: Input should be a valid tuple"


@pytest.mark.parametrize(
    ("items", "valid"),
    [
        ([], True),
        ([5], True),
        ([1, 2, 10], True),
        ([2, 1], False),
        ([1, 1], False),
        ([1, 3, 2], False),
    ],
)
def test_a_sorted_array_is_strictly_ascending(items: list[int], valid: bool) -> None:  # noqa: FBT001 - a test parameter
    """Sorted means ascending with no repeat."""
    value = {"items": items, "pairs": []}
    if valid:
        assert Sorted.model_validate(value).items == tuple(items)
    else:
        assert _message(Sorted, value) == (
            "items: the array is not sorted in byte order, or has a repeat"
        )


def test_a_sorted_array_of_objects_follows_its_key() -> None:
    """The key and its description come from the field."""
    pairs = [{"a": 1, "b": "y"}, {"a": 1, "b": "x"}]
    assert _message(Sorted, {"items": [], "pairs": pairs}) == (
        "pairs: the array is not sorted by a, then b, or has a repeat"
    )
    pairs.reverse()
    assert len(Sorted.model_validate({"items": [], "pairs": pairs}).pairs) == 2


def test_ascending_keys() -> None:
    """Strictly ascending, by code point; the message names the key."""
    check_ascending(["a", "b", "\u00e9", "\U0001f600"], "in byte order")
    assert is_ascending([])
    assert is_ascending([3])
    assert not is_ascending([1, 1])
    with pytest.raises(PydanticCustomError) as caught:
        check_ascending(["b", "a"], "by id")
    assert caught.value.message() == "the array is not sorted by id, or has a repeat"


def test_the_shared_field_types_accept_their_values() -> None:
    """Each type takes the form it names."""
    value = Typed.model_validate(_typed(options={"a": [1, 2]}, params={"b": "x"}))
    assert value.one == 1
    assert thaw_object(value.options) == {"a": [1, 2]}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"one": True}, "one: expected an integer, not bool"),
        ({"one": 2}, "one: Input should be 1"),
        ({"one": "1"}, "one: expected an integer, not str"),
        (
            {"day": "2021-9-29"},
            "day: String should match pattern '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'",
        ),
        (
            {"day": "2021-02-30"},
            "day: 2021-02-30 names no day from 0001-01-01 to 9999-12-31",
        ),
        (
            {"stamp": "2021-09-29T24:00:00Z"},
            "stamp: 2021-09-29T24:00:00Z names no real date and time",
        ),
        (
            {"stamp": "2021-09-29 03:14:15Z"},
            (
                "stamp: String should match pattern"
                " '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'"
            ),
        ),
        (
            {"text": "a\ud800"},
            "text: U+D800 is a surrogate code point, not a Unicode scalar value",
        ),
        ({"word": ""}, "word: String should have at least 1 character"),
        (
            {"word": "\udfff"},
            (
                "word: Input should be a valid string, unable to parse raw data as"
                " a unicode string"
            ),
        ),
        ({"options": {"a": 1.5}}, "options: options.a: a lock holds no float"),
        (
            {"params": {"a": [True]}},
            (
                "params: params.a: an array holds only strings, only integers, or"
                " only objects, and never arrays, booleans, nulls, or a mix"
            ),
        ),
    ],
)
def test_the_shared_field_types_refuse_other_values(
    changes: dict[str, object], message: str
) -> None:
    """Each type refuses what lies outside its form."""
    assert _message(Typed, _typed(**changes)) == message


def test_a_free_form_object_is_frozen() -> None:
    """The model owns its free-form values, and nobody can change them."""
    options = {"a": [{"b": "x"}, {"b": "y"}], "c": None}
    value = Typed.model_validate(_typed(options=options))
    untyped(options["a"]).append(3)
    assert thaw_object(value.options) == {"a": [{"b": "x"}, {"b": "y"}], "c": None}
    assert type(value.options) is FrozenObject
    assert value.options["a"] == (FrozenObject({"b": "x"}), FrozenObject({"b": "y"}))
    with pytest.raises(TypeError):
        untyped(value.options)["c"] = 1
    with pytest.raises(AttributeError):
        untyped(value.options["a"]).append(4)
    again = Typed.model_validate(
        _typed(options={"c": None, "a": [{"b": "x"}, {"b": "y"}]})
    )
    assert value == again
    assert hash(value) == hash(again)


def test_a_frozen_object_is_a_read_only_mapping() -> None:
    """It iterates, sizes, compares, and hashes by its members."""
    frozen = freeze_object({"b": 1, "a": [True, None]})
    assert list(frozen) == ["b", "a"]
    assert len(frozen) == 2
    assert frozen == FrozenObject({"a": (True, None), "b": 1})
    assert frozen != FrozenObject({"b": 1})
    assert frozen != {"b": 1, "a": (True, None)}
    assert hash(frozen) == hash(FrozenObject({"a": (True, None), "b": 1}))
    assert repr(frozen) == "FrozenObject({'b': 1, 'a': (True, None)})"
    assert freeze(frozen) is frozen
    assert freeze((1, [2])) == (1, (2,))
    assert thaw(freeze([1, {"x": [2.5, "y"]}])) == [1, {"x": [2.5, "y"]}]
    assert thaw("s") == "s"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"a": True}, {"a": 1}),
        ({"a": False}, {"a": 0}),
        ({"a": 1}, {"a": 1.0}),
        ({"a": [True]}, {"a": [1]}),
        ({"a": [1, 2]}, {"a": [1]}),
        ({"a": {"b": True}}, {"a": {"b": 1}}),
        ({"a": {"b": 1}}, {"a": {"c": 1}}),
        ({"a": None}, {"a": 0}),
        ({"a": "1"}, {"a": 1}),
        ({"a": [1]}, {"a": {"0": 1}}),
    ],
)
def test_frozen_objects_compare_as_json_values(
    one: dict[str, object], other: dict[str, object]
) -> None:
    """JSON `true` is not 1, and 1 is not 1.0, at any depth."""
    first, second = freeze_object(one), freeze_object(other)
    assert first != second
    assert second != first
    assert not same_json(first, second)
    assert hash(first) != hash(second)
    assert first == freeze_object(one)
    assert hash(first) == hash(freeze_object(one))
    assert len({first, second}) == 2


def test_same_json_compares_any_frozen_value() -> None:
    """Scalars, arrays, and objects, by type and value."""
    assert same_json(None, None)
    assert same_json((1, "a", FrozenObject({})), (1, "a", FrozenObject({})))
    assert not same_json(left=True, right=1)
    assert not same_json((1,), (1, 2))
    assert not same_json(1, 2)
    assert same_json(FrozenObject({"a": 1, "b": 2}), FrozenObject({"b": 2, "a": 1}))
    deep: object = {}
    for _ in range(32):
        deep = {"a": [deep]}
    assert same_json(freeze(deep), freeze(deep))
    assert hash(freeze(deep)) == hash(freeze(deep))


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (object(), "expected a JSON value, not object"),
        ([{"a": {1}}], "expected a JSON value, not set"),
        ({1: 2}, "expected a string as an object key, not int"),
    ],
)
def test_only_json_values_freeze(value: object, message: str) -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, message):
        freeze(value)


def test_a_frozen_object_given_from_python_is_checked_again() -> None:
    """A frozen value is thawed and held to the same rules."""
    value = Typed.model_validate(_typed(options=FrozenObject({"a": (1, 2)})))
    assert thaw_object(value.options) == {"a": [1, 2]}
    assert _message(Typed, _typed(options=FrozenObject({"a": (2, 1)}))) == (
        "options: options.a: the array is not sorted by value, or has a repeat"
    )
    assert _message(Typed, _typed(options=[])) == (
        "options: expected a JSON object, not list"
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        9007199254740991,
        "",
        "\u00e9",
        [],
        ["a", "b"],
        ["B", "a"],
        [1, 2],
        [{"b": 1}, {"a": 2}],
        {"a key ~": {"nested": [{"x": ["1", "2"]}]}},
    ],
)
def test_the_general_rules_accept_json_native_values(value: JsonValue) -> None:
    """Objects, arrays, strings, integers in range, booleans, and null."""
    check_json_native(value, "options")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (-1, "options: an integer in a lock lies from 0 to 2^53 - 1"),
        (9007199254740992, "options: an integer in a lock lies from 0 to 2^53 - 1"),
        (1.0, "options: a lock holds no float"),
        ((1,), "options: a lock holds no tuple"),
        ("\ud800", "U+D800 is a surrogate code point, not a Unicode scalar value"),
        ({"": 1}, "options: an object key is printable ASCII, not ''"),
        ({"\t": 1}, "options: an object key is printable ASCII, not '\\t'"),
        ({"\u00e9": 1}, "options: an object key is printable ASCII, not '\u00e9'"),
        ({1: 1}, "options: an object key is printable ASCII, not 1"),
        (["b", "a"], "options: the array is not sorted in byte order, or has a repeat"),
        (["a", "a"], "options: the array is not sorted in byte order, or has a repeat"),
        ([2, 1], "options: the array is not sorted by value, or has a repeat"),
        (
            [1, "a"],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
        (
            [[1]],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
        (
            [True, False],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
        (
            [None],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
        (
            [{}, 1],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
        (
            {"a": {"b": [3, 2]}},
            "options.a.b: the array is not sorted by value, or has a repeat",
        ),
        ({"a": [{"b": 1.5}]}, "options.a[0].b: a lock holds no float"),
        (
            [[]],
            (
                "options: an array holds only strings, only integers, or only objects,"
                " and never arrays, booleans, nulls, or a mix"
            ),
        ),
    ],
)
def test_the_general_rules_refuse_everything_else(value: object, message: str) -> None:
    """A number out of range, a float, a bad key, an unsorted or mixed array."""
    assert _rule(value) == message


def test_a_bool_is_not_an_integer_of_an_array() -> None:
    """`[1, true]` mixes an integer and a boolean."""
    assert _rule([1, True]).startswith("options: an array holds only strings")


def test_the_validator_factories_build_validators_when_called() -> None:
    """Models built at run time, so that each factory runs inside the test."""

    class Keyed(Model):
        """Sorted by their own value, and by a key."""

        plain: Annotated[Array[str], ascending()]
        keyed: Annotated[Array[Pair], ascending(lambda p: p.b, "by b")]
        free: Annotated[FrozenObject, json_object("free")]
        cid: Annotated[str, Field(pattern="^[0-9]{1,16}$"), at_most_max("ID")]

    value = Keyed.model_validate(
        {
            "plain": ["a", "b"],
            "keyed": [{"a": 2, "b": "x"}, {"a": 1, "b": "y"}],
            "free": {"k": [1, 2]},
            "cid": "9007199254740991",
        }
    )
    assert value.plain == ("a", "b")
    assert [pair.a for pair in value.keyed] == [2, 1]
    assert thaw_object(value.free) == {"k": [1, 2]}
    assert value.cid == "9007199254740991"
    changes = [
        (
            {"plain": ["b", "a"]},
            "plain: the array is not sorted in byte order, or has a repeat",
        ),
        (
            {"keyed": [{"a": 1, "b": "y"}, {"a": 2, "b": "x"}]},
            "keyed: the array is not sorted by b, or has a repeat",
        ),
        (
            {"free": {"k": [2, 1]}},
            "free: free.k: the array is not sorted by value, or has a repeat",
        ),
        (
            {"cid": "9007199254740992"},
            "cid: the ID 9007199254740992 is above 2^53 - 1",
        ),
    ]
    base = {"plain": [], "keyed": [], "free": {}, "cid": "1"}
    for change, message in changes:
        assert _message(Keyed, {**base, **change}) == message


def test_a_location_inside_a_larger_document() -> None:
    """The root starts every location of a member validated alone."""
    with pytest.raises(ValidationError) as caught:
        Pair.model_validate({"a": 1})
    assert validation_message(caught.value, "pair", inside=True) == (
        "pair.b: Field required"
    )
    with pytest.raises(ValidationError) as caught:
        Pair.model_validate([])
    assert validation_message(caught.value, "pair", inside=True) == (
        "pair: Input should be a valid dictionary or instance of Pair"
    )


def test_the_general_rules_take_memory_by_nesting_not_by_size() -> None:
    """No location is written out unless a rule fails.

    A long key over a long array once cost a location string per element:
    gigabytes for an input of half a megabyte.
    """
    value = {"k" * 20_000: list(range(100_000)), "o": [{"x": n} for n in range(1000)]}
    tracemalloc.start()
    try:
        check_json_native(value, "options")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000


def test_a_long_key_is_cut_short_in_a_message() -> None:
    """The location names the long key; the bad key is shown cut short."""
    bad = "\t" * 100
    message = _rule({"a": {bad: 1}})
    assert (
        message
        == f"options.a: an object key is printable ASCII, not {repr(bad)[:40]}..."
    )
    long_key = "k" * 100_000
    message = _rule({long_key: [2, 1]})
    assert message == (
        f"options.{long_key}: the array is not sorted by value, or has a repeat"
    )


def test_free_form_values_nest_at_most_32_deep() -> None:
    """The nesting limit, counted from the free-form object itself."""
    deep: object = {}
    for _ in range(31):
        deep = {"a": deep}
    check_json_native(deep, "options")
    message = _rule({"a": deep})
    assert message.endswith(": arrays and objects nest more than 32 deep")
    assert message.startswith("options" + ".a" * 32)
    assert _rule([[]]).startswith("options: an array holds only strings")


def test_an_integer_of_an_array_is_checked_with_its_place() -> None:
    """An integer out of range is named by its index."""
    assert _rule({"a": [1, 9007199254740992]}) == (
        "options.a[1]: an integer in a lock lies from 0 to 2^53 - 1"
    )
    assert _rule(["a", "\ud800"]) == (
        "U+D800 is a surrogate code point, not a Unicode scalar value"
    )


def test_arrays_of_objects_count_toward_the_nesting() -> None:
    """Each array and each object adds a level."""
    deep: object = {}
    for _ in range(15):
        deep = [{"a": deep}]
    check_json_native({"a": deep}, "options")
    message = _rule({"a": [{"a": deep}]})
    assert (
        message
        == "options" + ".a[0]" * 16 + ": arrays and objects nest more than 32 deep"
    )
    message = _rule({"a": [[{"b": [deep]}]]})
    assert message.startswith("options.a: an array holds only strings")


def test_a_list_that_nests_too_deep_is_named() -> None:
    """The place of the array that is too deep is in the message."""
    deep: object = {}
    for _ in range(31):
        deep = {"a": deep}
    assert _rule({"b": [deep]}) == (
        "options.b[0]" + ".a" * 30 + ": arrays and objects nest more than 32 deep"
    )


def test_a_key_of_40_characters_is_shown_whole() -> None:
    """Only a longer key is cut short in a message."""
    key = "\t" * 19
    assert len(repr(key)) == 40
    assert _rule({key: 1}) == f"options: an object key is printable ASCII, not {key!r}"


class Checked(Model):
    """A model whose rule raises a `ValueError` of its own."""

    value: Annotated[int, AfterValidator(_odd)]


def test_a_value_error_is_described_by_its_own_message() -> None:
    """Pydantic's prefix "Value error, " is left out."""
    with pytest.raises(ValidationError) as caught:
        Checked.model_validate({"value": 2})
    assert validation_message(caught.value, "checked") == "value: 2 is even"


def test_an_array_at_the_33rd_level_is_named() -> None:
    """An array counts as a level of its own, like an object."""
    deep: object = ["x"]
    for _ in range(32):
        deep = {"a": deep}
    assert (
        _rule(deep)
        == "options" + ".a" * 32 + ": arrays and objects nest more than 32 deep"
    )
