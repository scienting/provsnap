# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the user's settings, `provsnap._engine.settings`.

Each setting is honored by what uses it: the contact and the added CA bundle
by the transport, the host-lock directory by the host-lock files, and the
store's setting by the store's access rules. Each value that cannot be used
fails with its exact class and message, and a canary in it reaches no part
of the error.
"""

import os
import ssl
from datetime import UTC, datetime
from pathlib import Path

import pytest
from exact_errors import raises_exactly

from fault.server import Certificates
from provsnap._engine.settings import (
    CA_BUNDLE_VARIABLE,
    CONTACT_VARIABLE,
    HOST_LOCKS_VARIABLE,
    PRIVATE,
    SHARED,
    STORE_SHARED_VARIABLE,
    Settings,
    read_settings,
)
from provsnap._net.errors import HostLockUnusableError, SettingUnusableError
from provsnap._net.hostlock import HostLockFiles, lock_directory
from provsnap._net.transport import DEFAULT_CONTACT, HttpTransport, ssl_context
from provsnap._store.disk import Access

CANARY = "canary-3b9e7a"
"""Text that no error may hold, put in each value that is refused."""

CONTACT_REFUSED = (
    "the contact in PROVSNAP_CONTACT cannot be used: a contact is 1 to 128"
    " printable ASCII characters with no parenthesis, semicolon, or backslash"
)
"""The message for a contact that breaks the contact grammar."""

SHARED_REFUSED = (
    "the value of PROVSNAP_STORE_SHARED cannot be used: it is 1, which declares"
    " the store shared, or 0"
)
"""The message for a value of the store's setting other than 1 or 0."""

NOT_ABSOLUTE = (
    "the host-lock directory in PROVSNAP_HOST_LOCKS cannot be used: it is not"
    " an absolute path, so where the host locks lie would depend on the working"
    " directory"
)
"""The message for a host-lock directory that is not an absolute path."""

NULL_CHARACTER = (
    "the host-lock directory in PROVSNAP_HOST_LOCKS cannot be used: it holds a"
    " null character, which no path may"
)
"""The message for a host-lock directory that holds a null character."""

STORED_TIME = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
"""A fixed time to store in a host-lock file."""


def _refused(environ: dict[str, str]) -> BaseException:
    seen: list[BaseException] = []
    try:
        read_settings(environ)
    except (SettingUnusableError, HostLockUnusableError) as error:
        seen.append(error)
    (error,) = seen
    return error


def _authority_certificate(authority: Path) -> object:
    only = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    only.load_verify_locations(cafile=authority)
    (certificate,) = only.get_ca_certs()
    return certificate


def _stored_time(stored: datetime | None) -> datetime:
    del stored
    return STORED_TIME


def test_the_variables_are_named_as_documented() -> None:
    """The four names that the documentation and every test use."""
    assert (
        CONTACT_VARIABLE,
        CA_BUNDLE_VARIABLE,
        HOST_LOCKS_VARIABLE,
        STORE_SHARED_VARIABLE,
    ) == (
        "PROVSNAP_CONTACT",
        "PROVSNAP_CA_BUNDLE",
        "PROVSNAP_HOST_LOCKS",
        "PROVSNAP_STORE_SHARED",
    )


def test_nothing_set_gives_the_defaults() -> None:
    """The default contact, no added bundle, the default host locks, a private store."""
    settings = read_settings({})
    assert settings == Settings()
    assert settings.contact == DEFAULT_CONTACT
    assert settings.default_contact
    assert (settings.ca_bundle, settings.host_locks, settings.store_shared) == (
        None,
        None,
        False,
    )


