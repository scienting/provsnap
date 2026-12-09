# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the anyio argument guard in `tests/_guards/anyio_arguments.py`.

Each test writes one synthetic module into `tmp_path` and runs the guard.
"""

from pathlib import Path

import pytest

from _guards.anyio_arguments import RULE, find_anyio_argument_violations
from _guards.synthetic import write_tree


def _lines(tmp_path: Path, source: str) -> list[int | None]:
    write_tree(tmp_path, {"src/provsnap/_engine/tasks.py": source})
    violations = find_anyio_argument_violations(tmp_path)
    assert all(violation.rule == RULE for violation in violations)
    return [violation.line for violation in violations]


@pytest.mark.parametrize(
    "call",
    [
        "tg.start_soon(worker, 1)",
        "await tg.start(serve, port)",
        "tg.start_soon(worker, *jobs)",
        "tg.start_soon(*callable_and_args)",
        "await anyio.to_thread.run_sync(write, path, data)",
        "await to_thread.run_sync(write, path)",
        "anyio.from_thread.run(fetch, url)",
        "from_thread.run_sync(record, event)",
        "anyio.run(main, recipe)",
        "aio.run(main, recipe)",
        "run(main, recipe)",
        "portal.call(fetch, url)",
        "portal.start_task_soon(fetch, url)",
        "await anyio.to_process.run_sync(digest, path)",
    ],
)
def test_forwarding_positional_arguments_fails(tmp_path: Path, call: str) -> None:
    """Every guarded API fails when given arguments to forward."""
    source = f"""\
        import anyio
        import anyio as aio
        from anyio import from_thread, run, to_thread


        async def go():
            {call}
        """
    assert _lines(tmp_path, source) == [7]


@pytest.mark.parametrize(
    "call",
    [
        "tg.start_soon(lambda: worker(1))",
        "tg.start_soon(worker)",
        "tg.start_soon(worker, name='worker 1')",
        "tg.start_soon(functools.partial(worker, 1))",
        "await anyio.to_thread.run_sync(lambda: write(path, data))",
        "anyio.run(main, backend='asyncio')",
        "subprocess.run(['true'], check=True)",
        "asyncio.run(main())",
        "loop.run(main, recipe)",
        "match.start(1)",
    ],
)
def test_a_zero_argument_callable_passes(tmp_path: Path, call: str) -> None:
    """A lambda, a partial, keywords, and unrelated APIs are allowed."""
    source = f"""\
        import anyio
        import functools


        async def go():
            {call}
        """
    assert _lines(tmp_path, source) == []


def test_a_violation_names_the_file_the_line_and_the_rule(tmp_path: Path) -> None:
    """The message gives `path:line: rule:` and the fix."""
    source = "async def go(tg):\n    tg.start_soon(w, 1)\n"
    write_tree(tmp_path, {"src/provsnap/_engine/tasks.py": source})
    assert [str(v) for v in find_anyio_argument_violations(tmp_path)] == [
        (
            "src/provsnap/_engine/tasks.py:2: anyio-positional-args: start_soon()"
            " is passed 2 positional arguments; ty does not check arguments that"
            " anyio forwards, so pass one zero-argument callable, such as a"
            " lambda that makes the call"
        )
    ]


def test_the_rule_applies_to_the_whole_package(tmp_path: Path) -> None:
    """The core, the engine, and the package root are all checked."""
    write_tree(
        tmp_path,
        {
            "src/provsnap/__init__.py": "anyio.run(main, 1)\n",
            "src/provsnap/_core/x.py": "tg.start_soon(f, 1)\n",
            "src/provsnap/_net/y.py": "portal.call(f, 1)\n",
        },
    )
    assert [str(v.path) for v in find_anyio_argument_violations(tmp_path)] == [
        "src/provsnap/__init__.py",
        "src/provsnap/_core/x.py",
        "src/provsnap/_net/y.py",
    ]
