# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The base of every model in the pure core, and the field types they share.

Every model is a pydantic model, strict and frozen, that accepts no member
beyond those it declares, by ADR 0010, Pydantic 2, Strict and Frozen, with
JSON-Native Lock Fields. A lock model holds JSON-native values only: strings,
integers, booleans, null, arrays, and objects. An array is held as a tuple, a
date as a date string. A model only validates. No digest is ever computed
over a model or over its dump, only over the parsed JSON value that the model
was validated from.

This module also implements the general rules of
"Top Level and General Rules" in the lock specification (`docs/spec/lock-v1.md`):
the numbers and keys a lock may hold, and the order of its arrays. The order
holds for the arrays inside the free-form objects of a source's `options`
and a transform's `params` too.

A rule that a model enforces fails as a pydantic `ValidationError`. The code
that validates a whole document turns that error into the error condition
that the document's kind calls for, with `validation_message`.
"""

import functools
import re
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, LiteralString, Self, TypeVar, override

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    PlainSerializer,
    PlainValidator,
    Tag,
    ValidationError,
    WithJsonSchema,
)
from pydantic_core import CoreSchema, PydanticCustomError

from provsnap._core.canonical import (
    MAX_INTEGER,
    MAX_NESTING,
    SHOWN,
    JsonValue,
    check_string,
    misuse,
)
from provsnap._core.errors import InvalidDateError, InvalidUnicodeError, ProvsnapError
from provsnap._core.values import check_timestamp_string, parse_date_string

_T = TypeVar("_T")

RULE = "provsnap_rule"
"""The pydantic error type of every rule that a model of the pure core adds."""

TAG_MARK = "@"
"""The mark that starts the name of each member of a tagged union.

