# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Synthetic trees and pytest projects for the guards' self-tests."""

import json
import os
import shutil
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Mapping
from pathlib import Path

from _guards.syntax import REPOSITORY


def write_tree(root: Path, files: Mapping[str, str | bytes]) -> Path:
    """Write files below a root directory, creating parent directories.

    Args:
        root: The root of the synthetic tree, usually `tmp_path`.
        files: Each file's POSIX path relative to `root`, mapped to its
            content. Text is dedented first, so it can be written indented in
            a test; bytes are written as they are.

    Returns:
        `root`, for chaining.
    """
    for relative, content in files.items():
        path = root.joinpath(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(textwrap.dedent(content), encoding="utf-8")
    return root


def write_pytest_project(
    root: Path, files: Mapping[str, str | bytes], *, conftest: bool = True
) -> Path:
    """Write a project that pytest runs with this repository's configuration.

    The project's `pytest.toml` copies the repository's pytest options,
    so it loads the same plugin and turns warnings into errors the same way,
    with `pythonpath` pointing at this repository's `tests/` so that
    `_guards` imports.

    Args:
        root: The project's root, usually `tmp_path`.
        files: The project's own files, as for `write_tree`.
        conftest: Whether to copy this repository's `tests/conftest.py`
            into the project's `tests/`.

    Returns:
        `root`, for chaining.
    """
    config = tomllib.loads((REPOSITORY / "pytest.toml").read_text("utf-8"))
    options = dict(config["pytest"])
    options["pythonpath"] = [str(REPOSITORY / "tests")]
    # JSON's strings, booleans, and arrays of strings are valid TOML values.
    lines = [f"{key} = {json.dumps(value)}" for key, value in options.items()]
    table = "\n".join(["[pytest]", *lines, ""])
    write_tree(root, {"pytest.toml": table})
    if conftest:
        (root / "tests").mkdir(exist_ok=True)
        shutil.copyfile(
            REPOSITORY / "tests" / "conftest.py", root / "tests" / "conftest.py"
        )
    return write_tree(root, files)


def run_pytest(
    root: Path,
    *args: str,
    environment: Mapping[str, str | None] | None = None,
    isolated: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run pytest in a child process, with this interpreter.

    Args:
        root: The working directory, which also fixes pytest's root directory.
        *args: The command-line arguments for pytest.
        environment: Variables to set, or to unset when mapped to `None`,
            on top of this process's environment.
        isolated: Whether to start the interpreter with `-I`, which ignores
            `PYTHONPATH` and so the session's `sitecustomize.py`.

    Returns:
        The finished process, with its output captured as text.
    """
    env = dict(os.environ)
    for name, value in (environment or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    flags = ["-I"] if isolated else []
    command = [sys.executable, *flags, "-m", "pytest", "-p", "no:cacheprovider", *args]
    # The command is this interpreter running pytest on files the test wrote;
    # nothing in it comes from outside the test.
    return subprocess.run(  # noqa: S603 - see the comment above
        command,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
