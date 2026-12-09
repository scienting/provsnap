# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The pytest plugin that confines every test session in this repository.

`pytest.toml` loads it with `-p _guards.plugin` in `addopts`, so it
applies to every pytest run in the repository. That includes the doctests
collected from `src/`, which never load `tests/conftest.py`.

- When the session is configured, it installs this process's network guard
  (see `_guards.network`), so collection and fixtures of every scope run
  guarded, and removes it when the session ends.
- It points the session's proxy variables at a dead proxy on loopback, so a
  child process whose HTTP client honors them reaches nothing.
- It writes a `sitecustomize.py` under the session's temporary directory
  and prepends that directory to `PYTHONPATH`, so every child Python process
  installs the same guard at startup.
- Before and after every test, it fails the test if something replaced a
  guarded entry point.
- It collects `tests/live/` only when `PROVSNAP_LIVE=1`, and never together
  with `PROVSNAP_CHECK=1` (see `_guards.gate`).
- It prints the interpreter's hash seed in pytest's header, and again at the
  end of a session in which a test failed or erred, next to the failures and
  even with `-q`.
- It stops a run with `PROVSNAP_CHECK=1` whose seed is not recorded (see
  `_guards.gate` and `_guards.hash_seed`).

For each live test, the guard is suspended and the proxy variables and
`PYTHONPATH` are restored to what they were before the session. The global
opener of urllib is dropped before and after the test, because it caches the
proxies it saw when first used; other clients built before the test keep
theirs, so a live test builds its HTTP clients itself. The
suspension lasts from the test's function-scoped setup to its teardown, so it
covers function-scoped fixtures only. Module-, class-, package-, and
session-scoped fixtures are set up outside that window and run guarded, so a
live suite does its network access in the test or a function-scoped fixture.
"""

import importlib.util
import os
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from _guards import gate
from _guards.network import (
    NO_PROXY_VARIABLES,
    PROXY_VARIABLES,
    child_environment,
    process_guard,
    write_sitecustomize,
)

LIVE_DIR = Path("tests", "live")
"""The live suite, relative to the root directory of the session."""

CROISSANT_DIR = Path("tests", "croissant")
"""The optional `mlcroissant` validation suite, relative to the session root."""

_GUARDS_PARENT = Path(__file__).resolve().parents[1]
_CHILD_VARIABLES = (*PROXY_VARIABLES, *NO_PROXY_VARIABLES, "PYTHONPATH")


class _Session:
    """What the plugin changed when the session started, to undo at the end."""

    def __init__(self) -> None:
        """Start with nothing changed."""
        self.installed_guard = False
        self.environment: dict[str, str | None] = {}


_SESSION = _Session()


def _live_dir(config: pytest.Config) -> Path:
    return config.rootpath / LIVE_DIR


def _croissant_dir(config: pytest.Config) -> Path:
    return config.rootpath / CROISSANT_DIR


def _has_mlcroissant() -> bool:
    return importlib.util.find_spec("mlcroissant") is not None


def _runs_live(config: pytest.Config, path: Path) -> bool:
    """Whether a path is in `tests/live/` and the live suite is enabled."""
    return gate.within_directory(path, _live_dir(config)) and (
        gate.live_suite_enabled(os.environ)
    )


def _ignores_environment() -> bool:
    return bool(sys.flags.ignore_environment)


def pytest_configure() -> None:
    """Check the gate's flags, install the guard, and confine child processes."""
    gate.live_suite_enabled(os.environ)
    gate.check_hash_seed(os.environ, ignores_environment=_ignores_environment())
    guard = process_guard()
    # A child pytest session started by a test inherits a guard that its
    # `sitecustomize.py` already installed, and reuses it.
    if not guard.installed:
        guard.install()
        _SESSION.installed_guard = True
    _SESSION.environment = {name: os.environ.get(name) for name in _CHILD_VARIABLES}
    os.environ.update(child_environment())


def pytest_unconfigure() -> None:
    """Restore the environment, and remove the guard if this session added it."""
    for name, value in _SESSION.environment.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    _SESSION.environment = {}
    if _SESSION.installed_guard:
        process_guard().uninstall()
        _SESSION.installed_guard = False


def pytest_report_header() -> str:
    """Print the session's hash seed, with which a failure can be repeated.

    Returns:
        The line for pytest's header.
    """
    return gate.hash_seed_header(os.environ, ignores_environment=_ignores_environment())


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Print the hash seed again after a test fails or errs, next to the failures.

    Unlike the header, the summary is printed with `-q` too.

    Args:
        terminalreporter: The terminal reporter, which writes the summary.
    """
    stats = terminalreporter.stats
    if stats.get("failed", []) or stats.get("error", []):
        terminalreporter.line(
            gate.hash_seed_header(
                os.environ, ignores_environment=_ignores_environment()
            )
        )


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip `tests/live/` while it is found by searching directories.

    Args:
        collection_path: The file or directory that pytest is about to collect.
        config: The session's configuration.

    Returns:
        `True` to ignore a path in a disabled live suite, or `None` to
        leave the decision to pytest.
    """
    if gate.within_directory(collection_path, _live_dir(config)) and not (
        _runs_live(config, collection_path)
    ):
        return True
    if (
        gate.within_directory(collection_path, _croissant_dir(config))
        and not _has_mlcroissant()
    ):
        return True
    return None


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Deselect live tests that were named on the command line while disabled.

    A path given as an argument is collected by pytest even if
    `pytest_ignore_collect` would ignore it, so this hook removes such tests
    before they run.

    Args:
        config: The session's configuration.
        items: The collected tests, which this hook may shorten.
    """
    disabled = [
        item
        for item in items
        if gate.within_directory(item.path, _live_dir(config))
        and not _runs_live(config, item.path)
    ]
    if disabled:
        config.hook.pytest_deselected(items=disabled)
        items[:] = [item for item in items if item not in disabled]


@pytest.fixture(scope="session", autouse=True)
def _child_network_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Make every child Python process install the network guard.

    Args:
        tmp_path_factory: The session's temporary directories.

    Yields:
        Nothing; `PYTHONPATH` leads with the `sitecustomize.py` directory
        until the session ends.
    """
    directory = tmp_path_factory.mktemp("child-network-guard")
    write_sitecustomize(directory, _GUARDS_PARENT)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PYTHONPATH", str(directory), prepend=os.pathsep)
        yield


def _fail_if_displaced() -> None:
    displaced = process_guard().displaced()
    if displaced:
        pytest.fail(f"the network guard is not in place: {', '.join(displaced)}")


@pytest.fixture(autouse=True)
def _network_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep the guard in force around each test, except in the live suite.

    Args:
        request: The requesting test's context, which gives its file.

    Yields:
        Nothing; the test runs with the guard in force or, in an enabled
        `tests/live/`, suspended and with the session's own environment.
    """
    _fail_if_displaced()
    if _runs_live(request.config, request.path):
        with process_guard().suspended(), pytest.MonkeyPatch.context() as patch:
            for name, value in _SESSION.environment.items():
                if value is None:
                    patch.delenv(name, raising=False)
                else:
                    patch.setenv(name, value)
            urllib.request.install_opener(None)
            try:
                yield
            finally:
                urllib.request.install_opener(None)
    else:
        yield
    _fail_if_displaced()
