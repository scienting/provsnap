# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""What the local gate requires of a test session.

The pixi tasks through which `pixi run check` runs pytest, `test`, `cov`,
and `doctest`, set `PROVSNAP_CHECK=1`. Under that flag:

- Hypothesis must run the derandomized `check` profile, so that a failing
  gate fails the same way on the next run, and every Hypothesis test's own
  settings must still derandomize and use no example database.
- The live suite in `tests/live/` must not run, so that the gate never
  depends on the network or on upstream data.
- No test may be skipped, unless its reason is in `ALLOWED_SKIPS`, so that a
  passing gate means every test ran.
- The interpreter must hash with a seed that was set before it started, so
  that the seed is known and a failure can be repeated with it.
  `PYTHONHASHSEED` must be an integer from 0 to 4294967295, and the
  interpreter must not ignore it, as `-E` and `-I` make it do. Every pixi
  task that runs the tests starts pytest through `_guards.hash_seed`, which
  prints the seed and draws a new one for each run unless the caller set one.
  `_guards.plugin` applies this rule, so it covers doctests too.

The live suite runs only when `PROVSNAP_LIVE=1` is set. Each flag accepts
`1` for on and `0` or an unset variable for off. Any other value is an
error, so a mistyped value cannot switch a check off unnoticed.

A misconfigured session raises `pytest.UsageError`, which stops the run
before any test with pytest's usage-error status. A test with the wrong
settings fails, and unexpected skips fail the session when it ends.

