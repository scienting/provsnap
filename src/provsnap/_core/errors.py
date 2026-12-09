# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The typed errors that provsnap raises, and their exit codes.

Implements "Error Conditions" and "Exit Codes" in the lock specification
(`docs/spec/lock-v1.md`), with the error model of ADR 0013, Exit Codes and
the Error Model. Every error that provsnap raises on purpose is a
`ProvsnapError`, and every class below has two class attributes:

- `code`: a stable string that names the condition. The error conditions of
  lock version 1 use the codes that the lock specification gives them, such
  as `canonical.integer_out_of_domain`.
- `exit_code`: the process exit code when nothing more is known.

The classes form one family per process exit code, and a ninth family for
the data conditions of the lock specification:

- 1, `InternalError`: an unexpected internal error, or misuse of an internal
  function.
- 2, `UsageError`: a usage or input error.
- 3, `LicenseBlockedError`: the license gate blocked the operation.
- 4, `IntegrityError`: a hash does not match where it must.
- 5, `DriftDetectedError`: upstream no longer matches the lock.
- 6, `UpstreamError`: an upstream or network failure, after retries.
- 7, `StoreError`: a local store or environment failure.
- 130, `RunInterruptedError`: the run was interrupted.
- `DataError`: bytes or values that break a rule of lock version 1. Its exit
  code follows the origin of the input (`exit_code`): 2 for the user's input,
  6 for upstream bytes, 4 for stored bytes, and 1 for provsnap's own
  declarations. The pure core does not know the origin, so its class
  attribute is 4, and the boundary that knows the origin decides.

Each error condition of the lock specification is one class, and the table
in "Error Conditions" in the lock specification names the section that
defines it. The nineteen conditions with one exit code sit in `UsageError`,
for input that is always the user's, or in `IntegrityError`, for the two ID
mismatches and an index that disagrees with its lock; the other 23 are data
conditions. One of those is `InvalidRegistryError`: a license registry that
the user supplies is user input, and one that provsnap ships is provsnap's
own declaration, so a defect in it exits with 1.

The fourth origin, `Origin.DECLARATION`, comes before every fixed exit code.
What provsnap ships or builds itself, and then rejects under a condition of
the lock specification, is a defect in provsnap. For every condition with
that origin, `exit_code` therefore gives 1, the nineteen with one exit code
included: their codes are fixed among the first three origins only. A family
that is no condition keeps its code with every origin: an interrupt, a store
failure, an upstream failure, drift, or a license block is no defect in
provsnap.

A data error can also carry its origin, `DataError.origin`, so that it keeps
its exit code where no origin can be passed, as when it is one error among
several of a group (ADR 0070). The pure core never sets it: the code that
knows where the rejected bytes came from attaches it once, with
`DataError.attach_origin`, before the error can join a group. Where it is set,
`exit_code` must be given the same origin.

An upstream error can carry the HTTP status of the answer it reports,
`UpstreamError.status`, so that a caller can tell a missing file from a
failing host by data and not by its message. The pure core never sets it.

Beside the conditions of the lock specification, a run of `lock` or
`verify` meets six conditions of provsnap's own, `RUN_ERRORS`, each with
one family and so one exit code whatever the origin:

- Usage, exit 2: a file that the recipe names, or the lock given to
  `verify`, that is not a regular file within the size cap
  (`InputFileRefusedError`). A plan over a ceiling (`PlanOverCeilingError`,
  ADR 0062). A plugin that claims a reserved ID, or two that claim one ID
  (`PluginIdConflictError`). A plugin whose declarations break a rule of
  the adapter protocol (`PluginInvalidError`, ADR 0031).
- Integrity, exit 4: a lock whose snapshot ID is not the one that
  `verify` was told to expect (`UnexpectedSnapshotIdError`).
- Drift, exit 5: a store that lacks an item that a lock's `content`
  names, while nothing that is present mismatches (`VerifyAbsentError`).
  ADR 0070 ranks drift last, so any mismatch wins.

