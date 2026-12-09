# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The public API: what `provsnap`, `provsnap.aio`, and `provsnap.sources` export.

Each list below is the committed surface of one public module (ADR 0011). A
change to a module's `__all__` fails here until the list changes with it, so
no public name is added or removed without a change that shows it.
"""

import importlib
import inspect
import pkgutil
from types import ModuleType

import pytest

import provsnap
import provsnap.aio
import provsnap.sources

SURFACES = {
    "provsnap": [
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
    ],
    "provsnap.aio": [
        "bundle",
        "derive",
        "diff",
        "export",
        "licenses",
        "lock",
        "read_table",
        "sync",
        "verify",
    ],
    "provsnap.sources": [
        "MISSING_REASONS",
        "AdapterContext",
        "BaseAdapter",
        "Ceilings",
        "ColumnRole",
        "ContentEncoding",
        "MissingReason",
        "NormalizedSource",
        "Pin",
        "Plan",
        "PlannedRequest",
        "RecordSetDeclaration",
        "Release",
        "Resolution",
        "ResponseClass",
        "Retrieved",
        "SelectionRule",
        "SourceAdapter",
    ],
}
"""Each public module's exported names, in the order of its `__all__`."""

MODULES: dict[str, ModuleType] = {
    "provsnap": provsnap,
    "provsnap.aio": provsnap.aio,
    "provsnap.sources": provsnap.sources,
}


@pytest.mark.parametrize("name", SURFACES)
def test_a_public_module_exports_its_committed_names(name: str) -> None:
    """`__all__` is the committed list, and each name resolves."""
    module = MODULES[name]
    assert module.__all__ == SURFACES[name]
    for exported in module.__all__:
        assert getattr(module, exported) is not None
    assert set(module.__all__) <= set(dir(module))


def test_the_async_forms_are_coroutine_functions_with_the_sync_parameters() -> None:
    """Each takes what its synchronous form takes."""
    for name in provsnap.aio.__all__:
        awaited = getattr(provsnap.aio, name)
        waited = getattr(provsnap, name)
        assert inspect.iscoroutinefunction(awaited)
        assert not inspect.iscoroutinefunction(waited)
        assert inspect.signature(awaited) == inspect.signature(waited)


MIXINS = frozenset({"provsnap._net.errors.NetworkError"})
"""Second base classes, never raised alone: each subclass has a family too."""


def _errors() -> dict[str, type[BaseException]]:
    # Every exception class that a module of provsnap defines, by its full
    # name, but those whose names begin with an underscore: signals inside
    # one module, which never leave it.
    found: dict[str, type[BaseException]] = {}
    for info in pkgutil.walk_packages(provsnap.__path__, "provsnap."):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and issubclass(value, BaseException)
                and value.__module__ == module.__name__
                and not value.__name__.startswith("_")
            ):
                found[f"{value.__module__}.{value.__qualname__}"] = value
    return found


def _subclasses(cls: type) -> set[type]:
    direct = set(cls.__subclasses__())
    return direct.union(*(_subclasses(sub) for sub in direct))


def test_every_public_error_derives_from_the_exported_root() -> None:
    """A caller catches every error of provsnap by one class."""
    root = provsnap.ProvsnapError
    assert issubclass(root, Exception)
    assert root.__module__ == "provsnap._core.errors"
    errors = _errors()
    # The walk reaches the error modules of the core, the network, and the
    # store.
    assert errors.keys() >= {
        "provsnap._core.errors.VerifyAbsentError",
        "provsnap._net.errors.SettingUnusableError",
        "provsnap._store.errors.NoSpaceError",
        *MIXINS,
    }
    for name, cls in errors.items():
        if name in MIXINS:
            assert _subclasses(cls)
            assert all(issubclass(sub, root) for sub in _subclasses(cls)), name
        else:
            assert issubclass(cls, root), name