Limits: a test's Hypothesis settings are read from the attribute that
`@given` stores on the test function, which is not public API, and a
stateful test written as a `RuleBasedStateMachine` is not checked. The hash
seed rule binds the pytest process: a child Python that a test starts with
`-E` or `-I` ignores the exported seed and draws its own, which nothing
records.
"""

from collections.abc import Mapping
from pathlib import Path

import pytest
from hypothesis import is_hypothesis_test

from _guards import hash_seed

CHECK_FLAG = "PROVSNAP_CHECK"
"""Set to `1` by the pixi tasks that the local gate runs, which marks a gate run."""

LIVE_FLAG = "PROVSNAP_LIVE"
"""Set to `1` to run the live suite in `tests/live/`."""

PROFILE_VARIABLE = "PROVSNAP_HYPOTHESIS_PROFILE"
"""Names the Hypothesis profile to load."""

GATE_PROFILE = "check"
"""The Hypothesis profile that the gate requires."""

NO_IPV6_LOOPBACK = "this machine has no IPv6 loopback address (::1)"
"""Why a test that needs `::1` skips on a machine without it."""

ALLOWED_SKIPS: dict[str, str] = {
    # Each key is a skip reason exactly as pytest reports it. Keep one comment per
    # entry saying what still covers the skipped behavior.
    #
    # Some machines and containers run without IPv6. The IPv4 variants of the
    # same tests still run there, and tests that need no IPv6 socket still check
    # the guard's IPv6 rules.
    NO_IPV6_LOOPBACK: "the IPv4 variants and the address checks still run",
}
"""The only skip reasons that a gate run accepts."""


def read_flag(environ: Mapping[str, str], name: str) -> bool:
    """Read an on-or-off flag from the environment.

    Args:
        environ: The environment, such as `os.environ`.
        name: The variable's name.

    Returns:
        `True` for `1`; `False` for `0` or an unset or empty variable.

    Raises:
        pytest.UsageError: For any other value.
    """
    value = environ.get(name, "")
    if value in {"", "0"}:
        return False
    if value == "1":
        return True
    msg = f"{name} must be 1, 0, or unset, not {value!r}"
    raise pytest.UsageError(msg)


def check_hypothesis_profile(
    environ: Mapping[str, str], profile: str, *, derandomize: bool
) -> None:
    """Require the derandomized gate profile when the gate is running.

    Args:
        environ: The environment, such as `os.environ`.
        profile: The name of the active Hypothesis profile.
        derandomize: Whether the active settings derandomize.

    Raises:
        pytest.UsageError: If `PROVSNAP_CHECK=1` and the profile is
            not `check` or does not derandomize.
    """
    if not read_flag(environ, CHECK_FLAG):
        return
    if profile != GATE_PROFILE or not derandomize:
        msg = (
            f"{CHECK_FLAG}=1 requires the derandomized Hypothesis profile"
            f" {GATE_PROFILE!r}, but the active profile is {profile!r} with"
            f" derandomize={derandomize}; unset {PROFILE_VARIABLE} or set it"
            f" to {GATE_PROFILE!r}"
        )
        raise pytest.UsageError(msg)


def check_hash_seed(environ: Mapping[str, str], *, ignores_environment: bool) -> None:
    """Require a recorded hash seed when the gate is running.

    Args:
        environ: The environment the interpreter started with, such as
            `os.environ`.
        ignores_environment: Whether the interpreter ignores `PYTHON*`
            variables, as `sys.flags.ignore_environment` reports.

    Raises:
        pytest.UsageError: If `PROVSNAP_CHECK=1` and the interpreter drew
            its hash seed at random, so that the seed is not known.
    """
    if not read_flag(environ, CHECK_FLAG):
        return
    try:
        hash_seed.recorded_seed(environ, ignores_environment=ignores_environment)
    except hash_seed.SeedError as error:
        msg = (
            f"{CHECK_FLAG}=1 requires a hash seed that is set before Python"
            f" starts, so that it is recorded, but {error}; run the tests"
            " through a pixi test task, such as `pixi run test`, which draws a"
            f" seed, or set {hash_seed.SEED_VARIABLE} to an integer from 0 to"
            f" {hash_seed.MAX_SEED}"
        )
        raise pytest.UsageError(msg) from error


def hash_seed_header(environ: Mapping[str, str], *, ignores_environment: bool) -> str:
    """Describe the interpreter's hash seed, for pytest's header.

    Args:
        environ: The environment the interpreter started with, such as
            `os.environ`.
        ignores_environment: Whether the interpreter ignores `PYTHON*`
            variables, as `sys.flags.ignore_environment` reports.

    Returns:
        The line `hash seed: PYTHONHASHSEED=<seed>`, followed by how to
        repeat the run, or, when the seed was drawn at random, why it is
        unrecorded.
    """
    try:
        seed = hash_seed.recorded_seed(environ, ignores_environment=ignores_environment)
    except hash_seed.SeedError as error:
        return f"hash seed: unrecorded, because {error}"
    return hash_seed.seed_line(seed)


def live_suite_enabled(environ: Mapping[str, str]) -> bool:
    """Decide whether the live suite in `tests/live/` may be collected.

    Args:
        environ: The environment, such as `os.environ`.

    Returns:
        `True` only if `PROVSNAP_LIVE=1`.

    Raises:
        pytest.UsageError: If `PROVSNAP_LIVE=1` and
            `PROVSNAP_CHECK=1` are both set, because the gate never runs
            the live suite.
    """
    live = read_flag(environ, LIVE_FLAG)
    if live and read_flag(environ, CHECK_FLAG):
        msg = (
            f"tests/live/ never runs in the local gate, so {LIVE_FLAG}=1 cannot"
            f" be combined with {CHECK_FLAG}=1"
        )
        raise pytest.UsageError(msg)
    return live


def within_directory(path: Path, directory: Path) -> bool:
    """Whether a path is a directory or lies below it, after resolving links.

    Args:
        path: The path to test.
        directory: The directory.

    Returns:
        `True` if `path` is `directory` or lies below it.
    """
    return path.resolve().is_relative_to(directory.resolve())


def hypothesis_settings_problem(test: object) -> str | None:
    """Check a Hypothesis test's own settings against the gate.

    A `@settings` decorator can override the profile for one test, as in
    `@settings(derandomize=False)`, so the profile check alone is not enough.

    Args:
        test: A test function, which need not be a Hypothesis test.

    Returns:
        `None` if `test` is not a Hypothesis test or its settings
        derandomize and use no database; otherwise what is wrong.
    """
    if not is_hypothesis_test(test):
        return None
    # `@given` stores the test's effective settings here; Hypothesis has no public
    # way to read them.
    effective = getattr(test, "_hypothesis_internal_use_settings", None)
    derandomize = getattr(effective, "derandomize", False)
    database = getattr(effective, "database", None)
    if derandomize and database is None:
        return None
    return (
        f"{CHECK_FLAG}=1 requires every Hypothesis test to derandomize and to"
        f" use no example database, but this test's settings have"
        f" derandomize={derandomize} and database={database!r}"
    )


class SkipLedger:
    """Records the skipped tests of a session, to fail a gate run that has any.

    A skip is reported by pytest as a passing outcome, so a gate run could pass
    with tests that never ran: a `skipif` that is always true, or an
    `importorskip` of a missing package.
    """

    def __init__(self) -> None:
        """Start with no skips."""
        self.skips: list[tuple[str, str]] = []

    def record(self, report: pytest.TestReport | pytest.CollectReport) -> None:
        """Note a report if it is a skip.

        An expected failure is reported as skipped too, but it ran, so it is
        not noted.

        Args:
            report: A test or collection report.
        """
        if not report.skipped or hasattr(report, "wasxfail"):
            return
        longrepr = report.longrepr
        message = str(longrepr[2]) if isinstance(longrepr, tuple) else str(longrepr)
        self.skips.append((report.nodeid, message.removeprefix("Skipped: ")))

    def unexpected(self, environ: Mapping[str, str]) -> list[str]:
        """List the skips that break the gate.

        Args:
            environ: The environment, such as `os.environ`.

        Returns:
            `node id: reason` for each skip whose reason is not in
            `ALLOWED_SKIPS`, or nothing outside a gate run.
        """
        if not read_flag(environ, CHECK_FLAG):
            return []
        return [
            f"{node}: {reason}"
            for node, reason in self.skips
            if reason not in ALLOWED_SKIPS
        ]