The store's errors, `provsnap._store.errors`, hold the two other codes that
`verify` reports for a store's table and its retrieval manifest.
"""

from enum import StrEnum
from typing import ClassVar, Self

_MIN_STATUS = 100
_MAX_STATUS = 599


class ProvsnapError(Exception):
    """The root of every error that provsnap raises on purpose.

    Attributes:
        code: The stable string that names the condition.
        exit_code: The process exit code when nothing more is known.
    """

    code: ClassVar[str] = "error"
    exit_code: ClassVar[int] = 1

    def __init__(self, message: str) -> None:
        """Create the error.

        Args:
            message: What is wrong, for a person to read.
        """
        super().__init__(message)


class Origin(StrEnum):
    """Where a rejected input came from."""

    USER_INPUT = "user_input"
    """The recipe, a file it names, a command argument, or a lockfile."""

    UPSTREAM = "upstream"
    """Bytes fetched from a source in this run."""

    STORED = "stored"
    """Bytes that a lock pins, read back from the store or a bundle."""

    DECLARATION = "provsnap"
    """What provsnap ships or builds itself, such as a built-in adapter's
    schema, its registry, or a lock it has just written. A rejection of it
    under any condition of the lock specification is a defect in provsnap,
    with exit code 1, even for a condition whose exit code is otherwise
    fixed."""


class InternalError(ProvsnapError):
    """An unexpected internal error, or misuse of an internal function."""

    code = "internal"
    exit_code = 1


class UsageError(ProvsnapError):
    """A usage or input error: the user's input breaks a rule of provsnap."""

    code = "usage"
    exit_code = 2


class LicenseBlockedError(ProvsnapError):
    """The license gate blocked the operation."""

    code = "license_blocked"
    exit_code = 3


class IntegrityError(ProvsnapError):
    """A hash does not match where it must."""

    code = "integrity"
    exit_code = 4


class DriftDetectedError(ProvsnapError):
    """Upstream no longer matches the lock, or a bundle is partial."""

    code = "drift"
    exit_code = 5


