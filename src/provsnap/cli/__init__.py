# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The command-line tool, `provsnap`, the one part of provsnap that imports typer.

ADR 0012 builds the tool on typer and keeps typer inside this package, so
that a change of framework touches nothing else; a contract test runs each
command in a child process and checks its exit status and its JSON. The
modules:

- `app`: the typer application, its commands' one place of registration,
  and `main`, the entry point of the `provsnap` command and of
  `python -m provsnap`.
- `output`: the one printer, which escapes every string it writes, and the
  output of one command, as text or as one JSON object, with its notices.
- `failures`: what the tool reports of the one error a command raised, the
  code of every member of the group in its cause among it, and the exit
  status it gives (ADR 0013, ADR 0070).

The tool is no part of the Python API: `main` is exported for the console
script alone.
"""

from provsnap.cli.app import main

__all__ = ["main"]
