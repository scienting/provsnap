# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the store's errors, `provsnap._store.errors`.

The test over every code, in `tests/unit/net/test_errors.py`, walks every
error class of provsnap and checks that each code is distinct and each class
has its family's exit code; this file pins the store's eight.
"""

import pytest

from provsnap._core import errors as core
from provsnap._core.errors import Origin, ProvsnapError, exit_code
from provsnap._store import errors
from provsnap._store.errors import STORE_ERRORS

STORE: dict[type[ProvsnapError], tuple[str, type[ProvsnapError], int]] = {
    errors.BlobMismatchError: ("store.blob_mismatch", core.IntegrityError, 4),
    errors.TableUnreadableError: ("store.table_unreadable", core.IntegrityError, 4),
    errors.ManifestMismatchError: (
        "store.manifest_mismatch",
        core.IntegrityError,
        4,
    ),
    errors.StoreUnusableError: ("store.unusable", core.StoreError, 7),
    errors.NoSpaceError: ("store.no_space", core.StoreError, 7),
    errors.StoreLockedError: ("store.locked", core.StoreError, 7),
    errors.IoFailedError: ("store.io_failed", core.StoreError, 7),
    errors.CatalogUnusableError: ("store.catalog_unusable", core.StoreError, 7),
}
"""The eight errors of the store, each with its code, its family, and its exit
code."""


def test_the_store_errors_are_the_eight_approved() -> None:
    """`STORE_ERRORS` holds each of the eight by its code, and the module no other."""
    assert {code: error for error, (code, _, _) in STORE.items()} == STORE_ERRORS
    defined = {
        value
        for value in vars(errors).values()
        if isinstance(value, type)
        and issubclass(value, ProvsnapError)
        and value.__module__ == errors.__name__
    }
    assert defined == STORE.keys()
    assert len(STORE_ERRORS) == 8


@pytest.mark.parametrize(("error", "expected"), STORE.items())
def test_each_store_error_has_its_code_family_and_exit_code(
    error: type[ProvsnapError], expected: tuple[str, type[ProvsnapError], int]
) -> None:
    """The code and family of each, as approved; the family fixes the exit code."""
    code, family, exit_status = expected
    assert error.code == code
    assert error.__mro__[1] is family
    assert error.exit_code == exit_status
    assert "exit_code" not in vars(error)


@pytest.mark.parametrize("error", STORE)
@pytest.mark.parametrize("origin", Origin)
def test_a_store_error_keeps_its_exit_code_with_every_origin(
    error: type[ProvsnapError], origin: Origin
) -> None:
    """No error of the store is a condition of the lock specification."""
    assert exit_code(error("x"), origin) == error.exit_code


@pytest.mark.parametrize("error", STORE)
def test_a_store_error_holds_its_message(error: type[ProvsnapError]) -> None:
    """The message is the one given, and the error is caught by its family."""
    raised = error("the store's tmp cannot be written (EIO)")
    assert str(raised) == "the store's tmp cannot be written (EIO)"
    assert raised.args == ("the store's tmp cannot be written (EIO)",)
    family = STORE[error][1]
    with pytest.raises(family):
        raise raised