class UpstreamError(ProvsnapError):
    """An upstream or network failure, after retries.

    It may carry the HTTP status of the answer that it reports, as data, so
    that a caller can tell a file the host does not have from a host that
    fails without reading the message. The pure core never sets one.
    """

    code = "upstream"
    exit_code = 6

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Create the error.

        Args:
            message: What is wrong, for a person to read.
            status: The HTTP status of the answer that the error reports, or
                `None`.

        Raises:
            InternalError: If `status` is neither `None` nor an `int` from 100
                to 599.
        """
        if status is not None and (
            type(status) is not int or not _MIN_STATUS <= status <= _MAX_STATUS
        ):
            msg = "an upstream error's status is an int from 100 to 599, or None"
            raise InternalError(msg)
        super().__init__(message)
        self._status = status

    @property
    def status(self) -> int | None:
        """The HTTP status of the answer that the error reports, or `None`."""
        return self._status


class StoreError(ProvsnapError):
    """A local store or environment failure, such as a full disk."""

    code = "store"
    exit_code = 7


class RunInterruptedError(ProvsnapError):
    """The run was interrupted, as by Ctrl-C in a terminal."""

    code = "interrupted"
    exit_code = 130


class DataError(ProvsnapError):
    """Data that breaks a rule of lock version 1.

    The exit code follows the origin of the data; see `exit_code`. Without an
    origin it is 4, because data that the pure core checks is most often
    data that a lock pins.

    The error starts with no origin, and the pure core never gives it one.
    The code that knows where the data came from attaches the origin once,
    before the error can join a group of errors, where no origin can be
    passed to `exit_code` and the attribute alone decides (ADR 0070).
    """

    code = "data"
    exit_code = 4

    def __init__(self, message: str) -> None:
        """Create the error, with no origin.

        Args:
            message: What is wrong, for a person to read.
        """
        super().__init__(message)
        self._origin: Origin | None = None

    @property
    def origin(self) -> Origin | None:
        """Where the rejected data came from, or `None` until that is known."""
        return self._origin

    def attach_origin(self, origin: Origin) -> Self:
        """Record where the rejected data came from.

        Attaching the origin that the error already carries changes nothing,
        so a boundary may attach it without knowing whether an inner one did.

        Args:
            origin: Where the rejected data came from.

        Returns:
            This error, so that a boundary can write
            `raise error.attach_origin(Origin.UPSTREAM)`.

        Raises:
            InternalError: If `origin` is not an `Origin`, or the error
                already carries another origin.
        """
        if type(origin) is not Origin:
            msg = "attach_origin takes an Origin"
            raise InternalError(msg)
        if self._origin is not None and self._origin is not origin:
            msg = (
                f"a data error from {self._origin.value} cannot be given the"
                f" origin {origin.value}"
            )
            raise InternalError(msg)
        self._origin = origin
        return self


_DATA_EXIT_CODES = {
    Origin.USER_INPUT: 2,
    Origin.UPSTREAM: 6,
    Origin.STORED: 4,
    Origin.DECLARATION: 1,
}


def exit_code(error: ProvsnapError, origin: Origin) -> int:
    """Return the exit code of an error whose input came from `origin`.

    A data error exits by its origin. Any other condition of the lock
    specification exits with 1 when the input is what provsnap ships or
    builds itself, `Origin.DECLARATION`, because its rejection is a defect,
    and otherwise with the exit code of its family. An error that
    is no condition, such as an interrupt or a store failure, keeps the exit
    code of its family whatever the origin.

    A data error that carries its origin must be given that origin, so that
    the attribute and the argument cannot disagree; one that carries none
    exits by the argument alone.

    Args:
        error: The error.
        origin: Where the rejected input came from.

    Returns:
        The process exit code.

    Raises:
        InternalError: If `error` is not a `ProvsnapError` or `origin` is
            not an `Origin`, or if `error` is a data error that carries
            another origin.
    """
    if not isinstance(error, ProvsnapError) or type(origin) is not Origin:
        msg = "exit_code takes a ProvsnapError and an Origin"
        raise InternalError(msg)
    if isinstance(error, DataError):
        if error.origin is not None and error.origin is not origin:
            msg = (
                f"exit_code was given the origin {origin.value} for a data error"
                f" from {error.origin.value}"
            )
            raise InternalError(msg)
        return _DATA_EXIT_CODES[origin]
    if origin is Origin.DECLARATION and isinstance(error, _CONDITION_TYPES):
        return InternalError.exit_code
    return error.exit_code


class IntegerOutOfDomainError(DataError):
    """An integer lies outside its domain."""

    code = "canonical.integer_out_of_domain"


class FloatNotFiniteError(DataError):
    """A `float64` is NaN or an infinity, or rounds to one."""

    code = "canonical.float_not_finite"


class InvalidUnicodeError(DataError):
    """Text holds a surrogate, or bytes are not UTF-8."""

    code = "canonical.invalid_unicode"


class TypeMismatchError(DataError):
    """A value does not fit the type it must have."""

    code = "canonical.type_mismatch"


class NullNotAllowedError(DataError):
    """A null where none may be: a non-nullable column or a list."""

    code = "canonical.null_not_allowed"


class DateOutOfRangeError(DataError):
    """A `date32` value lies outside 0001-01-01 to 9999-12-31."""

    code = "canonical.date_out_of_range"


class DuplicateKeyError(DataError):
    """An object in a nested payload has one key twice."""

    code = "canonical.duplicate_key"


class NestingTooDeepError(DataError):
    """JSON nests more than 32 deep."""

    code = "canonical.nesting_too_deep"


class MissingSchemaError(DataError):
    """A record set has no schema description."""

    code = "schema.missing"


class InvalidColumnNameError(DataError):
    """A column name breaks the grammar or is reserved."""

    code = "schema.invalid_name"


class DuplicateColumnNameError(DataError):
    """Two columns share a name."""

    code = "schema.duplicate_name"


class InvalidFieldError(DataError):
    """A field has an unknown type or role, or wrong attributes."""

    code = "schema.invalid_field"


class RoleRuleError(DataError):
    """A schema description breaks a role rule."""

    code = "schema.role_rule"


class InvalidRecordIdError(DataError):
    """An `_id` breaks its grammar."""

    code = "record.invalid_id"


class DuplicateRecordIdError(DataError):
    """Two records of one record set share an `_id`."""

    code = "record.duplicate_id"


class ColumnMismatchError(DataError):
    """A record lacks a described column or has an undescribed one."""

    code = "record.column_mismatch"


class InvalidRecordValueError(DataError):
    """A value breaks a rule tied to its column."""

    code = "record.invalid_value"


class UnsortedIndexError(DataError):
    """A stored index is not in ascending `_id` byte order."""

    code = "index.unsorted"


class IndexLockMismatchError(IntegrityError):
    """An index disagrees with its lock: its count or a root."""

    code = "index.lock_mismatch"


class InvalidDateError(DataError):
    """A date string is malformed or impossible, or disagrees with its precision."""

    code = "date.invalid"


class InvalidWindowError(UsageError):
    """A window has no bound, or `since` is not before `before`."""

    code = "date.invalid_window"


class InvalidSequenceCharacterError(DataError):
    """A sequence holds a byte that is not an ASCII letter or ASCII whitespace."""

    code = "sequence.invalid_character"


class EmptySequenceError(DataError):
    """A sequence holds no letter."""

    code = "sequence.empty"


class InvalidGzipError(DataError):
    """A gzip file is truncated, corrupt, or followed by other data."""

    code = "artifact.gzip_invalid"


class RecipeTooLargeError(UsageError):
    """A recipe file exceeds the size cap."""

    code = "recipe.too_large"


class InvalidSelectionIdError(UsageError):
    """A selection ID breaks its source's grammar or range."""

    code = "recipe.invalid_id"


