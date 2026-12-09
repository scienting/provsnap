# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the gate rules in `tests/_guards/gate.py`.

The unit tests check each rule on a synthetic environment. The subprocess
tests run pytest itself, on this repository or on a synthetic project in
`tmp_path` that uses this repository's configuration, so they also show
that `conftest.py` and the `_guards.plugin` plugin apply the rules.
"""

import os
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from hypothesis import given, settings, strategies

from _guards import gate, hash_seed
from _guards.syntax import REPOSITORY
from _guards.synthetic import run_pytest, write_pytest_project

_GATE = {gate.CHECK_FLAG: "1"}

_SEED = hash_seed.SEED_VARIABLE

_RECORDED = "2026"
"""The seed of a child gate session, which needs one even if this session has none."""


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("", False), ("0", False), ("1", True)],
)
def test_a_flag_is_one_or_off(*, value: str | None, expected: bool) -> None:
    """`1` turns a flag on; `0`, empty, or unset turns it off."""
    environ = {} if value is None else {gate.CHECK_FLAG: value}
    assert gate.read_flag(environ, gate.CHECK_FLAG) is expected


@pytest.mark.parametrize("value", ["true", "yes", "on", "2", " 1"])
def test_any_other_flag_value_is_an_error(value: str) -> None:
    """A mistyped value fails instead of switching a check off."""
    with pytest.raises(pytest.UsageError, match=gate.CHECK_FLAG):
        gate.read_flag({gate.CHECK_FLAG: value}, gate.CHECK_FLAG)


@pytest.mark.parametrize(
    ("profile", "derandomize"),
    [("dev", False), ("mutation", True), ("check", False)],
)
def test_the_gate_refuses_any_other_profile(*, profile: str, derandomize: bool) -> None:
    """Under `PROVSNAP_CHECK=1` only the derandomized `check` profile passes."""
    with pytest.raises(pytest.UsageError, match="requires the derandomized"):
        gate.check_hypothesis_profile(_GATE, profile, derandomize=derandomize)


def test_the_gate_accepts_the_check_profile() -> None:
    """The derandomized `check` profile satisfies the gate."""
    gate.check_hypothesis_profile(_GATE, gate.GATE_PROFILE, derandomize=True)


def test_outside_the_gate_any_profile_is_allowed() -> None:
    """Without `PROVSNAP_CHECK=1`, exploratory profiles are fine."""
    gate.check_hypothesis_profile({}, "dev", derandomize=False)


def test_this_session_runs_the_profile_the_gate_requires() -> None:
    """When this run is a gate run, its active profile is `check`."""
    if gate.read_flag(os.environ, gate.CHECK_FLAG):
        assert settings.get_current_profile_name() == gate.GATE_PROFILE
        assert settings().derandomize


def test_the_live_suite_runs_only_when_enabled() -> None:
    """`PROVSNAP_LIVE=1` enables the live suite; nothing else does."""
    assert not gate.live_suite_enabled({})
    assert not gate.live_suite_enabled(_GATE)
    assert gate.live_suite_enabled({gate.LIVE_FLAG: "1"})


def test_the_live_suite_never_runs_in_the_gate() -> None:
    """Enabling the live suite in a gate run is an error."""
    with pytest.raises(pytest.UsageError, match="never runs in the local gate"):
        gate.live_suite_enabled({**_GATE, gate.LIVE_FLAG: "1"})


@pytest.mark.parametrize(
    ("environ", "ignores_environment", "message"),
    [
        ({}, False, "but PYTHONHASHSEED is unset"),
        ({_SEED: ""}, False, "but PYTHONHASHSEED is unset"),
        ({_SEED: "random"}, False, "but PYTHONHASHSEED is 'random', not an integer"),
        ({_SEED: _RECORDED}, True, "but this interpreter, started with -E or -I,"),
    ],
    ids=["unset", "empty", "random", "ignored"],
)
def test_the_gate_requires_a_recorded_hash_seed(
    *, environ: dict[str, str], ignores_environment: bool, message: str
) -> None:
    """Under `PROVSNAP_CHECK=1`, a hash seed drawn at random stops the run."""
    with pytest.raises(pytest.UsageError, match="requires a hash seed") as error:
        gate.check_hash_seed(
            {**_GATE, **environ}, ignores_environment=ignores_environment
        )
    assert message in str(error.value)
    assert "pixi run test" in str(error.value)


@pytest.mark.parametrize("seed", ["0", _RECORDED, "4294967295"])
def test_the_gate_accepts_a_recorded_hash_seed(seed: str) -> None:
    """Any seed from 0 to `2**32 - 1` that the interpreter honors is recorded."""
    gate.check_hash_seed({**_GATE, _SEED: seed}, ignores_environment=False)


def test_outside_the_gate_any_hash_seed_is_allowed() -> None:
    """Without `PROVSNAP_CHECK=1`, an unrecorded seed is fine."""
    gate.check_hash_seed({}, ignores_environment=True)


@pytest.mark.parametrize(
    ("environ", "ignores_environment", "header"),
    [
        (
            {_SEED: _RECORDED},
            False,
            "hash seed: PYTHONHASHSEED=2026 (set it to repeat this run's hash order)",
        ),
        ({}, False, "hash seed: unrecorded, because PYTHONHASHSEED is unset"),
        (
            {_SEED: _RECORDED},
            True,
            (
                "hash seed: unrecorded, because this interpreter, started with -E"
                " or -I, ignores PYTHONHASHSEED"
            ),
        ),
    ],
    ids=["recorded", "unset", "ignored"],
)
def test_the_header_names_the_hash_seed_or_why_it_is_unrecorded(
    *, environ: dict[str, str], ignores_environment: bool, header: str
) -> None:
    """The header line gives the seed that repeats the run, or says there is none."""
    line = gate.hash_seed_header(environ, ignores_environment=ignores_environment)
    assert line == header


def test_this_session_hashes_with_the_seed_in_its_header() -> None:
    """A new interpreter started with this session's seed hashes as this one does.

    So the seed was in place before this interpreter started, and setting it
    again repeats this session's hash order. A gate run always has a seed,
    since the plugin would have stopped it otherwise.
    """
    try:
        seed = hash_seed.recorded_seed(
            os.environ, ignores_environment=bool(sys.flags.ignore_environment)
        )
    except hash_seed.SeedError:
        assert not gate.read_flag(os.environ, gate.CHECK_FLAG)
        return
    child = subprocess.run(
        [sys.executable, "-c", 'print(hash("provsnap"))'],
        env={**os.environ, _SEED: seed},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert int(child.stdout) == hash("provsnap")


def test_within_directory(tmp_path: Path) -> None:
    """A path is within its directory and below it, not beside it."""
    live = tmp_path / "live"
    assert gate.within_directory(live, live)
    assert gate.within_directory(live / "test_x.py", live)
    assert not gate.within_directory(tmp_path / "lively" / "test_x.py", live)


_TESTS = ("tests/unit/test_package.py",)
_DOCTESTS = ("--doctest-modules", "src/provsnap/_core/canonical.py")

_CORRECT_GATE: dict[str, str | None] = {
    gate.CHECK_FLAG: "1",
    gate.PROFILE_VARIABLE: gate.GATE_PROFILE,
    gate.LIVE_FLAG: None,
    _SEED: _RECORDED,
}


def _pytest(
    environment: dict[str, str | None],
    target: tuple[str, ...] = _TESTS,
    *,
    quiet: bool = True,
    isolated: bool = False,
) -> CompletedProcess[str]:
    # A quiet run prints no header.
    verbosity = ["-q"] if quiet else []
    return run_pytest(
        REPOSITORY,
        "--collect-only",
        *verbosity,
        *target,
        environment=environment,
        isolated=isolated,
    )


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        (
            {**_CORRECT_GATE, gate.PROFILE_VARIABLE: "dev"},
            "requires the derandomized Hypothesis profile 'check'",
        ),
        (
            {**_CORRECT_GATE, gate.PROFILE_VARIABLE: "mutation"},
            "requires the derandomized Hypothesis profile 'check'",
        ),
        (
            {**_CORRECT_GATE, gate.PROFILE_VARIABLE: None, gate.LIVE_FLAG: "1"},
            "never runs in the local gate",
        ),
        ({gate.CHECK_FLAG: "true"}, "must be 1, 0, or unset"),
        (
            {**_CORRECT_GATE, _SEED: None},
            (
                "requires a hash seed that is set before Python starts, so that it"
                " is recorded, but PYTHONHASHSEED is unset"
            ),
        ),
        (
            {**_CORRECT_GATE, _SEED: "random"},
            "but PYTHONHASHSEED is 'random', not an integer from 0 to 4294967295",
        ),
    ],
    ids=[
        "dev-profile",
        "mutation-profile",
        "live-suite",
        "mistyped-flag",
        "no-hash-seed",
        "random-hash-seed",
    ],
)
def test_conftest_stops_a_misconfigured_gate_run(
    environment: dict[str, str | None], message: str
) -> None:
    """Pytest exits with a usage error, naming the rule, before collecting."""
    result = _pytest(environment)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert message in result.stderr


def test_conftest_lets_a_correct_gate_run_through() -> None:
    """The same command succeeds with the gate's own settings."""
    result = _pytest(_CORRECT_GATE)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


