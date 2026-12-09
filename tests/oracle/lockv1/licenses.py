# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The license that a registry's rules give a record.

This module implements the rules of "`licensing`" in the lock specification
(`docs/spec/lock-v1.md`) that assign a record its license, and ADR 0030 records
their reasons.

The registry's file format is not part of lock version 1, so these functions
take its rules as plain values: each rule with an `id`, a `license`, and
a `key` that maps every key column to its expected value. They read only
the members that decide a license.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import cast

from .canonical import ascii_lower
from .errors import fail
from .records import LICENSE_ID

UNVERIFIED = "LicenseRef-provsnap-unverified"
"""The reserved ID of a record that no rule matched."""

CONFLICT = "LicenseRef-provsnap-conflict"
"""The reserved ID of a record that matched rules of two licenses."""

RESERVED_LICENSES = frozenset({UNVERIFIED, CONFLICT})
"""The two reserved license IDs."""

_RESERVED_LOWER = frozenset(ascii_lower(license_id) for license_id in RESERVED_LICENSES)
_WHITESPACE = " \t\n\r\x0c\x0b"

type KeyValue = str | None
"""One key column's value in a key or a rule: a string or null."""


def is_reserved_license(license_id: str) -> bool:
    """Tell whether a license ID is reserved, in any letter case.

    Args:
        license_id: The license ID.

    Returns:
        Whether it equals a reserved ID after ASCII lowercasing.
    """
    return ascii_lower(license_id) in _RESERVED_LOWER


def check_registry_license_ids(license_ids: Iterable[object]) -> None:
    """Check the license IDs that a registry holds.

    Args:
        license_ids: The registry's license IDs.

    Raises:
        LockV1Error: `registry.invalid` for an ID that is not a license ID, and for
            two IDs that are equal after ASCII lowercasing.
    """
    seen: dict[str, str] = {}
    for license_id in license_ids:
        if not isinstance(license_id, str) or not LICENSE_ID.fullmatch(license_id):
            fail("registry.invalid", f"{license_id!r} is not a license ID")
        folded = ascii_lower(license_id)
        if folded in seen:
            first = seen[folded]
            if first == license_id:
                fail("registry.invalid", f"{license_id} is listed twice")
            fail(
                "registry.invalid",
                f"{first} and {license_id} differ only in letter case",
            )
        seen[folded] = license_id


def trim_key_value(value: str) -> str:
    """Trim a key value for matching.

    Args:
        value: A string value of a key or a rule.

    Returns:
        The value without the six ASCII whitespace characters at either end:
        space, tab, line feed, carriage return, form feed, and vertical tab.
        Nothing else is removed, and letter case is kept.
    """
    return value.strip(_WHITESPACE)


type RuleIndex = dict[tuple[KeyValue, ...], tuple[str, str]]
"""Each rule's trimmed key, mapped to its ID and its license ID."""


def load_rules(
    key_columns: Sequence[str], rules: Iterable[Mapping[str, object]]
) -> RuleIndex:
    """Load the rules of one record set, and reject any two that overlap.

    Two rules overlap when their trimmed values agree in every key column, with
    null, the empty string, and whitespace counted as one value. Overlap is an
    error whatever licenses the two rules name.

    Args:
        key_columns: The record set's key columns.
        rules: The record set's rules.

    Returns:
        Each rule's key, trimmed for matching, mapped to the rule's ID and license.

    Raises:
        LockV1Error: `registry.invalid` for key columns that are not distinct
            strings, for a malformed rule, and for two rules that can match the
            same key. A rule is malformed when it does not give one string or null
            for each key column, when its license is not a license ID, or when
            another rule has its ID.
    """
    columns = list(key_columns)
    if not all(isinstance(c, str) for c in columns) or len(set(columns)) != len(
        columns
    ):
        fail("registry.invalid", "the key columns are distinct strings")
    index: RuleIndex = {}
    overlap: dict[tuple[str, ...], str] = {}
    rule_ids: set[str] = set()
    for rule in rules:
        if not isinstance(rule, Mapping):
            fail("registry.invalid", f"a rule is an object, not {type(rule).__name__}")
        rule_id, key, license_id = rule.get("id"), rule.get("key"), rule.get("license")
        if not isinstance(rule_id, str) or rule_id in rule_ids:
            fail("registry.invalid", "rule IDs are strings, each used once")
        rule_ids.add(rule_id)
        if not isinstance(license_id, str) or not LICENSE_ID.fullmatch(license_id):
            fail("registry.invalid", f"{rule_id}: its license is not a license ID")
        values = _key_values(
            key, columns, ("registry.invalid", "registry.invalid"), f"rule {rule_id}"
        )
        trimmed = tuple(None if v is None else trim_key_value(v) for v in values)
        loose = tuple(v or "" for v in trimmed)
        if loose in overlap:
            fail(
                "registry.invalid",
                f"the rules {overlap[loose]} and {rule_id} can match the same key",
            )
        overlap[loose] = rule_id
        index[trimmed] = (rule_id, license_id)
    return index


def _key_values(
    key: object, columns: list[str], codes: tuple[str, str], owner: str
) -> tuple[KeyValue, ...]:
    """Read a key's value for each key column.

    A key, or a rule's expected values, holds exactly the key columns, each
    with a string or null. `codes` names the condition for the wrong
    columns, then for a wrong value.
    """
    if (
        not isinstance(key, Mapping)
        or len(key) != len(columns)
        or any(column not in key for column in columns)
    ):
        fail(
            codes[0],
            f"{owner}: a value for every key column, and for no other column",
        )
    values = tuple(key[column] for column in columns)
    if any(value is not None and not isinstance(value, str) for value in values):
        fail(codes[1], f"{owner}: a key value is a string or null")
    return cast("tuple[KeyValue, ...]", values)


def assign_license(
    key_columns: Sequence[str],
    rules: Iterable[Mapping[str, object]],
    keys: Iterable[Mapping[str, object]],
) -> str:
    """Give a record its license from its keys.

    A rule matches a key when every key column agrees: both null, or strings
    equal after trimming. When the matched rules name two or more licenses,
    the record gets the conflict ID. Otherwise, it is unverified when a key
    matches no rule, when it has no key, or when there is no rule. In every
    other case, it gets the one license.

    Args:
        key_columns: The record set's key columns.
        rules: The record set's rules.
        keys: The record's keys, as its adapter gives them.

    Returns:
        The record's `_license`.

    Raises:
        LockV1Error: The codes of `load_rules`; `record.column_mismatch` for a key
            that does not hold exactly the key columns, and `canonical.type_mismatch`
            for a key value that is neither a string nor null.
    """
    columns = list(key_columns)
    index = load_rules(columns, rules)
    matched: set[str] = set()
    unmatched = not index
    count = 0
    for key in keys:
        count += 1
        values = _key_values(
            key, columns, ("record.column_mismatch", "canonical.type_mismatch"), "a key"
        )
        rule = index.get(
            tuple(None if v is None else trim_key_value(v) for v in values)
        )
        if rule is None:
            unmatched = True
        else:
            matched.add(rule[1])
    if len(matched) > 1:
        return CONFLICT
    if unmatched or count == 0:
        return UNVERIFIED
    (license_id,) = matched
    return license_id
