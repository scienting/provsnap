# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The anyio argument guard: no positional arguments forwarded through `*args`.

The task and thread APIs of anyio take a callable plus `*args` to call it
with, and `ty` does not check those forwarded arguments against the signature
of the callable. So provsnap never forwards them: it passes one zero-argument
callable, such as a lambda or a local function whose body makes the call,
which `ty` does check. A `functools.partial` also passes, because `ty` checks
a partial's arguments itself.

Both facts were probed with `ty` 0.0.112, the pinned version, on this snippet:

    def work(n: int) -> int: ...
    async def awork(n: int) -> None: ...

    functools.partial(work, "wrong")                   # ty: invalid-argument-type
    tg.start_soon(functools.partial(awork, "wrong"))  # ty: invalid-argument-type
    tg.start_soon(lambda: awork("wrong"))             # ty: invalid-argument-type
    tg.start_soon(awork, "wrong")                     # ty: no diagnostic
    await anyio.to_thread.run_sync(work, "wrong")     # ty: no diagnostic

Repeat the probe when `ty` is upgraded: if `ty` starts checking forwarded
arguments, this rule can be relaxed, and if it stops checking partials, they
must be banned too.

Rule `anyio-positional-args`, checked over every file in `src/provsnap/`:
no call passes more than one positional argument, or any starred positional
argument, to

- A method named `start_soon` or `start` (`TaskGroup`), `run_sync`
  (`to_thread`, `from_thread`, `to_process`, `to_interpreter`), or
  `call`, `call_async`, `start_task_soon`, or `start_task`
  (`BlockingPortal`, which forwards `*args` the same way); or
- The functions `anyio.run` and `anyio.from_thread.run`, under any name
  that the file imports them as.

Keyword arguments, such as `name=` or `backend=`, are allowed.

Limits: methods are matched by name alone, because the guard does not know a
receiver's type. Any `.start(a, b)` call fails, whatever `start` belongs
to. That errs toward a false positive, which a lambda fixes. A method stored
under another name before it is called, such as `spawn = tg.start_soon`, is
not seen. The forwarding APIs of asyncio itself, such as
`loop.run_in_executor`, `loop.call_soon`, `loop.call_later`, and
`loop.call_soon_threadsafe`, are not checked: provsnap drives its concurrency
through anyio, and the layering guard keeps asyncio out of the pure core.
"""

import ast
from pathlib import Path

from _guards.syntax import (
    Violation,
    import_aliases,
    load_sources,
    qualified_names,
    sort_violations,
)

METHODS = frozenset(
    {
        "call",
        "call_async",
        "run_sync",
        "start",
        "start_soon",
        "start_task",
        "start_task_soon",
    }
)
"""Method names whose calls are checked whatever the receiver."""

FUNCTIONS = frozenset(
    {
        "anyio.from_thread.run",
        "anyio.from_thread.run_sync",
        "anyio.run",
        "anyio.to_interpreter.run_sync",
        "anyio.to_process.run_sync",
        "anyio.to_thread.run_sync",
    }
)
"""Fully qualified functions whose calls are checked under any alias."""

# Catches `from_thread.run` under a name the file did not import from anyio. Every
# `run_sync` is already caught by its method name.
_SUFFIX = "from_thread.run"

RULE = "anyio-positional-args"


def find_anyio_argument_violations(root: Path) -> list[Violation]:
    """Check the anyio argument rule over `src/provsnap/`.

    Args:
        root: The repository root, or the root of a synthetic tree.

    Returns:
        Every violation, sorted by file and line; empty if the tree complies.
    """
    violations: list[Violation] = []
    for source in load_sources(root):
        aliases = import_aliases(source)
        for node in ast.walk(source.tree):
            if not isinstance(node, ast.Call) or not _forwards_arguments(node):
                continue
            api = _anyio_api(node.func, aliases)
            if api is not None:
                violations.append(source.violation(node, RULE, _message(api, node)))
    return sort_violations(violations)


def _forwards_arguments(call: ast.Call) -> bool:
    return len(call.args) > 1 or any(isinstance(arg, ast.Starred) for arg in call.args)


def _anyio_api(func: ast.expr, aliases: dict[str, frozenset[str]]) -> str | None:
    if isinstance(func, ast.Attribute) and func.attr in METHODS:
        return func.attr
    for name in sorted(qualified_names(func, aliases)):
        if name in FUNCTIONS or name == _SUFFIX or name.endswith(f".{_SUFFIX}"):
            return name
    return None


def _message(api: str, call: ast.Call) -> str:
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        passed = "a starred positional argument"
    else:
        passed = f"{len(call.args)} positional arguments"
    return (
        f"{api}() is passed {passed}; ty does not check arguments that anyio"
        " forwards, so pass one zero-argument callable, such as a lambda that"
        " makes the call"
    )
