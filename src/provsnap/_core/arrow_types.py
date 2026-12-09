# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The Arrow types that carry each type name of lock version 1, and descriptions.

Implements the last column of the table in "The Type Vocabulary" in the lock
specification (`docs/spec/lock-v1.md`), which allows no other Arrow type, as
ADR 0018, Canonical JSON and the Number Domain, decides. It also derives a
record set's schema description from what its adapter declares ("The
Description" and "Field Attributes" in the lock specification), and checks it
as a reader of a lock would. The digest modules never import it, so they never
load pyarrow.
"""

from collections.abc import Callable, Collection, Mapping

import pyarrow as pa

from provsnap._core.canonical import JsonValue, misuse
from provsnap._core.errors import InternalError, InvalidFieldError
from provsnap._core.schema import Schema, parse_schema


def type_name_of(arrow_type: pa.DataType) -> str:
    """Return the type name that an Arrow type carries.

    Integer widths and signedness, string offset widths, dictionary encoding,
    and the name and nullability of a list's item field never matter.

    Args:
        arrow_type: The Arrow data type of a column.

    Returns:
        One of the ten type names, such as `int` or `list<string>`.

    Raises:
        InternalError: If `arrow_type` is not an Arrow data type.
        InvalidFieldError: If no type name covers it, as for `float32`, a
            timestamp, a `large_list`, or a list of lists.
    """
    if not isinstance(arrow_type, pa.DataType):
        raise misuse(arrow_type, "an Arrow data type")
    if pa.types.is_list(arrow_type):
        item_name = _scalar_type_name(arrow_type.value_type)
        name = None if item_name is None else f"list<{item_name}>"
    else:
        name = _scalar_type_name(arrow_type)
    if name is None:
        msg = f"the Arrow type {arrow_type} is outside the type vocabulary"
        raise InvalidFieldError(msg)
    return name


def describe_schema(
    schema: pa.Schema,
    roles: Mapping[str, Mapping[str, JsonValue]],
    hashed: Collection[str],
) -> Schema:
    """Derive a record set's schema description from its declaration, and check it.

    Each column of the Arrow schema gives one field of the description: its
    name, its type name through `type_name_of`, and its nullability. The
    declaration adds the column's role, with the members that the role
    requires, and whether the column is hashed. The description then goes
    through `parse_schema`, so that it is refused here when a reader of the
    lock would refuse it.

    Args:
        schema: The declared Arrow schema, which holds the three described
            reserved columns and no column that the engine adds, such as
            `_record_sha256`.
        roles: For each column that has a role, the role's part of its field:
            `role` and the role's members, as `ColumnRole.description` of
            `provsnap._core.adapters` gives it. A column not named has no
            role. The five members that every field has come from the schema
            and `hashed`, never from here.
        hashed: The names of the columns that enter the record hash.

    Returns:
        The checked schema, as `parse_schema` returns it.

    Raises:
        InternalError: If `schema` is not an Arrow schema, or `roles` or
            `hashed` names a column that it lacks.
        InvalidFieldError: If a column's Arrow type carries no type name, or
            a role's members do not fit it.
        InvalidColumnNameError: If a column's name breaks the grammar or is
            reserved.
        DuplicateColumnNameError: If two columns share a name.
        RoleRuleError: If the fields break a rule of "Role Rules" in the lock
            specification.
        InvalidUnicodeError: If a member's string holds a surrogate.
    """
    if not isinstance(schema, pa.Schema):
        raise misuse(schema, "an Arrow schema")
    names = set(schema.names)
    if not set(roles) <= names or not set(hashed) <= names:
        msg = "a role or a hashed column names no column of the schema"
        raise InternalError(msg)
    fields: list[JsonValue] = [
        {
            "role": None,
            **roles.get(column.name, {}),
            "name": column.name,
            "type": type_name_of(column.type),
            "nullable": column.nullable,
            "hashed": column.name in hashed,
        }
        for column in schema
    ]
    return parse_schema({"fields": fields})


def _scalar_type_name(arrow_type: pa.DataType) -> str | None:
    if pa.types.is_dictionary(arrow_type):
        return "string" if _is_string(arrow_type.value_type) else None
    for is_type, name in _SCALAR_TYPES:
        if is_type(arrow_type):
            return name
    return None


def _is_string(arrow_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_string(arrow_type)
        or pa.types.is_large_string(arrow_type)
        or pa.types.is_string_view(arrow_type)
    )


_SCALAR_TYPES: tuple[tuple[Callable[[pa.DataType], bool], str], ...] = (
    (pa.types.is_boolean, "bool"),
    (pa.types.is_integer, "int"),
    (pa.types.is_float64, "float64"),
    (_is_string, "string"),
    (pa.types.is_date32, "date32"),
)
