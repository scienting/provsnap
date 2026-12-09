# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the network edge's errors, `provsnap._net.errors`, and for every code.

The test over every code walks each error class that a module of provsnap
defines, wherever it is, and checks what ADR 0013 asks of them. Each class
has one string code that no other class shares, and one exit code, which is
its family's. It pins neither the modules nor the count, so a later layer's
errors join it as they are written.
"""

import contextlib
import copy
import importlib
import pickle
import pkgutil

import pytest

import provsnap
from provsnap._core import errors as core
from provsnap._core.errors import Origin, ProvsnapError, exit_code
from provsnap._net import errors
from provsnap._net.errors import NETWORK_ERRORS, NetworkError, RedactedUrl
from provsnap._store.errors import STORE_ERRORS

FAMILIES: dict[type[ProvsnapError], int] = {
    core.InternalError: 1,
    core.UsageError: 2,
    core.LicenseBlockedError: 3,
    core.IntegrityError: 4,
    core.DriftDetectedError: 5,
    core.UpstreamError: 6,
    core.StoreError: 7,
    core.RunInterruptedError: 130,
    core.DataError: 4,
}
"""Each family of the core, with its exit code."""

NETWORK: dict[type[ProvsnapError], tuple[str, type[ProvsnapError]]] = {
    errors.UrlNotAllowedError: ("net.url_not_allowed", core.InternalError),
    errors.ListingRefusedError: ("net.listing_refused", core.InternalError),
    errors.SecondLayerRefusedError: ("net.second_layer_refused", core.InternalError),
    errors.RedirectRefusedError: ("net.redirect_refused", core.UpstreamError),
    errors.TooManyRedirectsError: ("net.too_many_redirects", core.UpstreamError),
    errors.CeilingExceededError: ("net.ceiling_exceeded", core.UpstreamError),
    errors.ConnectFailedError: ("net.connect_failed", core.UpstreamError),
    errors.TlsFailedError: ("net.tls_failed", core.UpstreamError),
    errors.PhaseTimeoutError: ("net.timeout", core.UpstreamError),
    errors.DeadlineExceededError: ("net.deadline_exceeded", core.UpstreamError),
    errors.ProtocolError: ("net.protocol_error", core.UpstreamError),
    errors.RetriesExhaustedError: ("net.retries_exhausted", core.UpstreamError),
    errors.RetryAfterTooLongError: ("net.retry_after_too_long", core.UpstreamError),
    errors.CircuitOpenError: ("net.circuit_open", core.UpstreamError),
    errors.EncodingRefusedError: ("net.encoding_refused", core.UpstreamError),
    errors.ResponseTooLargeError: ("net.response_too_large", core.UpstreamError),
    errors.ResumeFailedError: ("net.resume_failed", core.UpstreamError),
    errors.RateAboveMaximumError: ("policy.rate_above_maximum", core.UsageError),
    errors.SyncCallInEventLoopError: ("api.sync_call_in_event_loop", core.UsageError),
    errors.SettingUnusableError: ("env.setting_unusable", core.UsageError),
    errors.HostLockUnusableError: ("env.host_lock_unusable", core.StoreError),
}
"""The 21 errors of the network edge, each with its code and its family."""

REQUEST_ERRORS = [error for error in NETWORK if error.code.startswith("net.")]
"""The 17 errors about one request, which carry its details."""


def _every_error_class() -> set[type[ProvsnapError]]:
    # Import every module of the package, so that every class it defines
    # exists, then take the classes that provsnap defines, leaving out any
    # that a test defines.
    for module in pkgutil.walk_packages(provsnap.__path__, f"{provsnap.__name__}."):
        importlib.import_module(module.name)
    found: set[type[ProvsnapError]] = {ProvsnapError}
    pending: list[type[ProvsnapError]] = [ProvsnapError]
    while pending:
        for child in pending.pop().__subclasses__():
            pending.append(child)
            if child.__module__.startswith(f"{provsnap.__name__}."):
                found.add(child)
    return found


def _families_of(error: type[ProvsnapError]) -> list[type[ProvsnapError]]:
    return [family for family in FAMILIES if issubclass(error, family)]


def test_every_code_is_distinct() -> None:
    """No two error classes of provsnap share a string code."""
    classes = sorted(_every_error_class(), key=lambda error: error.__qualname__)
    codes = [error.code for error in classes]
    assert len(set(codes)) == len(codes)
    # The walk finds what it must, so that a pass is not vacuous.
    assert {
        *FAMILIES,
        *NETWORK,
        *core.CONDITIONS.values(),
        *STORE_ERRORS.values(),
    } <= set(classes)


def test_every_error_class_has_one_family_and_its_exit_code() -> None:
    """Each class sits in exactly one family and keeps that family's exit code.

    Only the root and the nine families set an exit code; every other class
    inherits its family's, so it has one exit code and cannot have another.
    """
    for error in _every_error_class() - {ProvsnapError}:
        families = _families_of(error)
        assert len(families) == 1, error
        assert error.exit_code == FAMILIES[families[0]], error
        assert "exit_code" not in vars(error) or error in FAMILIES, error


def test_the_network_errors_are_the_twenty_one_approved() -> None:
    """`NETWORK_ERRORS` holds each of the 21 by its code, and the module no other."""
    assert {code: error for error, (code, _) in NETWORK.items()} == NETWORK_ERRORS
    defined = {
        error
        for error in _every_error_class()
        if error.__module__ == "provsnap._net.errors"
    }
    assert defined == NETWORK.keys()
    assert len(NETWORK_ERRORS) == 21


@pytest.mark.parametrize(("error", "expected"), NETWORK.items())
def test_each_network_error_has_its_code_and_family(
    error: type[ProvsnapError], expected: tuple[str, type[ProvsnapError]]
) -> None:
    """The code and family of each, as approved; the family fixes the exit code."""
    code, family = expected
    assert error.code == code
    assert _families_of(error) == [family]
    assert error.exit_code == FAMILIES[family]


@pytest.mark.parametrize("error", NETWORK)
@pytest.mark.parametrize("origin", Origin)
def test_a_network_error_keeps_its_exit_code_with_every_origin(
    error: type[ProvsnapError], origin: Origin
) -> None:
    """No error of the network edge is a condition of the lock specification."""
    assert exit_code(error("x"), origin) == error.exit_code


def test_the_errors_about_a_request_are_network_errors() -> None:
    """The 17 `net.` errors carry a request's details; the other four do not."""
    assert len(REQUEST_ERRORS) == 17
    for error in NETWORK:
        assert issubclass(error, NetworkError) == (error in REQUEST_ERRORS)


