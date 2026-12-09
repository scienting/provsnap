# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Shared pytest configuration for the provsnap test suite.

The Hypothesis profile comes from the `PROVSNAP_HYPOTHESIS_PROFILE`
environment variable, which the pixi test tasks set. When the variable is
unset, the `check` profile applies, so a plain `pytest` run draws the same
examples as the local gate.

When `PROVSNAP_CHECK=1`, this file also enforces the gate's rules from
`_guards.gate`:

- The active Hypothesis profile must be `check`. This is checked when the
  session starts and again before every test, in case a test module loads
  another profile.
- Each Hypothesis test's own settings must derandomize and use no database.
- A skipped test fails the session, unless its reason is allowed.

The network guard and the live-suite rules apply to every pytest session in
the repository, doctests included, so they live in the `_guards.plugin`
plugin, which `pytest.toml` loads, not here.

Every async test runs on both of anyio's backends, asyncio and trio, through
anyio's pytest plugin and the `anyio_backend` fixture below, because the same
code runs on both (ADR 0009). A test opts in with `pytest.mark.anyio`.

The fault server's fixtures are here too, so that the contract suite and the
fault tests share them: `fault_certificates` makes the session's throwaway
certificates once, and `fault_server` and `fault_child_server` start servers
that are closed and checked after the test.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

from _guards import gate
from fault.harness import StartChildServer, StartServer
from fault.scenarios import Scenario
from fault.server import (
    Certificates,
    ChildServer,
    FaultServer,
    Stamps,
    make_certificates,
)

# Derandomizing also turns off the example database, so a result never depends on
# earlier local runs. There is no deadline and no `too_slow` health check, so
# machine load never changes the verdict; the benchmarks enforce timing.
settings.register_profile(
    "check",
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.register_profile("dev")

# A quarter of the default 100 examples, because every mutant reruns the tests.
# Mutated code runs slower, and a deadline or the `too_slow` health check would
# count it as a killed mutant.
settings.register_profile(
    "mutation",
    derandomize=True,
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.load_profile(os.environ.get(gate.PROFILE_VARIABLE, gate.GATE_PROFILE))


SKIPS = gate.SkipLedger()
"""The session's skipped tests, for the gate's check at the end."""

BACKENDS = ("asyncio", "trio")
"""The event-loop backends that every async test runs on."""


@pytest.fixture(params=BACKENDS)
def anyio_backend(request: pytest.FixtureRequest) -> str:
    """Run each async test once on each backend.

    Args:
        request: The requesting test's context, which gives the backend.

    Returns:
        The backend's name, which anyio's plugin reads.
    """
    return str(request.param)


@pytest.fixture(scope="session")
def fault_certificates(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    """Make the session's throwaway certificates for the fault server.

    Args:
        tmp_path_factory: The session's temporary directories.

    Returns:
        A test authority with certificates for `localhost` and for another
        name, and one for `localhost` from an authority that nothing trusts.
    """
    return make_certificates(tmp_path_factory.mktemp("fault-certificates"))


@pytest.fixture
def fault_server(fault_certificates: Certificates) -> Iterator[StartServer]:
    """Start fault servers in the test's process, closed and checked after it.

    Args:
        fault_certificates: The session's certificates.

    Yields:
        A function that starts a server for a scenario, stamping its log with
        the given clock or the system's.
    """
    started: list[FaultServer] = []

    def start(scenario: Scenario, *, clock: Stamps | None = None) -> FaultServer:
        server = FaultServer(scenario, fault_certificates, clock=clock)
        started.append(server)
        server.start()
        return server

    yield start
    for server in started:
        server.close()
    for server in started:
        server.check()


@pytest.fixture
def fault_child_server(
    fault_certificates: Certificates, tmp_path: Path
) -> Iterator[StartChildServer]:
    """Start fault servers in child processes, closed and checked after the test.

    Args:
        fault_certificates: The session's certificates.
        tmp_path: The test's temporary directory.

    Yields:
        A function that starts a server for a scenario in a child process,
        which stamps its log with the system's clocks.
    """
    started: list[ChildServer] = []

    def start(scenario: Scenario) -> ChildServer:
        directory = tmp_path / f"child-server-{len(started)}"
        directory.mkdir()
        server = ChildServer(scenario, fault_certificates, directory)
        started.append(server)
        server.start()
        return server

    yield start
    for server in started:
        server.close()
    for server in started:
        server.check()


def _check_hypothesis_profile() -> None:
    gate.check_hypothesis_profile(
        os.environ,
        settings.get_current_profile_name(),
        derandomize=settings().derandomize,
    )


# Hypothesis's plugin may load a profile from its command-line option in its own
# `pytest_configure`, which must run before this check.
@pytest.hookimpl(trylast=True)
def pytest_configure() -> None:
    """Check the gate's Hypothesis profile before anything is collected."""
    _check_hypothesis_profile()


@pytest.fixture(autouse=True)
def _fixed_seed(request: pytest.FixtureRequest) -> None:
    """Fail a test whose Hypothesis settings would vary between gate runs.

    Args:
        request: The requesting test's context, which gives its function.
    """
    _check_hypothesis_profile()
    if gate.read_flag(os.environ, gate.CHECK_FLAG):
        problem = gate.hypothesis_settings_problem(getattr(request.node, "obj", None))
        if problem is not None:
            pytest.fail(problem)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Note a module that skipped itself, such as through `importorskip`.

    Args:
        report: The collection report.
    """
    SKIPS.record(report)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Note a skipped test.

    Args:
        report: The report of one phase of one test.
    """
    SKIPS.record(report)


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail a gate run in which any test was skipped without an allowed reason.

    Args:
        session: The session, whose exit status this hook may change.
    """
    if SKIPS.unexpected(os.environ) and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """List the skips that failed a gate run.

    Args:
        terminalreporter: The terminal reporter, which writes the summary.
    """
    unexpected = SKIPS.unexpected(os.environ)
    if unexpected:
        terminalreporter.section("skips that fail the local gate", red=True)
        terminalreporter.line(
            f"{gate.CHECK_FLAG}=1 runs every test; allow a reason in"
            " tests/_guards/gate.py ALLOWED_SKIPS only with a comment saying why."
        )
        for line in unexpected:
            terminalreporter.line(line)