def test_a_doctest_gate_run_needs_a_recorded_hash_seed() -> None:
    """The plugin, not `conftest.py`, checks the seed, so doctests are covered."""
    result = _pytest({**_CORRECT_GATE, _SEED: None}, _DOCTESTS)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert "but PYTHONHASHSEED is unset" in result.stderr
    result = _pytest(_CORRECT_GATE, _DOCTESTS)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


def test_a_gate_run_whose_interpreter_ignores_the_seed_stops() -> None:
    """`python -I` hashes with a random seed whatever `PYTHONHASHSEED` says."""
    result = _pytest(_CORRECT_GATE, isolated=True)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert "but this interpreter, started with -E or -I," in result.stderr


@pytest.mark.parametrize(
    ("environment", "target", "header"),
    [
        (_CORRECT_GATE, _TESTS, "hash seed: PYTHONHASHSEED=2026 (set it to repeat"),
        (_CORRECT_GATE, _DOCTESTS, "hash seed: PYTHONHASHSEED=2026 (set it to repeat"),
        (
            {gate.CHECK_FLAG: None, _SEED: None},
            _TESTS,
            "hash seed: unrecorded, because PYTHONHASHSEED is unset",
        ),
    ],
    ids=["tests", "doctests", "outside-the-gate"],
)
def test_pytests_header_names_the_hash_seed(
    *, environment: dict[str, str | None], target: tuple[str, ...], header: str
) -> None:
    """Every session's header, so every gate log, shows the seed of the run."""
    result = _pytest(environment, target, quiet=False)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert header in result.stdout.split("collected")[0]