@pytest.mark.parametrize("error", REQUEST_ERRORS)
def test_a_network_error_starts_with_no_details(error: type[NetworkError]) -> None:
    """Without details, an error names no URL, no attempt, and no library class."""
    raised = error("the request failed")
    assert str(raised) == "the request failed"
    assert raised.args == ("the request failed",)
    assert raised.url is None
    assert raised.attempts_used == 0
    assert raised.library_error is None


def test_a_network_error_keeps_its_details() -> None:
    """The redacted URL, the attempts used, and the library's class name, as data."""
    url = RedactedUrl("https://data.rcsb.org/a?key=REDACTED")
    raised = errors.ConnectFailedError(
        "no connection", url=url, attempts_used=5, library_error="ConnectError"
    )
    assert (raised.url, raised.attempts_used, raised.library_error) == (
        url,
        5,
        "ConnectError",
    )
    assert str(raised) == "no connection"


def test_the_open_breaker_names_what_opened_it() -> None:
    """`net.circuit_open` keeps the code of the failure that opened the breaker."""
    raised = errors.CircuitOpenError(
        "the breaker of pubchem is open",
        opened_by="net.timeout",
        url=RedactedUrl("https://pubchem.ncbi.nlm.nih.gov/x"),
        attempts_used=1,
        library_error="ReadTimeout",
    )
    assert raised.opened_by == "net.timeout"
    assert (raised.url, raised.attempts_used, raised.library_error) == (
        "https://pubchem.ncbi.nlm.nih.gov/x",
        1,
        "ReadTimeout",
    )
    assert errors.CircuitOpenError("x").opened_by is None


def test_with_attempts_returns_a_copy_that_states_them() -> None:
    """The copy has the same class, message, and details, and the new count."""
    url = RedactedUrl("https://evil.example/")
    original = errors.RedirectRefusedError(
        "the redirect is refused", url=url, library_error="InvalidURL"
    )
    original.add_note("a note")
    with contextlib.suppress(errors.RedirectRefusedError):
        raise original
    assert original.__traceback__ is not None
    clone = original.with_attempts(3)
    assert type(clone) is errors.RedirectRefusedError
    assert clone is not original
    assert str(clone) == "the redirect is refused"
    assert (clone.url, clone.attempts_used, clone.library_error) == (
        url,
        3,
        "InvalidURL",
    )
    assert clone.__notes__ == ["a note"]
    assert clone.__traceback__ is None
    assert original.attempts_used == 0


def test_with_attempts_keeps_what_opened_the_breaker() -> None:
    """The details that a subclass adds survive the copy."""
    clone = errors.CircuitOpenError("open", opened_by="net.tls_failed").with_attempts(2)
    assert type(clone) is errors.CircuitOpenError
    assert (clone.opened_by, clone.attempts_used) == ("net.tls_failed", 2)


@pytest.mark.parametrize("error", REQUEST_ERRORS)
def test_a_network_error_survives_a_copy_and_pickling(
    error: type[NetworkError],
) -> None:
    """A copied or pickled error keeps its class, message, and details."""
    url = RedactedUrl("https://data.rcsb.org/")
    raised = error("failed", url=url, attempts_used=4, library_error="ReadError")
    for clone in (copy.copy(raised), pickle.loads(pickle.dumps(raised))):  # noqa: S301 - the bytes were pickled by this test
        assert type(clone) is error
        assert str(clone) == "failed"
        assert (clone.url, clone.attempts_used, clone.library_error) == (
            url,
            4,
            "ReadError",
        )


def test_a_setting_that_cannot_be_used_is_a_usage_error() -> None:
    """`env.setting_unusable` exits 2, and carries no request's details."""
    raised = errors.SettingUnusableError("the proxy URL in HTTPS_PROXY cannot be used")
    assert (raised.code, raised.exit_code) == ("env.setting_unusable", 2)
    assert not isinstance(raised, NetworkError)
    assert raised.args == ("the proxy URL in HTTPS_PROXY cannot be used",)
    with pytest.raises(core.UsageError):
        raise raised


def test_a_network_error_is_caught_by_its_family() -> None:
    """`except UpstreamError` and `except NetworkError` both catch a refused hop."""
    message = "x"
    with pytest.raises(core.UpstreamError):
        raise errors.RedirectRefusedError(message)
    with pytest.raises(NetworkError):
        raise errors.UrlNotAllowedError(message)
    assert not issubclass(errors.RateAboveMaximumError, NetworkError)
