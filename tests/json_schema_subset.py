# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A validator for the part of JSON Schema 2020-12 that the lock's schema uses.

The test suite has no JSON Schema library, so this module checks an instance
against a schema with exactly the keywords that `KEYWORDS` lists, by the
rules of the 2020-12 specification. A test checks that the shipped schema uses
no other keyword, so that nothing in it goes unchecked.

Three points follow the specification where Python would not. First, `true`
and `1` are different JSON values, so a boolean is neither an integer nor equal
to one. Second, a number with a zero fractional part, such as `1.0`, is an
integer under JSON Schema Validation section 6.1.1, and equals `1` under JSON
Schema Core section 4.2.2. Third, a `pattern` is an ECMA-262 expression, in
which `$` matches only at the very end of the string.
"""

import re
from collections.abc import Iterator, Mapping
from typing import Any

APPLICATORS = frozenset(
    {
        "$ref",
        "additionalProperties",
        "anyOf",
        "items",
        "not",
        "oneOf",
        "properties",
        "propertyNames",
    }
)
"""The keywords whose value is a schema or holds schemas."""

ASSERTIONS = frozenset(
    {
        "const",
        "enum",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "pattern",
        "required",
        "type",
    }
)
"""The keywords that assert something of the instance itself."""

ANNOTATIONS = frozenset({"$defs", "$schema", "description", "title"})
"""The keywords that assert nothing."""

KEYWORDS = APPLICATORS | ASSERTIONS | ANNOTATIONS
"""Every keyword this validator knows."""


def keywords_of(schema: Any) -> set[str]:  # noqa: ANN401 - a JSON value
    """List the keywords that a schema uses anywhere.

    Args:
        schema: A JSON Schema.

    Returns:
        Every key of every schema object in it, but not the names that
        `properties` and `$defs` give their subschemas.
    """
    found: set[str] = set()
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                found.add(key)
                if key in {"properties", "$defs"}:
                    pending.extend(value.values())
                elif key not in {"enum", "const", "required"}:
                    pending.append(value)
    return found


def errors(
    root: Mapping[str, Any],
    instance: Any,  # noqa: ANN401 - a JSON value
    schema: Any = None,  # noqa: ANN401 - a JSON value
) -> list[str]:
    """Validate an instance against a schema.

    Args:
        root: The whole schema, which `$ref` resolves against.
        instance: The parsed JSON value.
        schema: A part of `root` to validate against; `root` itself by
            default.

    Returns:
        A description of each failure, empty when the instance is valid.
    """
    return list(_errors(root, root if schema is None else schema, instance, "instance"))


def _errors(
    root: Mapping[str, Any],
    schema: Any,  # noqa: ANN401 - a JSON value
    instance: Any,  # noqa: ANN401 - a JSON value
    where: str,
) -> Iterator[str]:
    if schema is True:
        return
    if schema is False:
        yield f"{where}: no value is valid"
        return
    unknown = set(schema) - KEYWORDS
    if unknown:
        yield f"{where}: unknown keywords {sorted(unknown)}"
        return
    if "$ref" in schema:
        name = schema["$ref"].removeprefix("#/$defs/")
        yield from _errors(root, root["$defs"][name], instance, where)
    if "type" in schema and not _has_type(instance, schema["type"]):
        yield f"{where}: not of type {schema['type']}"
        return
    if "const" in schema and not _same(instance, schema["const"]):
        yield f"{where}: not {schema['const']!r}"
    if "enum" in schema and not any(_same(instance, v) for v in schema["enum"]):
        yield f"{where}: not one of {schema['enum']!r}"
    yield from _string_errors(schema, instance, where)
    yield from _number_errors(schema, instance, where)
    yield from _array_errors(root, schema, instance, where)
    yield from _object_errors(root, schema, instance, where)
    yield from _combinator_errors(root, schema, instance, where)


def _string_errors(
    schema: Mapping[str, Any], instance: object, where: str
) -> Iterator[str]:
    if type(instance) is not str:
        return
    if "minLength" in schema and len(instance) < schema["minLength"]:
        yield f"{where}: shorter than {schema['minLength']}"
    if "maxLength" in schema and len(instance) > schema["maxLength"]:
        yield f"{where}: longer than {schema['maxLength']}"
    if "pattern" in schema and _ecma(schema["pattern"]).search(instance) is None:
        yield f"{where}: does not match {schema['pattern']}"


def _number_errors(
    schema: Mapping[str, Any], instance: object, where: str
) -> Iterator[str]:
    if type(instance) not in {int, float}:
        return
    if "minimum" in schema and instance < schema["minimum"]:
        yield f"{where}: below {schema['minimum']}"
    if "maximum" in schema and instance > schema["maximum"]:
        yield f"{where}: above {schema['maximum']}"


def _array_errors(
    root: Mapping[str, Any], schema: Mapping[str, Any], instance: object, where: str
) -> Iterator[str]:
    if type(instance) is not list:
        return
    if "minItems" in schema and len(instance) < schema["minItems"]:
        yield f"{where}: fewer than {schema['minItems']} items"
    if "maxItems" in schema and len(instance) > schema["maxItems"]:
        yield f"{where}: more than {schema['maxItems']} items"
    if "items" in schema:
        for index, item in enumerate(instance):
            yield from _errors(root, schema["items"], item, f"{where}[{index}]")


def _object_errors(
    root: Mapping[str, Any], schema: Mapping[str, Any], instance: object, where: str
) -> Iterator[str]:
    if type(instance) is not dict:
        return
    for name in schema.get("required", ()):
        if name not in instance:
            yield f"{where}: lacks {name}"
    properties = schema.get("properties", {})
    for name, value in instance.items():
        if "propertyNames" in schema:
            yield from _errors(
                root, schema["propertyNames"], name, f"{where} key {name!r}"
            )
        if name in properties:
            yield from _errors(root, properties[name], value, f"{where}.{name}")
        elif "additionalProperties" in schema:
            yield from _errors(
                root, schema["additionalProperties"], value, f"{where}.{name}"
            )


def _combinator_errors(
    root: Mapping[str, Any], schema: Mapping[str, Any], instance: object, where: str
) -> Iterator[str]:
    if "anyOf" in schema and not any(
        not list(_errors(root, sub, instance, where)) for sub in schema["anyOf"]
    ):
        yield f"{where}: matches none of anyOf"
    if "oneOf" in schema:
        matches = sum(
            not list(_errors(root, sub, instance, where)) for sub in schema["oneOf"]
        )
        if matches != 1:
            yield f"{where}: matches {matches} of oneOf, not exactly 1"
    if "not" in schema and not list(_errors(root, schema["not"], instance, where)):
        yield f"{where}: matches what not excludes"


def _has_type(instance: object, expected: str | list[str]) -> bool:
    names = [expected] if isinstance(expected, str) else expected
    return any(_JSON_TYPES[name](instance) for name in names)


_JSON_TYPES = {
    "null": lambda value: value is None,
    "boolean": lambda value: type(value) is bool,
    "integer": lambda value: (
        type(value) is int or (type(value) is float and value.is_integer())
    ),
    "number": lambda value: type(value) in {int, float},
    "string": lambda value: type(value) is str,
    "array": lambda value: type(value) is list,
    "object": lambda value: type(value) is dict,
}


def _same(left: object, right: object) -> bool:
    # JSON equality: `true` is not `1`, and arrays and objects compare by member.
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same, left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same(left[k], right[k]) for k in left
        )
    return left == right


def _ecma(pattern: str) -> re.Pattern[str]:
    # In ECMA-262 a final `$` matches only at the end; in Python, also before a
    # final linefeed.
    if pattern.endswith("$"):
        pattern = pattern[:-1] + r"\Z"
    return re.compile(pattern, re.ASCII)