class InvalidRecipeNameError(UsageError):
    """A recipe's name or version breaks its pattern."""

    code = "recipe.invalid_name"


class DuplicateSourceError(UsageError):
    """A recipe names one source ID twice."""

    code = "recipe.duplicate_source"


class InvalidPinError(UsageError):
    """A recipe's `as_of` and `release` do not fit the source."""

    code = "recipe.invalid_pin"


class InvalidSelectionError(UsageError):
    """A selection names what its source lacks, or combines parts wrongly."""

    code = "recipe.invalid_selection"


class InvalidRecipeError(UsageError):
    """A recipe is not TOML 1.0.0, or breaks the recipe model.

    Under ADR 0014, Recipes Are TOML, a recipe breaks the model when a key is
    unknown or absent, or a value has the wrong TOML type, such as an
    unquoted release. The recipe model is provsnap's, and it also breaks
    when a value breaks a rule that the model sets for itself. One such rule
    is that the path of a file that a recipe names, such as `ids_file`,
    cannot lead out of the recipe's directory. A value of the right type that
    breaks a rule of "Recipe Normalization" in the lock specification has
    that rule's condition instead.
    """

    code = "recipe.invalid_structure"


class InvalidRegistryError(DataError):
    """A license registry breaks a rule of the lock specification or of its format.

    The rules of "`licensing`" in the lock specification reject a malformed
    rule, two rules that can match the same key, two license IDs that differ
    only in letter case, and a rule without its citation. A registry file must
    also be UTF-8 TOML 1.0.0. A data condition: 2 for a registry that the
    user supplies, `Origin.USER_INPUT`, and 1 for the one that provsnap
    ships, `Origin.DECLARATION`, whose defect is provsnap's.
    """

    code = "registry.invalid"


class LockTooLargeError(UsageError):
    """A lockfile exceeds the size cap."""

    code = "lock.too_large"


class LockEncodingError(UsageError):
    """A lockfile is not UTF-8, or starts with a byte-order mark."""

    code = "lock.invalid_encoding"


class LockJsonError(UsageError):
    """A lockfile is not JSON within the restrictions of a strict reading."""

    code = "lock.invalid_json"


class UnsupportedLockVersionError(UsageError):
    """`lock_version` is an integer other than 1."""

    code = "lock.unsupported_version"


class SnapshotIdMismatchError(IntegrityError):
    """`snapshot_id` is not the digest of `content`."""

    code = "lock.snapshot_id_mismatch"


class LicensingIdMismatchError(IntegrityError):
    """`licensing_id` is not the digest of `licensing`."""

    code = "lock.licensing_id_mismatch"


class LockStructureError(UsageError):
    """A lock breaks a rule of its structure, other than a filename rule."""

    code = "lock.invalid_structure"


