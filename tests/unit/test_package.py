# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the package's public surface and its installed metadata."""

from importlib import resources
from types import ModuleType

import pytest
from packaging.version import Version

import provsnap
import provsnap.aio
from provsnap._core import errors
from provsnap._engine import api

EXPORTS = [
    "BundleResult",
    "DiffReport",
    "ExportResult",
    "LicenseReport",
    "LockResult",
    "ProvsnapError",
    "SyncResult",
    "VerifyReport",
    "__version__",
    "bundle",
    "derive",
    "diff",
    "export",
    "licenses",
    "lock",
    "read_table",
    "sync",
    "verify",
]
"""What the package exports (ADR 0011)."""


def test_version_is_a_real_pep_440_version() -> None:
    """`__version__` parses as PEP 440 and is not the no-git fallback `0.0`."""
    assert Version(provsnap.__version__) != Version("0.0")


def test_the_package_exports_the_api_and_no_other_public_name() -> None:
    """Every public name that is not a submodule is one that it exports.

    A submodule that has been imported, such as `provsnap.cli`, is an
    attribute of the package too, and is no name that the package exports.
    """
    assert provsnap.__all__ == EXPORTS
    for name in EXPORTS:
        getattr(provsnap, name)
    assert [
        name
        for name, value in vars(provsnap).items()
        if not name.startswith("_")
        and not isinstance(value, ModuleType)
        and name not in EXPORTS
    ] == []


def test_each_export_is_the_engine_s_own_object() -> None:
    """The names load the objects of the core and the engine, unchanged."""
    assert provsnap.ProvsnapError is errors.ProvsnapError
    assert provsnap.bundle is api.bundle
    assert provsnap.derive is api.derive
    assert provsnap.diff is api.diff
    assert provsnap.export is api.export
    assert provsnap.licenses is api.licenses
    assert provsnap.lock is api.lock
    assert provsnap.read_table is api.read_table
    assert provsnap.sync is api.sync
    assert provsnap.verify is api.verify
    assert provsnap.BundleResult is api.BundleResult
    assert provsnap.DiffReport is api.DiffReport
    assert provsnap.ExportResult is api.ExportResult
    assert provsnap.LicenseReport is api.LicenseReport
    assert provsnap.LockResult is api.LockResult
    assert provsnap.SyncResult is api.SyncResult
    assert provsnap.VerifyReport is api.VerifyReport
    assert provsnap.aio.bundle is api.bundle_async
    assert provsnap.aio.derive is api.derive_async
    assert provsnap.aio.diff is api.diff_async
    assert provsnap.aio.export is api.export_async
    assert provsnap.aio.licenses is api.licenses_async
    assert provsnap.aio.lock is api.lock_async
    assert provsnap.aio.read_table is api.read_table_async
    assert provsnap.aio.sync is api.sync_async
    assert provsnap.aio.verify is api.verify_async


@pytest.mark.parametrize("module", [provsnap, provsnap.aio], ids=["provsnap", "aio"])
def test_an_unknown_name_is_an_attribute_error(module: ModuleType) -> None:
    """The lazy loading knows its names, and no other."""
    with pytest.raises(AttributeError) as caught:
        _ = module.nosuch
    assert str(caught.value) == f"module {module.__name__!r} has no attribute 'nosuch'"


@pytest.mark.parametrize("module", [provsnap, provsnap.aio], ids=["provsnap", "aio"])
def test_dir_lists_every_export(module: ModuleType) -> None:
    """Including the names that are loaded on first use."""
    assert set(module.__all__) <= set(dir(module))
    assert dir(module) == sorted(dir(module))


def test_type_marker_is_in_the_package() -> None:
    """The PEP 561 marker sits in the package directory.

    The editable install resolves to the source tree, so this does not show
    that the marker ships. The smoke install checks the built artifacts.
    """
    assert resources.files("provsnap").joinpath("py.typed").is_file()