@pytest.mark.parametrize(
    ("test", "status"),
    [
        ("assert False", pytest.ExitCode.TESTS_FAILED),
        ("pass", pytest.ExitCode.OK),
    ],
    ids=["failing", "passing"],
)
def test_a_quiet_failing_session_ends_with_the_hash_seed(
    *, tmp_path: Path, test: str, status: pytest.ExitCode
) -> None:
    """With `-q` there is no header, so a failing session prints the seed last.

    A passing session does not repeat it.
    """
    project = write_pytest_project(
        tmp_path,
        {"tests/test_one.py": f"def test_one() -> None:\n    {test}\n"},
        conftest=False,
    )
    result = run_pytest(
        project, "-q", environment={gate.CHECK_FLAG: None, _SEED: _RECORDED}
    )
    assert result.returncode == status, result.stdout
    lines = result.stdout.splitlines()
    seed_lines = [line for line in lines if line.startswith("hash seed: ")]
    if status == pytest.ExitCode.OK:
        assert seed_lines == []
    else:
        assert seed_lines == [hash_seed.seed_line(_RECORDED)]


_OFF = {gate.CHECK_FLAG: None, gate.LIVE_FLAG: None}
_ON = {gate.CHECK_FLAG: "1", gate.LIVE_FLAG: None, _SEED: _RECORDED}

