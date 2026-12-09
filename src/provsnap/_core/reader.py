# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Reading a lock, which is hostile input.

Implements "Strict Reading" and "Unknown Sources and Transforms" in the lock
specification (`docs/spec/lock-v1.md`): the six steps of strict reading, in
their order. A valid lock may name a source or a transform that provsnap
does not implement, and it is refused only for the operations that need it.
ADR 0028, Lock Versioning and Strict Reading, gives the reasons for
the steps, and ADR 0027, Derivation Records, for refusing to derive again
with a transform that this release does not ship.

`read_lock` takes the bytes of a lockfile and stops at the first failure:

1. The size cap, `MAX_LOCK_SIZE`.
2. Strict UTF-8 with no byte-order mark.
3. One JSON value under RFC 8259, with no repeated key, no `NaN` or
   `Infinity`, every number an integer from 0 to 2^53 - 1 with no sign,
   fraction, or exponent, no lone surrogate, and at most 32 levels of
   nesting.
4. `lock_version` is the integer 1.
5. `snapshot_id` and `licensing_id` are the digests of the parsed
   `content` and `licensing`.
6. The whole document follows "The Lock Document" in the lock
   specification, through `validate_lock`, which checks the filename rules
   of "The Lock Document: Artifacts" last.

A lockfile is read as UTF-8 and as nothing else. Its bytes are decoded as
UTF-8 before the JSON parser sees them, and the parser is given only the
decoded text, never the bytes, from which Python's `json` would detect UTF-16
or UTF-32 by itself. So a file in UTF-16 with a byte-order mark fails the UTF-8
check, and one without fails the JSON check, on the `U+0000` that every second
byte of its ASCII text becomes. The depth of the text is tested before it is
parsed, and the length of an integer token before it is converted, so no
restriction on the JSON text can end in another failure, such as an exhausted
stack.

