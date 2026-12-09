# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The user's settings, read from the environment and checked before a run.

The settings come from the environment alone; there is no configuration
file. `read_settings` reads them from the mapping that its caller passes,
which the command-line tool and the Python API take from the process, and
never from `os.environ` itself, so that a test passes a mapping of its own.
Each is checked before the run starts, and a value that cannot be used
fails at once, naming the variable and never its value:

- `PROVSNAP_CONTACT`: the contact that the identifying header carries in
  place of provsnap's default (ADR 0034). When it is set, it must be a
  contact as the transport sends one: 1 to 128 printable ASCII characters
  with no parenthesis, semicolon, or backslash. Any other value, the empty
  one included, is refused with `env.setting_unusable`.
- `PROVSNAP_CA_BUNDLE`: a file of certificates to trust as well as the store
  in force. Unset or empty, there is none. The transport loads it when the
  run builds it, and refuses one that cannot be loaded with
  `env.setting_unusable`, as it refuses `SSL_CERT_FILE` and `SSL_CERT_DIR`.
- `PROVSNAP_HOST_LOCKS`: the directory of the host-lock files in place of
  the per-user default (ADR 0063). Unset or empty, the default holds. It
  must be an absolute path, so that every run of the user finds the same
  directory whatever its working directory. Any other path is a lock
  directory that cannot be used, `env.host_lock_unusable`, as ADR 0063
  says. The directory's own checks follow when the run uses it.
- `PROVSNAP_STORE_SHARED`: `1` declares the store shared, so that a group
  can use it (ADR 0073); unset or `0`, it is private. Any other value, the
  empty one included, is refused with `env.setting_unusable`.

Where the store lies is `PROVSNAP_HOME`, which the store reads itself
(ADR 0078). The settings that a run used are never written to the lock;
the journal's `opened` event records the contact sent and the trust
source.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from provsnap._net.errors import HostLockUnusableError, SettingUnusableError
from provsnap._net.events import DEFAULT_CONTACT, Contact

CONTACT_VARIABLE = "PROVSNAP_CONTACT"
"""The variable that names the contact in place of provsnap's default."""

CA_BUNDLE_VARIABLE = "PROVSNAP_CA_BUNDLE"
"""The variable that names a file of certificates to trust as well."""

HOST_LOCKS_VARIABLE = "PROVSNAP_HOST_LOCKS"
"""The variable that names the host-lock directory in place of the default."""

STORE_SHARED_VARIABLE = "PROVSNAP_STORE_SHARED"
"""The variable that declares the store shared."""

SHARED = "1"
"""The value of `PROVSNAP_STORE_SHARED` that declares the store shared."""

PRIVATE = "0"
"""The value of `PROVSNAP_STORE_SHARED` that keeps the store private, as
leaving it unset does."""

_CONTACT_RULE: TypeAdapter[str] = TypeAdapter(Contact)


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    """The settings of one run, each checked.

    Make it with `read_settings`, which checks each value.

    Attributes:
        contact: The contact that the identifying header carries:
            `PROVSNAP_CONTACT`, or provsnap's default when it is unset.
        ca_bundle: The file of certificates to trust as well, or `None`.
        host_locks: The host-lock directory in place of the default, or
            `None` for the default.
        store_shared: Whether the store is declared shared.
    """

    contact: str = DEFAULT_CONTACT
    ca_bundle: Path | None = None
    host_locks: Path | None = None
    store_shared: bool = False

    @property
    def default_contact(self) -> bool:
        """Whether the contact is provsnap's default, which asks for a notice."""
        return self.contact == DEFAULT_CONTACT


def read_settings(environ: Mapping[str, str]) -> Settings:
    """Read and check the settings in an environment.

    Args:
        environ: The environment's variables.

    Returns:
        The settings.

    Raises:
        SettingUnusableError: If `PROVSNAP_CONTACT` is set to a value that
            is not a contact, or `PROVSNAP_STORE_SHARED` to one other than
            `1` or `0`. The message names the variable and holds nothing of
            its value.
        HostLockUnusableError: If `PROVSNAP_HOST_LOCKS` names a path that is
            not absolute, or that holds a null character, which no path may.

    Examples:
        >>> settings = read_settings({"PROVSNAP_CONTACT": "lab@example.org"})
        >>> settings.contact, settings.default_contact, settings.store_shared
        ('lab@example.org', False, False)
        >>> read_settings({}).default_contact
        True
    """
    return Settings(
        contact=_contact(environ),
        ca_bundle=_path(environ, CA_BUNDLE_VARIABLE),
        host_locks=_host_locks(environ),
        store_shared=_store_shared(environ),
    )


def _contact(environ: Mapping[str, str]) -> str:
    value = environ.get(CONTACT_VARIABLE)
    if value is None:
        return DEFAULT_CONTACT
    try:
        _CONTACT_RULE.validate_python(value, strict=True)
    except ValidationError:
        valid = False
    else:
        valid = True
    # Raised outside the handler, so that the validation error, which holds
    # the value, is not even its context.
    if not valid:
        msg = (
            f"the contact in {CONTACT_VARIABLE} cannot be used: a contact is 1 to"
            " 128 printable ASCII characters with no parenthesis, semicolon, or"
            " backslash"
        )
        raise SettingUnusableError(msg)
    return value


def _path(environ: Mapping[str, str], variable: str) -> Path | None:
    value = environ.get(variable, "")
    return Path(value) if value else None


def _host_locks(environ: Mapping[str, str]) -> Path | None:
    directory = _path(environ, HOST_LOCKS_VARIABLE)
    if directory is None:
        return None
    if "\0" in str(directory):
        msg = (
            f"the host-lock directory in {HOST_LOCKS_VARIABLE} cannot be used: it"
            " holds a null character, which no path may"
        )
        raise HostLockUnusableError(msg)
    if not directory.is_absolute():
        msg = (
            f"the host-lock directory in {HOST_LOCKS_VARIABLE} cannot be used: it"
            " is not an absolute path, so where the host locks lie would depend"
            " on the working directory"
        )
        raise HostLockUnusableError(msg)
    return directory


def _store_shared(environ: Mapping[str, str]) -> bool:
    value = environ.get(STORE_SHARED_VARIABLE)
    if value is None or value == PRIVATE:
        return False
    if value == SHARED:
        return True
    msg = (
        f"the value of {STORE_SHARED_VARIABLE} cannot be used: it is {SHARED},"
        f" which declares the store shared, or {PRIVATE}"
    )
    raise SettingUnusableError(msg)
