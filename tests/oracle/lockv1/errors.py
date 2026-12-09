# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The error conditions of lock version 1, and their exit codes.

This module implements "Error Conditions" and "Exit Codes" in the lock
specification (`docs/spec/lock-v1.md`). ADR 0013 records the reasons for the
exit codes and their origins.
"""

from typing import NoReturn

CODES = frozenset(
    {
        "canonical.integer_out_of_domain",
        "canonical.float_not_finite",
        "canonical.invalid_unicode",
        "canonical.type_mismatch",
        "canonical.null_not_allowed",
        "canonical.date_out_of_range",
        "canonical.duplicate_key",
        "canonical.nesting_too_deep",
        "schema.missing",
        "schema.invalid_name",
        "schema.duplicate_name",
        "schema.invalid_field",
        "schema.role_rule",
        "record.invalid_id",
        "record.duplicate_id",
        "record.column_mismatch",
        "record.invalid_value",
        "date.invalid",
        "date.invalid_window",
        "sequence.invalid_character",
        "sequence.empty",
        "artifact.gzip_invalid",
        "index.unsorted",
        "index.lock_mismatch",
        "registry.invalid",
        "recipe.too_large",
        "recipe.invalid_structure",
        "recipe.invalid_id",
        "recipe.invalid_name",
        "recipe.duplicate_source",
        "recipe.invalid_pin",
        "recipe.invalid_selection",
        "lock.too_large",
        "lock.invalid_encoding",
        "lock.invalid_json",
        "lock.unsupported_version",
        "lock.snapshot_id_mismatch",
        "lock.licensing_id_mismatch",
        "lock.invalid_structure",
        "lock.unsafe_name",
        "lock.unknown_source",
        "lock.unknown_transform",
    }
)
"""The 42 stable error codes."""

ORIGINS = ("user_input", "upstream", "stored", "provsnap")
"""The origins of a rejected input; the last is provsnap itself."""

_FIXED_EXIT_CODES = {
    # The nineteen conditions with one exit code for the first three origins.
    # Every other condition is a data condition, whose code follows the origin.
    "recipe.too_large": 2,
    "recipe.invalid_structure": 2,
    "recipe.invalid_id": 2,
    "recipe.invalid_name": 2,
    "recipe.duplicate_source": 2,
    "recipe.invalid_pin": 2,
    "recipe.invalid_selection": 2,
    "date.invalid_window": 2,
    "lock.too_large": 2,
    "lock.invalid_encoding": 2,
    "lock.invalid_json": 2,
    "lock.unsupported_version": 2,
    "lock.invalid_structure": 2,
    "lock.unsafe_name": 2,
    "lock.unknown_source": 2,
    "lock.unknown_transform": 2,
    "lock.snapshot_id_mismatch": 4,
    "lock.licensing_id_mismatch": 4,
    "index.lock_mismatch": 4,
}
_DATA_EXIT_CODES = {"user_input": 2, "upstream": 6, "stored": 4}
_DEFECT = 1
"""The exit code of every condition that provsnap's own output raises."""


class LockV1Error(ValueError):
    """An input that lock version 1 rejects, with its condition.

    Attributes:
        code: One of `CODES`.
        detail: An informative note on what was wrong.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        """Name the condition and what broke it.

        Args:
            code: One of `CODES`.
            detail: An informative note.

        Raises:
            ValueError: If `code` is not one of `CODES`.
        """
        if code not in CODES:
            message = f"not an error condition of the lock specification: {code}"
            raise ValueError(message)
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def exit_code(code: str, origin: str) -> int:
    """Give the exit code of a command that stops on a condition.

    Args:
        code: One of `CODES`.
        origin: One of `ORIGINS`: where the rejected input came from.

    Returns:
        2, 4, or 6; and 1 for every condition from provsnap itself, which comes
        before the fixed codes.

    Raises:
        ValueError: For a code that is not one of `CODES`, or an origin that is
            not one of `ORIGINS`.
    """
    if code not in CODES or origin not in ORIGINS:
        message = f"no exit code for {code!r} from {origin!r}"
        raise ValueError(message)
    if origin == "provsnap":
        return _DEFECT
    return _FIXED_EXIT_CODES.get(code, _DATA_EXIT_CODES[origin])


def fail(code: str, detail: str = "") -> NoReturn:
    """Reject an input with an error condition.

    Args:
        code: One of `CODES`.
        detail: An informative note.

    Raises:
        LockV1Error: Always.
    """
    raise LockV1Error(code, detail)