_CANARY = """\
    def test_canary() -> None:
        pass
    """

# A live module that leaves a mark when it is imported, which shows whether
# the plugin kept pytest from importing it at all.
_LIVE_CANARY = """\
    from pathlib import Path

    Path(__file__).with_name("imported").touch()


    def test_canary() -> None:
        pass
    """


@pytest.fixture
def live_project(tmp_path: Path) -> Path:
    """A synthetic project with one ordinary test and one live test.

    Args:
        tmp_path: Where to write the project.

    Returns:
        The project's root.
    """
    return write_pytest_project(
        tmp_path,
        {
            "tests/unit/test_ordinary.py": _CANARY,
            "tests/live/test_live.py": _LIVE_CANARY,
        },
    )


@pytest.mark.parametrize(
    ("environment", "collected"),
    [
        (_OFF, False),
        (_ON, False),
        ({gate.CHECK_FLAG: None, gate.LIVE_FLAG: "1"}, True),
    ],
    ids=["by-default", "in-the-gate", "when-enabled"],
)
def test_the_live_suite_is_collected_only_when_enabled(
    *, live_project: Path, environment: dict[str, str | None], collected: bool
) -> None:
    """A live test is left out by default and in the gate, and runs on request.

    Left out means never imported, not only deselected.
    """
    result = run_pytest(live_project, "--collect-only", "-q", environment=environment)
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert "tests/unit/test_ordinary.py::test_canary" in result.stdout
    assert ("tests/live/test_live.py::test_canary" in result.stdout) is collected
    assert (live_project / "tests" / "live" / "imported").exists() is collected


@pytest.mark.parametrize("environment", [_OFF, _ON], ids=["by-default", "in-the-gate"])
def test_a_live_test_named_explicitly_is_deselected(
    live_project: Path, environment: dict[str, str | None]
) -> None:
    """Naming a disabled live test on the command line does not run it."""
    result = run_pytest(
        live_project, "-q", "tests/live/test_live.py", environment=environment
    )
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout
    assert "1 deselected" in result.stdout


_HYPOTHESIS_TESTS = """\
    from hypothesis import given, settings, strategies
    from hypothesis.database import InMemoryExampleDatabase


    @given(strategies.integers())
    def test_profile(value: int) -> None:
        pass


    @settings(max_examples=5)
    @given(strategies.integers())
    def test_fewer_examples(value: int) -> None:
        pass


    @settings(derandomize=False)
    @given(strategies.integers())
    def test_random(value: int) -> None:
        pass


    @settings(database=InMemoryExampleDatabase())
    @given(strategies.integers())
    def test_database(value: int) -> None:
        pass
    """


@pytest.mark.parametrize(
    ("environment", "failed"),
    [(_ON, {"test_random", "test_database"}), (_OFF, set())],
    ids=["in-the-gate", "outside-the-gate"],
)
def test_the_gate_fails_a_test_whose_own_settings_vary(
    tmp_path: Path, environment: dict[str, str | None], failed: set[str]
) -> None:
    """`@settings(derandomize=False)` or a database fails only in the gate."""
    project = write_pytest_project(tmp_path, {"tests/test_props.py": _HYPOTHESIS_TESTS})
    result = run_pytest(project, "-q", "-rfE", environment=environment)
    # The check fails a test in its setup, which pytest reports as an error.
    failures = {
        line.split("::")[1].split(" ")[0]
        for line in result.stdout.splitlines()
        if line.startswith(("FAILED", "ERROR"))
    }
    assert failures == failed, result.stdout
    if failed:
        assert "requires every Hypothesis test to derandomize" in result.stdout