Pydantic puts the tag of a union member into an error's location. The tags
start with this mark, so that `validation_message` can leave them out.
"""

DIGEST_PATTERN = "^sha256:[0-9a-f]{64}$"
"""A digest string."""

DATE_PATTERN = "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
"""The form of a date string. The day must also be real."""

TIMESTAMP_PATTERN = "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
"""The form of a timestamp string. The time must also be real."""

SOURCE_ID_PATTERN = "^[a-z][a-z0-9_]{0,31}$"
"""A source ID."""

SHORT_NAME_PATTERN = "^[a-z][a-z0-9_]{0,63}$"
"""The short name of a record set."""

RECORD_SET_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,63}$"
"""The name of a record set, `<source id>.<short name>`."""

PRINTABLE_PATTERN = r"^[\x21-\x7e]{1,255}$"
"""1 to 255 printable ASCII characters with no space."""

FILE_NAME_PATTERN = r"^[\x21-\x2e\x30-\x5b\x5d-\x7e]{1,255}$"
"""The form of a filename: 1 to 255 printable ASCII characters, with no space,
`/`, or backslash. A filename is also none of `NOT_FILE_NAMES`."""

NOT_FILE_NAMES = (".", "..")
"""The two strings of the form of a filename that name a directory, and so are
no filename."""

LICENSE_ID_PATTERN = "^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$"
"""A license ID."""

COLUMN_NAME_PATTERN = "^[a-z_][a-z0-9_]{0,63}$"
"""A column name."""

_KEY = re.compile(r"[\x20-\x7e]+", re.ASCII)


class Model(BaseModel):
    """The base of every model in the pure core: strict, frozen, and closed.

    Strict validation converts nothing: an integer is never read from a
    string, nor a boolean from an integer. A frozen model cannot be changed
    once it is built. A member that the model does not declare is an error.
    `model_copy` validates its result as a new model is validated, so that no
    copy escapes a rule of its own model. A rule that a containing model
    checks holds only for a copy of that model. So the filename rules, which
    `provsnap._core.lock.Lock` checks for the names of its parts, hold for a
    copy of a lock, not for a copy of a part alone.
    `model_construct` skips validation, as pydantic documents, and is not part
    of the interface of the pure core.
    """

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    @override
    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        """Return a copy with `update` applied, validated as a new model.

        Args:
            update: Members to replace, by name.
            deep: Ignored: every member is immutable, so a copy can share them.

        Returns:
            The copy.

        Raises:
            ValidationError: If the copy breaks a rule of the model.
        """
        del deep
        members = {name: getattr(self, name) for name in type(self).model_fields}
        members.update(update or {})
        return self.model_validate(members)


def rule_error(message: str, error_type: LiteralString = RULE) -> PydanticCustomError:
    """Build the error for a rule that a model adds to its field types.

    Args:
        message: What is wrong, for a person to read.
        error_type: The pydantic error type. The default marks a rule of the
            pure core; the code of an error condition marks a rule that has
            its own condition wherever the model is used.

    Returns:
        The error, for a validator to raise. Its message is `message`
        exactly, braces included.
    """
    return PydanticCustomError(error_type, "{message}", {"message": message})


def tag(name: str) -> Tag:
    """Name one member of a tagged union. See `TAG_MARK`.

    Args:
        name: The member's name, such as `rcsb`.

    Returns:
        The tag, whose name starts with `TAG_MARK`.
    """
    return Tag(TAG_MARK + name)


def validation_message(
    error: ValidationError, root: str, *, inside: bool = False
) -> str:
    """Describe the first failure of a validation, with its location.

    Args:
        error: The error that a model raised.
        root: What was validated, such as `lock`, for a failure of the
            whole value.
        inside: Whether the value is a member named `root` of a larger
            document, so that `root` starts every location, as in
            `content.name`.

    Returns:
        The location in the document, such as `content.sources[1].id`, a
        colon, and what is wrong there. If more failures follow, the message
        says how many.
    """
    # The message reads only the location and the text; the URL and the input
    # are left out so that a large input is not copied.
    failures = error.errors(include_url=False, include_input=False)  # pragma: no mutate
    first = failures[0]
    text = first["msg"]
    if first["type"] == "value_error":
        # A `ValueError` of a check carries its own message, which pydantic's
        # "Value error, " would only prefix.
        text = str(first["ctx"]["error"])
    message = f"{_location(first['loc'], root, inside=inside)}: {text}"
    if len(failures) > 1:
        message += f" (and {len(failures) - 1} more)"
    return message


def _location(loc: tuple[int | str, ...], root: str, *, inside: bool) -> str:
    parts = [root] if inside else []
    for step in loc:
        if type(step) is int:
            parts.append(f"[{step}]")
        elif not str(step).startswith(TAG_MARK):
            parts.append(f".{step}" if parts else str(step))
    return "".join(parts) or root


def first_error_type(error: ValidationError) -> str:
    """Return the pydantic error type of a validation's first failure.

    Args:
        error: The error that a model raised.

    Returns:
        The type, such as `missing` or the code of an error condition.
    """
    # Only the type is read; the URL and the input are left out, as above.
    failures = error.errors(include_url=False, include_input=False)  # pragma: no mutate
    return failures[0]["type"]


def _as_tuple(value: object) -> object:
    # A JSON array arrives as a list, and a strict tuple field takes only a
    # tuple. Anything else is left for the field's own check to refuse.
    return tuple(value) if type(value) is list else value


Array = Annotated[tuple[_T, ...], BeforeValidator(_as_tuple)]
"""An array of a lock, held as a tuple. A JSON array arrives as a list."""


@dataclass(frozen=True, slots=True)
class _ItemCount:
    # A bound on the length of an array, which the JSON Schema states as
    # `minItems` or `maxItems`. It is checked once the elements are valid, so that
    # a bad element is never reported a second time as a short array.
    minimum: int | None = None
    maximum: int | None = None

    def __call__(self, items: tuple[object, ...]) -> tuple[object, ...]:
        if self.minimum is not None and len(items) < self.minimum:
            msg = (
                f"the array needs at least {self.minimum} element(s), and has"
                f" {len(items)}"
            )
            raise rule_error(msg)
        if self.maximum is not None and len(items) > self.maximum:
            msg = (
                f"the array may have at most {self.maximum} element(s), and has"
                f" {len(items)}"
            )
            raise rule_error(msg)
        return items

    def __get_pydantic_json_schema__(
        self, schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> dict[str, Any]:
        result = handler(schema)
        if self.minimum is not None:
            result["minItems"] = self.minimum
        if self.maximum is not None:
            result["maxItems"] = self.maximum
        return result


_ONE_OR_MORE = _ItemCount(minimum=1)
_NONE = _ItemCount(maximum=0)

NonEmptyArray = Annotated[
    tuple[_T, ...],
    BeforeValidator(_as_tuple),
    AfterValidator(_ONE_OR_MORE),
    _ONE_OR_MORE,
]
"""An `Array` of at least one element, `minItems: 1` in the JSON Schema."""

EmptyArray = Annotated[
    tuple[_T, ...], BeforeValidator(_as_tuple), AfterValidator(_NONE), _NONE
]
"""An `Array` with no element, `maxItems: 0` in the JSON Schema."""


def is_ascending(keys: Iterable[Any]) -> bool:
    """Tell whether keys are strictly ascending.

    Strictly ascending is sorted with no repeat. Strings compare by code
    point, which is the byte order of their UTF-8 form.

    Args:
        keys: The sort key of each element, in the order of the array.

    Returns:
        Whether each key is greater than the one before.
    """
    iterator = iter(keys)
    previous = next(iterator, None)
    for key in iterator:
        if not previous < key:
            return False
        previous = key
    return True


def check_ascending(keys: Iterable[Any], what: str) -> None:
    """Check that keys are strictly ascending. See `is_ascending`.

    Args:
        keys: The sort key of each element, in the order of the array.
        what: The key, for the message, such as `by id`.

    Raises:
        PydanticCustomError: If one key is not greater than the one before.
    """
    if not is_ascending(keys):
        msg = f"the array is not sorted {what}, or has a repeat"
        raise rule_error(msg)


def ascending[T](
    key: Callable[[T], object] | None = None, what: str = "in byte order"
) -> AfterValidator:
    """Require an array to be strictly ascending, as `is_ascending` tells.

    Args:
        key: The sort key of an element; the element itself by default.
        what: The key, for the message.

    Returns:
        A validator for an `Array` field.
    """

    def check(items: tuple[T, ...]) -> tuple[T, ...]:
        check_ascending(items if key is None else map(key, items), what)
        return items

    return AfterValidator(check)


def at_most_max(kind: str) -> AfterValidator:
    """Require an ID of decimal digits to be at most 2^53 - 1.

    The ID's pattern allows at most 16 digits, so the value is parsed only
    from short text.

    Args:
        kind: What the ID is, for the message, such as `compound ID`.

    Returns:
        A validator for a string field whose pattern is decimal digits.
    """

    def check(text: str) -> str:
        if int(text) > MAX_INTEGER:
            msg = f"the {kind} {text} is above 2^53 - 1"
            raise rule_error(msg)
        return text

    return AfterValidator(check)


def _exact_integer(value: object) -> object:
    # A strict Literal[1] still takes True, because True == 1 in Python. An
    # integer member of a lock is never a boolean.
    if type(value) is not int:
        msg = f"expected an integer, not {type(value).__name__}"
        raise rule_error(msg)
    return value


One = Annotated[Literal[1], BeforeValidator(_exact_integer)]
"""The integer 1, and never `true`."""


def _real_day(text: str) -> str:
    try:
        parse_date_string(text)
    except InvalidDateError:
        msg = f"{text} names no day from 0001-01-01 to 9999-12-31"
        raise rule_error(msg) from None
    return text


def _real_time(text: str) -> str:
    try:
        check_timestamp_string(text)
    except InvalidDateError:
        msg = f"{text} names no real date and time"
        raise rule_error(msg) from None
    return text


def _scalar_values(text: str) -> str:
    # A string holds Unicode scalar values only. A lock read from text cannot
    # hold a surrogate, but a value constructed in Python can.
    try:
        return check_string(text)
    except InvalidUnicodeError as error:
        raise rule_error(str(error)) from None


Digest = Annotated[str, Field(pattern=DIGEST_PATTERN)]
"""A digest string."""

Count = Annotated[int, Field(ge=0, le=MAX_INTEGER)]
"""An integer from 0 to 2^53 - 1, the range of every number in a lock."""

DateString = Annotated[str, Field(pattern=DATE_PATTERN), AfterValidator(_real_day)]
"""A date string that names a real day."""

Timestamp = Annotated[str, Field(pattern=TIMESTAMP_PATTERN), AfterValidator(_real_time)]
"""A timestamp string that names a real date and time."""

Text = Annotated[str, AfterValidator(_scalar_values)]
"""Any string of Unicode scalar values."""

NonEmptyText = Annotated[str, Field(min_length=1), AfterValidator(_scalar_values)]
"""A string of Unicode scalar values that is not empty."""

SourceId = Annotated[str, Field(pattern=SOURCE_ID_PATTERN)]
"""A source ID."""

ShortName = Annotated[str, Field(pattern=SHORT_NAME_PATTERN)]
"""The short name of a record set."""

RecordSetName = Annotated[str, Field(pattern=RECORD_SET_NAME_PATTERN)]
"""The name of a record set."""

Printable = Annotated[str, Field(pattern=PRINTABLE_PATTERN)]
"""1 to 255 printable ASCII characters with no space."""

FileName = Annotated[
    str,
    Field(
        json_schema_extra={
            "pattern": FILE_NAME_PATTERN,
            "not": {"enum": list(NOT_FILE_NAMES)},
        }
    ),
]
"""A filename, which a model checks only as a string.

