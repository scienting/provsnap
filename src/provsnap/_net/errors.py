# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The typed errors of the network edge, each in one family of the core.

ADR 0013, Exit Codes and the Error Model, gives every failure one class and
one stable string code, and `provsnap._core.errors` holds the families. The
pure core never raises these, so they live here; each class below sits in
exactly one family and inherits that family's exit code:

- Internal, exit 1: a defect in provsnap or in an adapter's request. A URL
  that the client is not bound to is one (`UrlNotAllowedError`), and so is a
  request for a directory on a host that serves named files only
  (`ListingRefusedError`, ADR 0061), or a request that the transport's second
  layer stopped (`SecondLayerRefusedError`, ADR 0032).
- Upstream, exit 6: what a provider or the network did, from a refused
  redirect to an open circuit breaker (ADR 0033, ADR 0062, ADR 0064).
- Usage, exit 2: a rate set above the provider's stated maximum
  (`RateAboveMaximumError`, ADR 0060), and a synchronous call made on one
  of provsnap's own event-loop threads (`SyncCallInEventLoopError`,
  ADR 0009). A setting in the environment that cannot be used is one too
  (`SettingUnusableError`): a proxy variable, a certificate setting, or the
  contact.
- Store, exit 7: a host-lock directory that cannot be used
  (`HostLockUnusableError`, ADR 0063).

An error about one request also carries what the caller needs, through
`NetworkError`, and nothing that could leak a secret (ADR 0065, ADR 0070).
That is the request's URL in redacted form only, the number of attempts the
call used, and the name of the HTTP library's exception class that it
replaces. It never holds a byte of a response body or a raw header value,
and the transport raises it without chaining the library's exception.
"""

import copy
from typing import Self

from provsnap._core.errors import (
    InternalError,
    ProvsnapError,
    StoreError,
    UpstreamError,
    UsageError,
)
from provsnap._core.urls import RedactedUrl


class NetworkError(Exception):
    """What every error about one request carries, besides its message.

    A second base class: each concrete error also derives from one family of
    `provsnap._core.errors`, which gives its exit code, so
    `except NetworkError` catches every error about a request, whatever its
    family.

    Attributes:
        url: The request's URL in redacted form, or `None` when the error
            concerns no one URL.
        attempts_used: How many attempts the call had used when it failed, so
            that a caller that repeats the call can pass on only what is
            left. Zero for an error raised before any attempt.
        library_error: The name of the HTTP library's exception class that
            this error replaces, as data, or `None`.
    """

    def __init__(
        self,
        message: str,
        *,
        url: RedactedUrl | None = None,
        attempts_used: int = 0,
        library_error: str | None = None,
    ) -> None:
        """Create the error.

        Args:
            message: What went wrong, for a person to read. It holds URLs in
                redacted form only.
            url: The request's URL in redacted form.
            attempts_used: How many attempts the call had used.
            library_error: The name of the replaced library exception class.
        """
        super().__init__(message)
        self.url = url
        self.attempts_used = attempts_used
        self.library_error = library_error

    def with_attempts(self, attempts_used: int) -> Self:
        """Return a copy of this error that states how many attempts were used.

        The code that counts the attempts, such as the polite client, uses it
        on an error that a lower layer raised without knowing the count.

        Args:
            attempts_used: How many attempts the call had used.

        Returns:
            A new error of the same class, message, and details, with no
            traceback, cause, or context of its own.
        """
        clone = copy.copy(self)
        clone.attempts_used = attempts_used
        return clone


class UrlNotAllowedError(NetworkError, InternalError):
    """A caller asked for a URL that the URL rules refuse.

    The URL breaks a rule of `provsnap._net.urls`, or names an origin that the
    client is not bound to: a defect in the adapter.
    """

    code = "net.url_not_allowed"


class ListingRefusedError(NetworkError, InternalError):
    """A caller asked a host that serves named files only for a directory."""

    code = "net.listing_refused"


class SecondLayerRefusedError(NetworkError, InternalError):
    """The transport's second layer stopped a request.

    The request hook, or the default transport that refuses every request,
    stopped a request that the checks before it let through: a defect in
    provsnap.
    """

    code = "net.second_layer_refused"


class RedirectRefusedError(NetworkError, UpstreamError):
    """A redirect hop was refused.

    It breaks the URL rules, names an origin that is not allowed, asks a host
    that serves named files only for a directory, would turn a POST into a
    GET, or would carry a body to another origin.
    """

    code = "net.redirect_refused"


class TooManyRedirectsError(NetworkError, UpstreamError):
    """A request was redirected once more than the hop cap allows."""

    code = "net.too_many_redirects"


class CeilingExceededError(NetworkError, UpstreamError):
    """A request would pass its host's request ceiling, so it was not sent."""

    code = "net.ceiling_exceeded"


