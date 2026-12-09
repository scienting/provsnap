# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Run a command, such as pytest, with a hash seed that is chosen and recorded.

Python seeds the hashes of `str` and `bytes` at random in each process
unless `PYTHONHASHSEED` is set, so any order that follows those hashes, such
as the iteration order of a set of strings, can change from one run to the
next (ADR 0029). A process can neither read nor change its own seed once it
has started. So every pixi task that runs the tests starts pytest, or
`mutmut`, which runs pytest itself, through this launcher:

    python -I tests/_guards/hash_seed.py pytest [ARGUMENT ...]

The launcher keeps the caller's `PYTHONHASHSEED` if one is set, and
otherwise draws a random seed from 0 to 4294967295. It writes the line
`hash seed: PYTHONHASHSEED=<seed> ...` to standard error and then replaces
itself with the command, with that seed exported. So the command, every
process forked from it, and every child process that inherits its
environment hash with that seed, except a child Python started with `-E` or
`-I`, which ignores the variable and draws its own. Each run still draws a
new seed, so the suite goes on checking that no code depends on hash order,
and `PYTHONHASHSEED=<seed> pixi run test` repeats a run's hash order.

The launcher's line reaches the output of every run, even one that hides
pytest's header with `-q` or one whose output `mutmut` swallows.
`_guards.plugin` also prints the seed in pytest's header and after a failing
session.

The launcher replaces its process with `os.execvpe` rather than starting a
child, so the command keeps the process ID, receives signals such as Ctrl-C
directly, and exits with its own status, which nothing has to pass on. That
relies on `exec` as POSIX defines it, which every supported platform has
(ADR 0007); on Windows, which provsnap does not support, the launcher would
exit before the command finished.

The launcher has three exit statuses of its own. It exits with 4, pytest's
status for a usage error, when no command is given or the caller's seed is
not an integer from 0 to 4294967295, `random` included, which would leave
the run unrecorded. As a POSIX shell does, it exits with 127 when the
command is not found and with 126 when it cannot be run, which pytest never
does, so neither reads as failed tests.

It imports only the standard library, and the tasks run it with `-I`, so
neither `PYTHONPATH` nor a file in the working directory can change the code
it runs.
"""

import os
import re
import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import NoReturn

SEED_VARIABLE = "PYTHONHASHSEED"
"""The variable that fixes Python's hash seed when the interpreter starts."""

MAX_SEED = 4_294_967_295
"""The largest seed that Python accepts, `2**32 - 1`."""

USAGE_ERROR = 4
"""The status for a missing command or a refused seed, as pytest's for a usage error."""

NOT_FOUND = 127
"""The status when the command is not found, as a POSIX shell gives."""

CANNOT_RUN = 126
"""The status when the command is found but cannot be run, as a POSIX shell gives."""

_DIGITS = re.compile(r"[0-9]+")

type Execute = Callable[[str, list[str], Mapping[str, str]], NoReturn]
"""Replaces this process with a command, searching `PATH`, like `os.execvpe`."""

type Draw = Callable[[int], int]
"""Draws an integer below its bound, like `secrets.randbelow`."""


class SeedError(ValueError):
    """A hash seed that does not record a run, so the run cannot be repeated."""


def seed_line(seed: str) -> str:
    """Say which seed a run hashes with, and how to repeat it.

    Args:
        seed: The value of `PYTHONHASHSEED`.

    Returns:
        The line that the launcher and pytest's header print.
    """
    return f"hash seed: {SEED_VARIABLE}={seed} (set it to repeat this run's hash order)"