A string that is not a filename breaks a filename rule, whose condition,
`lock.unsafe_name`, is checked after every other rule of the lock: see
`provsnap._core.lock.check_file_name`. The JSON Schema states the form all the
same, and that the name is neither `.` nor `..`.
"""

LicenseId = Annotated[str, Field(pattern=LICENSE_ID_PATTERN)]
"""A license ID."""

ColumnName = Annotated[str, Field(pattern=COLUMN_NAME_PATTERN)]
"""A column name."""


type Frozen = bool | int | float | str | tuple[Frozen, ...] | FrozenObject | None
"""A JSON value that cannot change: arrays as tuples, objects as `FrozenObject`."""


class FrozenObject(Mapping[str, Frozen]):
    """A JSON object that cannot change, as a model holds a free-form one.

    A read-only mapping that hashes by its members, so that a model which
    holds one is hashable, and no member can change after the model's checks
    passed. Its arrays are tuples, and its objects are frozen too. `thaw`
    gives the plain JSON value back.

    Two frozen objects are equal when they hold the same JSON value: the
    same keys, and members of the same JSON type with equal values. So
    `true` never equals `1`, as Python's `True == 1` would have it, and
    an object never equals a `dict`.
    """

    __slots__ = ("_members",)

    def __init__(self, members: Mapping[str, Frozen]) -> None:
        """Hold a copy of the members.

        Args:
            members: Each key and its frozen value.
        """
        self._members = dict(members)

    @override
    def __getitem__(self, key: str) -> Frozen:
        return self._members[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._members)

    @override
    def __len__(self) -> int:
        return len(self._members)

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not FrozenObject:
            return NotImplemented
        return same_json(self, other)

    @override
    def __hash__(self) -> int:
        return hash(_typed(self))

    @override
    def __repr__(self) -> str:
        return f"FrozenObject({self._members!r})"


def _typed(value: Frozen) -> Hashable:
    # The value with the type of each member beside it: two values give equal
    # keys exactly when they are the same JSON value, and equal keys hash
    # alike. An object's members are a set, as their order does not count.
    if isinstance(value, FrozenObject):
        members = frozenset((key, _typed(member)) for key, member in value.items())
        return (FrozenObject, members)
    if isinstance(value, tuple):
        return (tuple, tuple(_typed(item) for item in value))
    return (type(value), value)


def same_json(left: Frozen, right: Frozen) -> bool:
    """Tell whether two frozen values are the same JSON value.

    Each member must have the same type, and the same value: `True` is not
    `1`, nor `1.0` the integer 1. The order of an object's members does
    not count.

    Args:
        left: A frozen JSON value.
        right: Another.

    Returns:
        Whether they are the same.
    """
    return _typed(left) == _typed(right)


def freeze(value: object) -> Frozen:
    """Return a JSON value that cannot change. See `FrozenObject`.

    Args:
        value: A JSON value, nested at most 32 deep, or a frozen one.

    Returns:
        The same value, with each array a tuple and each object a
        `FrozenObject`.

    Raises:
        InternalError: If `value` is not a JSON value.
    """
    if isinstance(value, FrozenObject):
        return value
    if isinstance(value, dict):
        return freeze_object(value)
    if isinstance(value, list | tuple):
        return tuple(freeze(item) for item in value)
    if value is None or isinstance(value, bool | int | float | str):
        return value
    raise misuse(value, "a JSON value")


def freeze_object(value: Mapping[Any, object]) -> FrozenObject:
    """Return a JSON object that cannot change. See `freeze`.

    Args:
        value: A JSON object.

    Returns:
        The object, frozen.

    Raises:
        InternalError: If a key is not a `str`, or a member is not a JSON
            value.
    """
    members: dict[str, Frozen] = {}
    for key, member in value.items():
        if not isinstance(key, str):
            raise misuse(key, "a string as an object key")
        members[key] = freeze(member)
    return FrozenObject(members)


def thaw(value: Frozen) -> JsonValue:
    """Return the plain JSON value of a frozen one. See `freeze`.

    Args:
        value: A frozen JSON value.

    Returns:
        The same value, with each tuple a list and each `FrozenObject` a
        `dict`: a fresh value that the caller may change.
    """
    if isinstance(value, FrozenObject):
        return thaw_object(value)
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


def thaw_object(value: FrozenObject) -> dict[str, JsonValue]:
    """Return the plain JSON object of a frozen one. See `thaw`.

    Args:
        value: A frozen JSON object.

    Returns:
        A fresh `dict`.
    """
    return {key: thaw(member) for key, member in value.items()}


# A place in a free-form value, kept as its parent and one step, so that no
# location string is built unless a rule fails.
type _Place = str | tuple[_Place, str | int]


def _render(place: _Place) -> str:
    steps: list[str | int] = []
    while type(place) is tuple:
        place, step = place
        steps.append(step)
    text = str(place)
    for step in reversed(steps):
        text += f"[{step}]" if type(step) is int else f".{step}"
    return text


def check_json_native(value: object, where: str) -> None:
    """Check a free-form value against the general rules of a lock.

    The `options` of a source and the `params` of a transform that the lock
    specification does not define hold any value under these rules:

    - A value is an object, an array, a string, an integer from 0 to
      2^53 - 1, a boolean, or null.
    - An object key is a nonempty string of printable ASCII, `U+0020` to
      `U+007E`.
    - An array holds only strings, sorted in the byte order of their UTF-8
      form; or only integers, sorted by value; or only objects, whose order
      the source's or the transform's own specification names. Each is
      strictly ascending. No array holds arrays, booleans, nulls, or a mix.
    - Arrays and objects nest at most 32 deep.

    The value is walked once, with a stack, and a location is written out
    only for a value that breaks a rule, so the walk takes memory in
    proportion to the value's nesting, not to its size.

    Args:
        value: The value, as parsed from JSON.
        where: Its location, for the message, such as `options`.

    Raises:
        PydanticCustomError: If a rule is broken. The message names the
            location of the value that breaks it.
    """
    pending: list[tuple[object, _Place, int]] = [(value, where, 1)]
    while pending:
        item, at, depth = pending.pop()
        if type(item) is dict:
            _check_json_depth(depth, at)
            for key, member in item.items():
                if type(key) is not str or _KEY.fullmatch(key) is None:
                    msg = (
                        f"{_render(at)}: an object key is printable ASCII, not"
                        f" {_shown(key)}"
                    )
                    raise rule_error(msg)
                if type(member) is dict or type(member) is list:
                    pending.append((member, (at, key), depth + 1))
                else:
                    _check_json_scalar(member, (at, key))
        elif type(item) is list:
            _check_json_depth(depth, at)
            _check_json_array(item, at)
            pending.extend(
                (member, (at, index), depth + 1)
                for index, member in enumerate(item)
                if type(member) is dict
            )
        else:
            _check_json_scalar(item, at)


def _shown(key: object) -> str:
    text = repr(key)
    return text if len(text) <= SHOWN else text[:SHOWN] + "..."


def _check_json_depth(depth: int, at: _Place) -> None:
    if depth > MAX_NESTING:
        msg = f"{_render(at)}: arrays and objects nest more than {MAX_NESTING} deep"
        raise rule_error(msg)


def _check_json_array(items: Sequence[object], at: _Place) -> None:
    kinds = {type(item) for item in items}
    if kinds <= {str}:
        _check_json_order(items, "in byte order", at)
        for item in items:
            _scalar_values(str(item))
    elif kinds <= {int}:
        for index, item in enumerate(items):
            _check_json_scalar(item, (at, index))
        _check_json_order(items, "by value", at)
    elif not kinds <= {dict}:
        msg = (
            f"{_render(at)}: an array holds only strings, only integers, or only"
            " objects, and never arrays, booleans, nulls, or a mix"
        )
        raise rule_error(msg)


def _check_json_order(items: Sequence[object], what: str, at: _Place) -> None:
    if not is_ascending(items):
        msg = f"{_render(at)}: the array is not sorted {what}, or has a repeat"
        raise rule_error(msg)


def _check_json_scalar(item: object, at: _Place) -> None:
    if type(item) is str:
        _scalar_values(item)
    elif type(item) is int:
        if not 0 <= item <= MAX_INTEGER:
            msg = f"{_render(at)}: an integer in a lock lies from 0 to 2^53 - 1"
            raise rule_error(msg)
    elif item is not None and type(item) is not bool:
        msg = f"{_render(at)}: a lock holds no {type(item).__name__}"
        raise rule_error(msg)


def _frozen_object(where: str, value: object) -> FrozenObject:
    # A `FrozenObject` given from Python is checked again, from its plain form.
    if type(value) is FrozenObject:
        value = thaw_object(value)
    if type(value) is not dict:
        msg = f"expected a JSON object, not {type(value).__name__}"
        raise rule_error(msg)
    check_json_native(value, where)
    return freeze_object(value)


def json_object(where: str) -> PlainValidator:
    """Require a free-form object to follow the general rules of a lock.

    Args:
        where: The object's name, for the message, such as `options`.

    Returns:
        A validator for a field of type `FrozenObject`: it runs
        `check_json_native` and holds the object frozen.
    """
    return PlainValidator(functools.partial(_frozen_object, where))


_FREE_FORM_SCHEMA: dict[str, JsonValue] = {"type": "object"}

Options = Annotated[
    FrozenObject,
    json_object("options"),
    PlainSerializer(thaw_object),
    WithJsonSchema(_FREE_FORM_SCHEMA),
]
"""The `options` of a source that the lock specification does not define."""

Params = Annotated[
    FrozenObject,
    json_object("params"),
    PlainSerializer(thaw_object),
    WithJsonSchema(_FREE_FORM_SCHEMA),
]
"""The `params` of a transform that the lock specification does not define."""


def provsnap_error_message(error: ProvsnapError) -> str:
    """Return the message of an error of the pure core, for a model's rule.

    Args:
        error: An error that a function of the pure core raised while a model
            checked a value with it.

    Returns:
        Its condition code and its message, such as
        `schema.role_rule: the schema needs ...`.
    """
    return f"{error.code}: {error}"