def test_the_settings_come_from_the_mapping_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A variable set in the process, and not in the mapping, changes nothing."""
    monkeypatch.setenv(CONTACT_VARIABLE, "lab@example.org")
    monkeypatch.setenv(STORE_SHARED_VARIABLE, CANARY)
    monkeypatch.setenv(HOST_LOCKS_VARIABLE, "relative")
    assert read_settings({}) == Settings()


@pytest.mark.parametrize(
    "contact",
    [
        "lab@example.org",
        "https://example.org/contact",
        "a",
        "x" * 128,
        "Ada Lovelace <ada@example.org>",
        DEFAULT_CONTACT,
    ],
    ids=["email", "url", "shortest", "longest", "name-and-address", "the-default"],
)
def test_the_contact_is_honored(contact: str) -> None:
    """The transport sends the contact that the setting names."""
    settings = read_settings({CONTACT_VARIABLE: contact})
    assert settings.contact == contact
    assert settings.default_contact is (contact == DEFAULT_CONTACT)
    info = HttpTransport([], environ={}, contact=settings.contact).info
    assert (info.contact, info.default_contact) == (contact, contact == DEFAULT_CONTACT)


@pytest.mark.parametrize(
    "contact",
    [
        "",
        "x" * 129,
        "lab (office)",
        "lab;office",
        "lab\\office",
        "lab\x1b@example.org",
        "lab\n@example.org",
        "lab\x7f@example.org",
        "caf" + chr(0xE9) + "@example.org",
        "file" + chr(0x202E) + "gro.elpmaxe@bal",
    ],
    ids=[
        "empty",
        "too-long",
        "parenthesis",
        "semicolon",
        "backslash",
        "escape",
        "line-feed",
        "delete",
        "non-ascii",
        "bidi-override",
    ],
)
def test_a_contact_that_breaks_the_grammar_is_refused(contact: str) -> None:
    """A usage error, exit 2, naming the variable and the rule."""
    with raises_exactly(SettingUnusableError, CONTACT_REFUSED):
        read_settings({CONTACT_VARIABLE: contact})


def test_the_ca_bundle_is_honored(fault_certificates: Certificates) -> None:
    """The transport trusts the file that the setting names, as well."""
    authority = fault_certificates.authority
    settings = read_settings({CA_BUNDLE_VARIABLE: str(authority)})
    assert settings.ca_bundle == authority
    certificate = _authority_certificate(authority)
    context, _ = ssl_context({}, settings.ca_bundle, platform="linux")
    assert certificate in context.get_ca_certs()
    bare, _ = ssl_context({}, read_settings({}).ca_bundle, platform="linux")
    assert certificate not in bare.get_ca_certs()
    info = HttpTransport([], environ={}, ca_bundle=settings.ca_bundle).info
    assert info.ca_bundle_added is True


def test_a_ca_bundle_that_cannot_be_loaded_is_refused_by_the_transport(
    tmp_path: Path,
) -> None:
    """Read as a path here; the transport loads it, and refuses it, when built."""
    bundle = tmp_path / CANARY
    settings = read_settings({CA_BUNDLE_VARIABLE: str(bundle)})
    assert settings.ca_bundle == bundle
    seen: list[SettingUnusableError] = []
    with raises_exactly(
        SettingUnusableError,
        "the certificates in the added CA bundle cannot be used: it names no file"
        " that can be read",
    ):
        try:
            HttpTransport([], environ={}, ca_bundle=settings.ca_bundle)
        except SettingUnusableError as error:
            seen.append(error)
            raise
    (error,) = seen
    assert CANARY not in repr(error)
    assert (error.__cause__, error.__context__) == (None, None)


@pytest.mark.parametrize("variable", [CA_BUNDLE_VARIABLE, HOST_LOCKS_VARIABLE])
def test_an_empty_path_setting_counts_as_unset(variable: str) -> None:
    """As an empty `SSL_CERT_FILE` or `PROVSNAP_HOME` does."""
    assert read_settings({variable: ""}) == Settings()


def test_the_host_lock_directory_moves_the_lock_files(tmp_path: Path) -> None:
    """The files are made in the named directory, and not in the default."""
    override = tmp_path / "override" / "locks"
    state = tmp_path / "state"
    home = tmp_path / "home"
    environ = {HOST_LOCKS_VARIABLE: str(override), "XDG_STATE_HOME": str(state)}
    settings = read_settings(environ)
    assert settings.host_locks == override
    directory = lock_directory(environ, "linux", home, settings.host_locks)
    assert directory == override
    assert lock_directory(environ, "linux", home, read_settings({}).host_locks) == (
        state / "provsnap" / "host-locks"
    )
    files = HostLockFiles(directory)
    assert files.update("pubchem", _stored_time)
    assert files.lock_file("pubchem").parent == override
    assert files.lock_file("pubchem").is_file()
    assert sorted(path.name for path in override.iterdir()) == [
        files.lock_file("pubchem").name
    ]
    assert not state.exists()
    assert not home.exists()


@pytest.mark.parametrize(
    "directory",
    ["relative/locks", "./locks", "~/locks", "locks"],
    ids=["relative", "dot", "tilde", "bare-name"],
)
def test_a_host_lock_directory_that_is_not_absolute_is_refused(directory: str) -> None:
    """The error of ADR 0063 for a lock directory that cannot be used, exit 7."""
    with raises_exactly(HostLockUnusableError, NOT_ABSOLUTE):
        read_settings({HOST_LOCKS_VARIABLE: directory})
    assert HostLockUnusableError.exit_code == 7


def test_a_host_lock_directory_with_a_null_character_is_refused() -> None:
    """No path may hold one."""
    with raises_exactly(HostLockUnusableError, NULL_CHARACTER):
        read_settings({HOST_LOCKS_VARIABLE: "/state/locks\x00more"})


@pytest.mark.parametrize(
    ("value", "shared"),
    [(SHARED, True), (PRIVATE, False), (None, False)],
    ids=["one", "zero", "unset"],
)
def test_the_store_is_declared_shared_by_1_alone(
    value: str | None, *, shared: bool
) -> None:
    """The store's access rules follow the setting."""
    environ = {} if value is None else {STORE_SHARED_VARIABLE: value}
    settings = read_settings(environ)
    assert settings.store_shared is shared
    access = Access(user=os.geteuid(), shared=settings.store_shared)
    assert access.directory_mode == (0o770 if shared else 0o700)


