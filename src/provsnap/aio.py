# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Coroutine forms of the public API operations.

Follows ADR 0011, ADR 0094, ADR 0098, and ADR 0100. Each takes the parameters
of its synchronous form and runs in the caller's event loop, on asyncio or on
trio. Each reads its settings from the environment at the call, prints nothing,
and raises one error, never a group.

All nine are loaded on first use (PEP 562), so that importing this module
loads no engine, no pyarrow, and no plugin.
"""

import typing
from importlib import import_module as _import_module

if typing.TYPE_CHECKING:
    from provsnap._engine.api import bundle_async as bundle
    from provsnap._engine.api import derive_async as derive
    from provsnap._engine.api import diff_async as diff
    from provsnap._engine.api import export_async as export
    from provsnap._engine.api import licenses_async as licenses
    from provsnap._engine.api import lock_async as lock
    from provsnap._engine.api import read_table_async as read_table
    from provsnap._engine.api import sync_async as sync
    from provsnap._engine.api import verify_async as verify

__all__ = [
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

_FORMS = {
    "bundle": "bundle_async",
    "derive": "derive_async",
    "diff": "diff_async",
    "export": "export_async",
    "licenses": "licenses_async",
    "lock": "lock_async",
    "read_table": "read_table_async",
    "sync": "sync_async",
    "verify": "verify_async",
}


def __getattr__(name: str) -> object:
    """Load a coroutine function on first use (PEP 562).

    Args:
        name: The attribute's name.

    Returns:
        The coroutine function of that name, which the module then keeps.

    Raises:
        AttributeError: If the module exports no such name.
    """
    form = _FORMS.get(name)
    if form is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(_import_module("provsnap._engine.api"), form)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the module's names, the ones loaded on first use included.

    Returns:
        The names, sorted.
    """
    return sorted({*globals(), *__all__})
