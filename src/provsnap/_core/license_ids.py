# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""License IDs, the one license that each record carries.

Implements the grammar of a license ID from "`licensing`" in the lock
specification (`docs/spec/lock-v1.md`): a license ID is an SPDX license
identifier or a `LicenseRef-` identifier, never a license expression. Under
ADR 0019, Unicode Without Normalization, it is ASCII, with a stated grammar.
The two reserved IDs are reserved in any letter case, which an ASCII table
folds.
"""

import re
from typing import TypeGuard

from provsnap._core.canonical import ascii_lowercase

LICENSE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,127}", re.ASCII)
"""The grammar of a license ID: at most 128 ASCII characters."""

_RESERVED_FOLDED = frozenset(
    {"licenseref-provsnap-unverified", "licenseref-provsnap-conflict"}
)


def fold_case(license_id: str) -> str:
    """Fold the ASCII letters of a license ID to lowercase.

    Args:
        license_id: A license ID.

    Returns:
        The ID with A to Z as a to z, and every other character as it is.
    """
    return ascii_lowercase(license_id)


def is_reserved_license(license_id: str) -> bool:
    """Tell whether a license ID is one of the two reserved IDs, in any letter case.

    Args:
        license_id: A license ID.

    Returns:
        Whether it folds, by ASCII case alone, to
        `LicenseRef-provsnap-unverified` or `LicenseRef-provsnap-conflict`.

    Examples:
        >>> is_reserved_license("licenseref-provsnap-conflict")
        True
    """
    return fold_case(license_id) in _RESERVED_FOLDED


def is_license_id(value: object) -> TypeGuard[str]:
    """Tell whether a value is a license ID.

    Args:
        value: Any value.

    Returns:
        `True` exactly when `value` is a `str` that matches
        `^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$`.
    """
    return type(value) is str and LICENSE_ID.fullmatch(value) is not None