def read_seed(environ: Mapping[str, str]) -> str | None:
    """Read the seed that a caller set.

    Args:
        environ: The environment, such as `os.environ`.

    Returns:
        The value of `PYTHONHASHSEED`, or `None` when it is unset or empty,
        which Python treats as unset too.

    Raises:
        SeedError: If the value is not an integer from 0 to `MAX_SEED` in
            decimal digits. Python itself also accepts `random`, which
            leaves the seed unrecorded, and a leading sign or space.
    """
    value = environ.get(SEED_VARIABLE, "")
    if not value:
        return None
    significant = value.lstrip("0") or "0"
    if (
        _DIGITS.fullmatch(value) is None
        or len(significant) > len(str(MAX_SEED))
        or int(significant) > MAX_SEED
    ):
        msg = f"{SEED_VARIABLE} is {value!r}, not an integer from 0 to {MAX_SEED}"
        raise SeedError(msg)
    return value


def recorded_seed(environ: Mapping[str, str], *, ignores_environment: bool) -> str:
    """Name the seed that this interpreter hashes with, if it was recorded.

    Args:
        environ: The environment the interpreter started with, such as
            `os.environ`.
        ignores_environment: Whether the interpreter ignores `PYTHON*`
            variables, which `sys.flags.ignore_environment` reports after
            `-E` or `-I`.

    Returns:
        The value of `PYTHONHASHSEED`.

    Raises:
        SeedError: If the interpreter drew its seed at random: the variable
            is unset, empty, or `random`, or the interpreter ignores it.
    """
    if ignores_environment:
        msg = f"this interpreter, started with -E or -I, ignores {SEED_VARIABLE}"
        raise SeedError(msg)
    seed = read_seed(environ)
    if seed is None:
        msg = f"{SEED_VARIABLE} is unset"
        raise SeedError(msg)
    return seed


def choose_seed(environ: Mapping[str, str], draw: Draw) -> str:
    """Choose the seed for a run: the caller's, or else a random one.

    Args:
        environ: The caller's environment.
        draw: The source of a random seed, such as `secrets.randbelow`.

    Returns:
        The caller's `PYTHONHASHSEED`, or a seed drawn from 0 to
        `MAX_SEED` when it is unset or empty.

    Raises:
        SeedError: If the caller's seed is not an integer from 0 to
            `MAX_SEED`.
    """
    seed = read_seed(environ)
    return str(draw(MAX_SEED + 1)) if seed is None else seed


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    execute: Execute = os.execvpe,
    draw: Draw = secrets.randbelow,
) -> int:
    """Run a command with a chosen `PYTHONHASHSEED` in its environment.

    The seed's line goes to standard error first, so the run's output holds
    it whatever the command prints.

    Args:
        argv: The command and its arguments; `sys.argv[1:]` when omitted.
        environ: The caller's environment; `os.environ` when omitted.
        execute: Replaces this process with the command.
        draw: The source of a random seed.

    Returns:
        A status of the launcher's own, only when the command does not
        start; once it starts, this process is the command.
    """
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    if not argv:
        sys.stderr.write("hash_seed: usage: hash_seed.py COMMAND [ARGUMENT ...]\n")
        return USAGE_ERROR
    try:
        seed = choose_seed(environ, draw)
    except SeedError as error:
        sys.stderr.write(
            f"hash_seed: {error}; set it to such an integer to repeat a run,"
            " or unset it to draw one at random\n"
        )
        return USAGE_ERROR
    command = list(argv)
    sys.stderr.write(f"{seed_line(seed)}\n")
    # `exec` replaces the process without flushing Python's buffers.
    sys.stderr.flush()
    try:
        execute(command[0], command, {**environ, SEED_VARIABLE: seed})
    # `os.execvpe` raises `NotADirectoryError` when it ends its search of `PATH`
    # on an entry that is a file, and groups it with `FileNotFoundError` itself.
    except (FileNotFoundError, NotADirectoryError) as error:
        sys.stderr.write(f"hash_seed: {command[0]}: {error.strerror}\n")
        return NOT_FOUND
    except OSError as error:
        sys.stderr.write(f"hash_seed: {command[0]}: {error.strerror}\n")
        return CANNOT_RUN


if __name__ == "__main__":
    raise SystemExit(main())