class ConnectFailedError(NetworkError, UpstreamError):
    """No connection could be made, after the attempts."""

    code = "net.connect_failed"


class TlsFailedError(NetworkError, UpstreamError):
    """The certificate or the hostname does not verify.

    Raised at once and never after a retry (ADR 0064).
    """

    code = "net.tls_failed"


class PhaseTimeoutError(NetworkError, UpstreamError):
    """A phase of an exchange timed out on every attempt.

    The phases are connect, read, write, and pool.
    """

    code = "net.timeout"


class DeadlineExceededError(NetworkError, UpstreamError):
    """The call's overall deadline passed, counted from its admission.

    Waits for the host lock, for a rate slot, or in a pause do not count
    toward it (ADR 0064).
    """

    code = "net.deadline_exceeded"


class ProtocolError(NetworkError, UpstreamError):
    """A response was malformed, or its body was shorter than it declared."""

    code = "net.protocol_error"


class RetriesExhaustedError(NetworkError, UpstreamError):
    """Every attempt of a call failed in a way that is retried.

    Each ended in a status that is retried, or in a resume that gained no
    byte.
    """

    code = "net.retries_exhausted"


class RetryAfterTooLongError(NetworkError, UpstreamError):
    """A `Retry-After` asked for a longer wait than is ever waited out.

    Only a 429, a 503, or a redirect is read for one (ADR 0064).
    """

    code = "net.retry_after_too_long"


class CircuitOpenError(NetworkError, UpstreamError):
    """The limit group's circuit breaker is open, so the request was not sent.

    Attributes:
        opened_by: The string code of the failure that opened the breaker,
            such as `net.connect_failed`, or `None` when it is not known.
    """

    code = "net.circuit_open"

    def __init__(
        self,
        message: str,
        *,
        opened_by: str | None = None,
        url: RedactedUrl | None = None,
        attempts_used: int = 0,
        library_error: str | None = None,
    ) -> None:
        """Create the error.

        Args:
            message: What went wrong, for a person to read.
            opened_by: The string code of the failure that opened the
                breaker.
            url: The request's URL in redacted form.
            attempts_used: How many attempts the call had used.
            library_error: The name of the replaced library exception class.
        """
        super().__init__(
            message, url=url, attempts_used=attempts_used, library_error=library_error
        )
        self.opened_by = opened_by


class EncodingRefusedError(NetworkError, UpstreamError):
    """A response came with a `Content-Encoding` that was not asked for."""

    code = "net.encoding_refused"


class ResponseTooLargeError(NetworkError, UpstreamError):
    """A response body passed its cap, as served or decoded."""

    code = "net.response_too_large"


class ResumeFailedError(NetworkError, UpstreamError):
    """A download restarted more often than its bound allows."""

    code = "net.resume_failed"


class RateAboveMaximumError(UsageError):
    """A rate was set above the maximum that its provider states."""

    code = "policy.rate_above_maximum"


class SyncCallInEventLoopError(UsageError):
    """A synchronous call was made on one of provsnap's own event-loop threads.

    The async API, `provsnap.aio`, is the one to use there (ADR 0009).
    """

    code = "api.sync_call_in_event_loop"


class SettingUnusableError(UsageError):
    """A setting in the environment cannot be used.

    The setting may be a proxy variable, such as `HTTPS_PROXY`, whose value
    is not a proxy URL that provsnap accepts (ADR 0071). It may be a
    certificate setting that cannot be loaded as certificates:
    `SSL_CERT_FILE`, `SSL_CERT_DIR`, or the added CA bundle. Or it may be one
    of provsnap's own settings, such as the contact, whose value breaks its
    rule. The message names the setting and the rule, and never a part of
    the value, which may hold a credential.
    """

    code = "env.setting_unusable"


class HostLockUnusableError(StoreError):
    """The host-lock directory is not the user's own, or cannot be used."""

    code = "env.host_lock_unusable"


NETWORK_ERRORS: dict[str, type[ProvsnapError]] = {
    error.code: error
    for error in (
        UrlNotAllowedError,
        ListingRefusedError,
        SecondLayerRefusedError,
        RedirectRefusedError,
        TooManyRedirectsError,
        CeilingExceededError,
        ConnectFailedError,
        TlsFailedError,
        PhaseTimeoutError,
        DeadlineExceededError,
        ProtocolError,
        RetriesExhaustedError,
        RetryAfterTooLongError,
        CircuitOpenError,
        EncodingRefusedError,
        ResponseTooLargeError,
        ResumeFailedError,
        RateAboveMaximumError,
        SyncCallInEventLoopError,
        SettingUnusableError,
        HostLockUnusableError,
    )
}
"""Each of the 21 errors of the network edge, by its code."""
