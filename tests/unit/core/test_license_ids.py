# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the grammar of a license ID.

Covers the license-ID grammar of "`licensing`" in the lock specification
(`docs/spec/lock-v1.md`).
"""

import pytest

from provsnap._core.license_ids import is_license_id


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("CC0-1.0", True),
        ("LicenseRef-NCBI-public-domain", True),
        ("GPL-2.0+", True),
        ("A" * 128, True),
        ("A" * 129, False),
        ("", False),
        ("-CC0", False),
        ("CC BY", False),
        ("CC0-1.0\n", False),
        (None, False),
        (1, False),
        (b"CC0-1.0", False),
    ],
)
def test_a_license_id_follows_its_grammar(value: object, valid: bool) -> None:  # noqa: FBT001 - the expected outcome
    """SPDX identifiers and LicenseRef- identifiers, up to 128 characters."""
    assert is_license_id(value) is valid