No value of the lock is used before its two IDs have been checked, except
to perform these steps, and nothing is ever repaired.
"""

import json
import re
from collections.abc import Iterable
from typing import cast

from provsnap._core.canonical import (
    MAX_INTEGER,
    SHOWN,
    JsonValue,
    check_string,
    decode_utf8,
    licensing_id,
    misuse,
    snapshot_id,
)
from provsnap._core.errors import (
    InvalidUnicodeError,
    LicensingIdMismatchError,
    LockEncodingError,
    LockJsonError,
    LockStructureError,
    LockTooLargeError,
    NestingTooDeepError,
    SnapshotIdMismatchError,
    UnknownSourceError,
    UnknownTransformError,
    UnsupportedLockVersionError,
)
from provsnap._core.json_text import check_text_depth
from provsnap._core.lock import LOCK_VERSION, Lock, validate_lock

MAX_LOCK_SIZE = 64 * 1024 * 1024
"""The largest lockfile a reader accepts, in bytes: 64 MiB."""

_INTEGER_TOKEN = re.compile(r"0|[1-9][0-9]*", re.ASCII)
_MAX_DIGITS = len(str(MAX_INTEGER))


def read_lock(data: bytes) -> Lock:
    """Read a lockfile strictly, by the six steps of strict reading.

    Args:
        data: The bytes of the lockfile.

    Returns:
        The lock's model, whose two IDs have been checked over the parsed
        JSON value.

    Raises:
        InternalError: If `data` is not `bytes`.
        LockTooLargeError: If the file is larger than `MAX_LOCK_SIZE`.
        LockEncodingError: If it is not UTF-8, or starts with a byte-order
            mark.
        LockJsonError: If it is not JSON as strict reading restricts it.
        LockStructureError: If the value is not an object with an integer
            `lock_version`, lacks a member that the ID checks need, or
            breaks a rule of "The Lock Document" in the lock specification
            other than a filename rule.
        UnsupportedLockVersionError: If `lock_version` is an integer other
            than 1.
        SnapshotIdMismatchError: If `snapshot_id` is not the digest of
            `content`.
        LicensingIdMismatchError: If `licensing_id` is not the digest of
            `licensing`.
        UnsafeNameError: If the lock breaks no other rule, and it breaks a
            filename rule: a name that is not a filename, or two artifacts
            of one source whose names are equal after ASCII lowercasing.
    """
    value = parse_lock_text(data)
    check_lock_ids(value)
    return validate_lock(value)


def parse_lock_text(data: bytes) -> JsonValue:
    """Parse the bytes of a lockfile: its size, its UTF-8, and its JSON.

    Args:
        data: The bytes of the lockfile.

    Returns:
        The parsed JSON value, with every restriction that strict reading
        puts on JSON checked.

    Raises:
        InternalError: If `data` is not `bytes`.
        LockTooLargeError: If the file is larger than `MAX_LOCK_SIZE`.
        LockEncodingError: If it is not UTF-8, or starts with a byte-order
            mark.
        LockJsonError: If it is not one JSON value, repeats a key, holds
            `NaN` or `Infinity`, a number that is not an integer from 0
            to 2^53 - 1, or a lone surrogate, or nests more than 32 deep.
    """
    if type(data) is not bytes:
        raise misuse(data, "bytes")
    if len(data) > MAX_LOCK_SIZE:
        msg = f"the lock file has {len(data)} bytes, and the cap is {MAX_LOCK_SIZE}"
        raise LockTooLargeError(msg)
    try:
        # The text is the bytes decoded as UTF-8, and `json.loads` is given
        # only the text, so it never detects another encoding from the bytes.
        text = decode_utf8(data)
    except InvalidUnicodeError as error:
        msg = f"the lock file is not UTF-8 text: {error}"
        raise LockEncodingError(msg) from None
    try:
        check_text_depth(text)
    except NestingTooDeepError as error:
        raise LockJsonError(str(error)) from None
    try:
        value = cast(
            # The type is for the type checker; cast returns its value unchanged.
            "JsonValue",  # pragma: no mutate
            json.loads(
                text,
                object_pairs_hook=_object,
                parse_constant=_constant,
                parse_float=_fraction,
                parse_int=_integer,
            ),
        )
    except json.JSONDecodeError as error:
        # The reader's own message and position vary between Python
        # versions, so they stay in the chained cause.
        msg = "the lock file is not one JSON value"
        raise LockJsonError(msg) from error
    _check_strings(value)
    return value


def _object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    # No key occurs twice in one object. Keys are compared after their escapes
    # are decoded, which `json` has done.
    members: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in members:
            msg = f"the key {_shown(key)!r} occurs twice in one object"
            raise LockJsonError(msg)
        members[key] = value
    return members


def _constant(token: str) -> None:
    # The tokens `NaN`, `Infinity`, and `-Infinity` are not JSON.
    msg = f"{token} is not JSON"
    raise LockJsonError(msg)


def _fraction(token: str) -> None:
    # A number is an integer token, with no fraction or exponent, even when its
    # value is integral.
    msg = f"a number in a lock is an integer, not {_shown(token)}"
    raise LockJsonError(msg)


def _integer(token: str) -> int:
    # An integer token has no sign, and is at most 2^53 - 1. The length is
    # checked first, because int() refuses text of more than 4300 digits.
    if _INTEGER_TOKEN.fullmatch(token) is None:
        msg = f"a number in a lock has no sign: {_shown(token)}"
        raise LockJsonError(msg)
    if len(token) > _MAX_DIGITS or int(token) > MAX_INTEGER:
        msg = "an integer in a lock is at most 2^53 - 1"
        raise LockJsonError(msg)
    return int(token)


def _shown(text: str) -> str:
    return text if len(text) <= SHOWN else text[:SHOWN] + "..."


def _check_strings(value: JsonValue) -> None:
    # No string and no key holds a lone surrogate once its escapes are
    # decoded.
    pending: list[JsonValue] = [value]
    try:
        while pending:
            item = pending.pop()
            if type(item) is str:
                check_string(item)
            elif type(item) is list:
                pending.extend(item)
            elif type(item) is dict:
                for key, member in item.items():
                    check_string(key)
                    pending.append(member)
    except InvalidUnicodeError as error:
        msg = f"a string of the lock file is invalid: {error}"
        raise LockJsonError(msg) from None


def check_lock_ids(value: JsonValue) -> None:
    """Check the version and both IDs of a parsed lock.

    The IDs are digests of the parsed values of `content` and
    `licensing`, never of the text of the file or of a model.

    Args:
        value: The lock, as `parse_lock_text` returns it.

    Raises:
        LockStructureError: If the value is not an object with an integer
            `lock_version`, or `content` and `licensing` are not both
            objects, or `snapshot_id` or `licensing_id` is absent.
        UnsupportedLockVersionError: If `lock_version` is an integer other
            than 1.
        SnapshotIdMismatchError: If `snapshot_id` is not a string equal to
            the digest of `content`.
        LicensingIdMismatchError: If `licensing_id` is not a string equal
            to the digest of `licensing`.
    """
    if type(value) is not dict or type(value.get("lock_version")) is not int:
        msg = "a lock is a JSON object whose lock_version is an integer"
        raise LockStructureError(msg)
    if value["lock_version"] != LOCK_VERSION:
        msg = (
            f"lock_version {value['lock_version']} is not a version that this"
            f" reader reads: only {LOCK_VERSION}"
        )
        raise UnsupportedLockVersionError(msg)
    content = value.get("content")
    licensing = value.get("licensing")
    if (
        type(content) is not dict
        or type(licensing) is not dict
        or "snapshot_id" not in value
        or "licensing_id" not in value
    ):
        msg = (
            "a lock has the objects content and licensing, and the members"
            " snapshot_id and licensing_id"
        )
        raise LockStructureError(msg)
    expected = snapshot_id(content)
    if value["snapshot_id"] != expected:
        msg = f"snapshot_id is not the digest of content, which is {expected}"
        raise SnapshotIdMismatchError(msg)
    expected = licensing_id(licensing)
    if value["licensing_id"] != expected:
        msg = f"licensing_id is not the digest of licensing, which is {expected}"
        raise LicensingIdMismatchError(msg)


def require_sources(lock: Lock, known: Iterable[str]) -> None:
    """Refuse to plan a fetch for a source that is not implemented.

    Such a lock is valid, and its stored tables can still be verified; only
    planning a fetch needs the source's adapter.

    Args:
        lock: A lock that `read_lock` accepted.
        known: The IDs of the sources whose adapters are installed.

    Raises:
        UnknownSourceError: If a source of the lock is not among them. The
            message names the first such source, in the lock's order.
    """
    installed = set(known)
    for source in lock.content.sources:
        if source.id not in installed:
            msg = f"no adapter for the source {source.id} is installed"
            raise UnknownSourceError(msg)


def require_transforms(lock: Lock, known: Iterable[tuple[str, int]]) -> None:
    """Refuse to derive again with a transform that is not implemented.

    A reader never guesses what an unknown transform, or an unknown version
    of one, means. It can still verify the stored tables against their
    roots.

    Args:
        lock: A lock that `read_lock` accepted.
        known: The ID and version of each transform that this release
            implements.

    Raises:
        UnknownTransformError: If a record set's transform is not among
            them. The message names the first such transform, in the order
            of the record sets, and the release that wrote the lock.
    """
    implemented = set(known)
    for record_set in lock.content.record_sets:
        transform = record_set.transform
        if (transform.id, transform.version) not in implemented:
            tool = lock.context.tool
            msg = (
                f"{transform.id} version {transform.version}, which made"
                f" {record_set.name}, is not implemented; the lock was written"
                f" by {tool.name} {tool.version}"
            )
            raise UnknownTransformError(msg)