@pytest.mark.parametrize(
    "value",
    ["", "true", "yes", "2", " 1", "1 ", "01", "on"],
    ids=["empty", "true", "yes", "two", "leading-space", "trailing-space", "01", "on"],
)
def test_any_other_value_of_the_store_s_setting_is_refused(value: str) -> None:
    """A usage error, exit 2, naming the variable and the two values it takes."""
    with raises_exactly(SettingUnusableError, SHARED_REFUSED):
        read_settings({STORE_SHARED_VARIABLE: value})


@pytest.mark.parametrize(
    "environ",
    [
        {CONTACT_VARIABLE: f"{CANARY};"},
        {CONTACT_VARIABLE: f"{CANARY}\x1b"},
        {STORE_SHARED_VARIABLE: CANARY},
        {HOST_LOCKS_VARIABLE: CANARY},
        {HOST_LOCKS_VARIABLE: f"/{CANARY}\x00"},
    ],
    ids=["contact", "contact-control", "shared", "host-locks", "host-locks-null"],
)
def test_no_part_of_a_refused_value_reaches_the_error(environ: dict[str, str]) -> None:
    """Not its message, its representation, its arguments, or its chain."""
    error = _refused(environ)
    assert CANARY not in str(error)
    assert CANARY not in repr(error)
    assert all(CANARY not in str(argument) for argument in error.args)
    assert (error.__cause__, error.__context__) == (None, None)


def test_a_setting_that_cannot_be_used_is_a_usage_error() -> None:
    """`env.setting_unusable`, exit 2."""
    error = _refused({STORE_SHARED_VARIABLE: "yes"})
    assert isinstance(error, SettingUnusableError)
    assert (error.code, error.exit_code) == ("env.setting_unusable", 2)