def test_this_suites_hypothesis_tests_pass_the_settings_check() -> None:
    """A test with inherited settings passes the per-test check."""

    @given(strategies.integers())
    def inherited(value: int) -> None:
        del value

    @settings(derandomize=False)
    @given(strategies.integers())
    def randomized(value: int) -> None:
        del value

    assert gate.hypothesis_settings_problem(inherited) is None
    assert gate.hypothesis_settings_problem(randomized) is not None
    assert gate.hypothesis_settings_problem(test_within_directory) is None


_SKIPPING_TESTS = {
    "tests/test_skips.py": """\
        import pytest


        def test_runs() -> None:
            pass


        def test_skips_itself() -> None:
            pytest.skip("not today")


        @pytest.mark.skipif(True, reason="always true")
        def test_never_runs() -> None:
            pass


        @pytest.mark.xfail(reason="a known bug", strict=True)
        def test_expected_failure() -> None:
            raise AssertionError
        """,
    "tests/test_missing.py": """\
        import pytest

        pytest.importorskip("a_module_that_is_not_installed")
        """,
}


@pytest.mark.parametrize(
    ("environment", "status"),
    [(_ON, pytest.ExitCode.TESTS_FAILED), (_OFF, pytest.ExitCode.OK)],
    ids=["in-the-gate", "outside-the-gate"],
)
def test_the_gate_fails_a_session_with_skips(
    tmp_path: Path, environment: dict[str, str | None], status: pytest.ExitCode
) -> None:
    """In the gate, every skip, even one from `importorskip`, fails the run.

    The expected failure is not a skip: it ran, and failed as expected.
    """
    project = write_pytest_project(tmp_path, _SKIPPING_TESTS)
    result = run_pytest(project, "-q", environment=environment)
    assert result.returncode == status, result.stdout
    listed = "skips that fail the local gate" in result.stdout
    assert listed is (status == pytest.ExitCode.TESTS_FAILED)
    if listed:
        section = result.stdout.split("skips that fail the local gate")[1]
        section = section.split("\n=")[0]
        for reason in ("not today", "always true", "a_module_that_is_not_installed"):
            assert reason in section
        assert "test_expected_failure" not in section


def test_an_allowed_skip_reason_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A skip whose reason is on the allowlist does not fail the gate."""
    ledger = gate.SkipLedger()
    ledger.skips = [("tests/test_x.py::test_a", "allowed"), ("t::b", "not allowed")]
    monkeypatch.setitem(gate.ALLOWED_SKIPS, "allowed", "a reason, for this test")
    assert ledger.unexpected(_GATE) == ["t::b: not allowed"]
    assert ledger.unexpected({}) == []


def test_the_skip_allowlist_holds_only_the_ipv6_reason() -> None:
    """The one allowed skip is for machines without an IPv6 loopback address."""
    assert set(gate.ALLOWED_SKIPS) == {gate.NO_IPV6_LOOPBACK}


def test_a_live_test_starts_and_ends_without_urllibs_cached_opener(
    tmp_path: Path,
) -> None:
    """The global opener of urllib, which caches proxies, is reset around live tests.

    The tests run in directory order: one before the live test caches an
    opener, the live test finds none and caches its own, and one after the
    live test finds none again.
    """
    install = "urllib.request.install_opener(urllib.request.build_opener())"
    project = write_pytest_project(
        tmp_path,
        {
            "tests/early/test_first.py": f"""\
                import urllib.request


                def test_caches_an_opener() -> None:
                    {install}
                """,
            "tests/live/test_live.py": f"""\
                import urllib.request


                def test_starts_clean() -> None:
                    assert urllib.request._opener is None
                    {install}
                """,
            "tests/zlast/test_last.py": """\
                import urllib.request


                def test_ends_clean() -> None:
                    assert urllib.request._opener is None
                """,
        },
    )
    environment = {gate.CHECK_FLAG: None, gate.LIVE_FLAG: "1"}
    result = run_pytest(project, "-q", environment=environment)
    assert result.returncode == pytest.ExitCode.OK, result.stdout
    assert "3 passed" in result.stdout