class UnsafeNameError(UsageError):
    """A lock breaks a filename rule.

    An artifact's `name`, or the `name` of the retrieval manifest, is a string
    that is not a filename, or two artifacts of one source have names that are
    equal after ASCII lowercasing.
    """

    code = "lock.unsafe_name"


class UnknownSourceError(UsageError):
    """An operation needs a source that provsnap does not implement."""

    code = "lock.unknown_source"


class UnknownTransformError(UsageError):
    """An operation needs a transform, or a version of one, that provsnap lacks."""

    code = "lock.unknown_transform"


CONDITIONS: dict[str, type[ProvsnapError]] = {
    condition.code: condition
    for condition in (
        IntegerOutOfDomainError,
        FloatNotFiniteError,
        InvalidUnicodeError,
        TypeMismatchError,
        NullNotAllowedError,
        DateOutOfRangeError,
        DuplicateKeyError,
        NestingTooDeepError,
        MissingSchemaError,
        InvalidColumnNameError,
        DuplicateColumnNameError,
        InvalidFieldError,
        RoleRuleError,
        InvalidRecordIdError,
        DuplicateRecordIdError,
        ColumnMismatchError,
        InvalidRecordValueError,
        UnsortedIndexError,
        IndexLockMismatchError,
        InvalidDateError,
        InvalidWindowError,
        InvalidSequenceCharacterError,
        EmptySequenceError,
        InvalidGzipError,
        RecipeTooLargeError,
        InvalidSelectionIdError,
        InvalidRecipeNameError,
        DuplicateSourceError,
        InvalidPinError,
        InvalidSelectionError,
        InvalidRecipeError,
        InvalidRegistryError,
        LockTooLargeError,
        LockEncodingError,
        LockJsonError,
        UnsupportedLockVersionError,
        SnapshotIdMismatchError,
        LicensingIdMismatchError,
        LockStructureError,
        UnsafeNameError,
        UnknownSourceError,
        UnknownTransformError,
    )
}
"""Each of the 42 error conditions of the lock specification, by its code."""

_CONDITION_TYPES = tuple(CONDITIONS.values())


class InputFileRefusedError(UsageError):
    """A file that the recipe names, or the lock given to `verify`, is refused.

    A link at any component of its path, a FIFO, a device, a directory, or a
    file over the size cap is never read. The message names the path as the
    user wrote it, and never a byte of the file.
    """

    code = "input.file_refused"


class PlanOverCeilingError(UsageError):
    """A run's plans exceed a request ceiling or the byte ceiling (ADR 0062).

    The planner refuses them before any planned request is sent. The message
    names each host over its ceiling, with its count and its ceiling, or the
    bytes.
    """

    code = "plan.over_ceiling"


class PluginIdConflictError(UsageError):
    """A plugin claims a reserved source ID, or two plugins claim one ID.

    The IDs of the built-in adapters are reserved, and no ID may have two
    adapters (ADR 0031). The message names the ID and the distributions.
    """

    code = "plugin.id_conflict"


class PluginInvalidError(UsageError):
    """A plugin's declarations, or its plan, break a rule of the adapter protocol.

    The same in a built-in adapter is a defect in provsnap, which its caller
    raises as an `InternalError` instead (ADR 0031).
    """

    code = "plugin.invalid"


class UnexpectedSnapshotIdError(IntegrityError):
    """A lock's snapshot ID is not the one that `verify` was told to expect."""

    code = "verify.unexpected_id"


class VerifyAbsentError(DriftDetectedError):
    """The store lacks an item that a lock's `content` names, and nothing mismatches.

    A pinned artifact or a record set's table that is missing from the store
    is absent, while one that is present and differs is an integrity failure,
    which ADR 0070 ranks first.
    """

    code = "verify.absent"


RUN_ERRORS: dict[str, type[ProvsnapError]] = {
    error.code: error
    for error in (
        InputFileRefusedError,
        PlanOverCeilingError,
        PluginIdConflictError,
        PluginInvalidError,
        UnexpectedSnapshotIdError,
        VerifyAbsentError,
    )
}
"""Each of the six conditions of provsnap's own that a run meets, by its code."""
