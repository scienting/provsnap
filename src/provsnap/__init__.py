# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Rebuild, verify, and cite the exact datasets behind your scientific results.

The package exports:

- `lock(recipe, *, output=None, max_requests=None, max_bytes=None)`, which
  locks a recipe and returns a `LockResult`;
- `verify(lock, *, expect_id=None)`, which verifies a lock against the local
  store and returns a `VerifyReport`, or raises an error that carries the
  report as its `report` attribute;
- `licenses(lock)`, which inspects a lockfile's `licensing` section without
  opening a store and returns a `LicenseReport`;
- `read_table(lock, record_set, *, store=None, verify=True)`, which reads a
  record set named in a lock back from the local store as a `pyarrow.Table`,
  verifying every row hash and Merkle root by default;
- `bundle(lock, output, *, allow_noncommercial=False, require_complete=False,
  include_blobs=True)`, which packs a verified snapshot into a portable `.zip`
  bundle applying the license export gate;
- `sync(lock, *, from_bundle=None, expect_id=None, allow_partial=False)`,
  which stages, verifies, and admits a snapshot from a bundle, verifies the
  local store, or rebuilds missing source record sets from upstream;
- `diff(lock_a, lock_b, *, records=False)`, which compares two locks by digest
  and optionally by verified record index;
- `derive(parent_lock, *, transform, output, record_set=None, params=None)`,
  which applies a deterministic built-in derivation and writes a derived lock;
- `export(lock, output_dir, *, fmt="parquet", allow_noncommercial=False,
  croissant=True, paper_kit=False)`, which writes license-gated Parquet or CSV
  files alongside `ATTRIBUTION.md`, Croissant 1.1 `croissant.json`, and
  optionally a publication kit (`references.bib` and `data_availability.md`);
- `LockResult`, `VerifyReport`, `LicenseReport`, `BundleResult`, `SyncResult`,
  `DiffReport`, `ExportResult`, and `ProvsnapError`, the root of every error
  that provsnap raises;
- `__version__`, the installed distribution's version.

`lock`, `verify`, `licenses`, `read_table`, `bundle`, `sync`, `diff`, `derive`,
and `export` wait for their result, and `provsnap.aio` holds their coroutine
forms (ADR 0011, ADR 0094, ADR 0098, ADR 0100).
Each reads its settings from the environment at the call, prints nothing, and
raises one error, never a group.

Every name but `__version__` is loaded on first use (PEP 562), so that
importing provsnap loads no engine, no pyarrow, and no plugin.

Examples:
    >>> import provsnap
    >>> isinstance(provsnap.__version__, str)
    True
"""

import typing
from importlib import import_module as _import_module
from importlib.metadata import version as _version

if typing.TYPE_CHECKING:
    from provsnap._core.errors import ProvsnapError
    from provsnap._engine.api import (
        BundleResult,
        DiffReport,
        ExportResult,
        LicenseReport,
        LockResult,
        SyncResult,
        VerifyReport,
        bundle,
        derive,
        diff,
        export,
        licenses,
        lock,
        read_table,
        sync,
        verify,
    )

__all__ = [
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

__version__ = _version("provsnap")
"""The installed distribution's version, read from its metadata."""


def __getattr__(name: str) -> object:
    """Load a public name on first use (PEP 562).

    Args:
        name: The attribute's name.

    Returns:
        The public object of that name, which the module then keeps.

    Raises:
        AttributeError: If the module exports no such name.
    """
    if name == "ProvsnapError":
        value = _import_module("provsnap._core.errors").ProvsnapError
    elif name in {
        "BundleResult",
        "DiffReport",
        "ExportResult",
        "LicenseReport",
        "LockResult",
        "SyncResult",
        "VerifyReport",
        "bundle",
        "derive",
        "diff",
        "export",
        "licenses",
        "lock",
        "read_table",
        "sync",
        "verify",
    }:
        value = getattr(_import_module("provsnap._engine.api"), name)
    else:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the module's names, the ones loaded on first use included.

    Returns:
        The names, sorted.
    """
    return sorted({*globals(), *__all__})
