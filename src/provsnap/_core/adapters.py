# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The value types that a source adapter exchanges, and the checks of its declarations.

ADR 0031, The Adapter Protocol and Plugin Loading, gives every source one
adapter, which declares what it is as class attributes and works through four
methods. The protocols themselves, `SourceAdapter` and `AdapterContext`, are
in `provsnap._ports`, which imports the network edge. The pure core may not
import that module, so the values that cross the protocol live here, where the
core can check them. `provsnap._ports` exports the same objects again.

**The declarations.**
An adapter class declares six attributes, which `check_declarations` checks:

- `id`: its source ID, as "Sources and Pins" in the lock specification
  writes one.
- `hosts`: a tuple of the origins it may reach, distinct, each
  `https://<host>` or `https://<host>:<port>`, or `()` for a local or
  non-HTTP adapter. This module checks that form and
  compares hosts as exact strings; the engine checks that each is the
  canonical text of an origin, as `provsnap._net.urls` writes it, so that
  `https://Example.org` and an explicit port 443 are refused there.
- `normalize_version`: the version of its transform, an integer of at least 1
  ("The Derivation Record" in the lock specification).
- `record_sets`: each full record-set name, `<id>.<short name>`, with its
  `RecordSetDeclaration`.
- `selection`: the `SelectionRule` by which the core normalizes a recipe's
  selection of the source, or `None` for the three sources whose normalization
  "Recipe Normalization" in the lock specification fixes.
- `ceilings`: the `Ceilings` of its hosts' requests and of a run's bytes
  (ADR 0062).

A record set's declaration gives its Arrow schema and each column's role,
with the members that "Field Attributes" in the lock specification requires
for it. It also gives its hashed columns, its `_id` prefix, its tier, its
inputs, and the column whose values answer the selection's IDs. Its schema
description is derived from that
by `provsnap._core.arrow_types.describe_schema`, so a declaration that a
reader of the lock would refuse is refused when it is made.

**The values of a run.**
`plan` returns a `Plan`: the requests that it plans, and the requested IDs that
it already knows to be missing, each with a `MissingReason` of "`select`" in the
lock specification. `fetch` returns one `Retrieved` for each planned request,
and `normalize` reads them. `ResponseClass` and `ContentEncoding` are the
response classes and content encodings of the network edge (ADR 0064, ADR
0032), defined here so that a planned request and a retrieved artifact can
name them.

**Errors.**
What a plugin declares or plans against these rules is a
`PluginInvalidError`, a usage error, exit 2; the engine raises the same in a
built-in adapter as an `InternalError`, a defect in provsnap (ADR 0031). A
`Retrieved` is made by provsnap's own contexts only, so a wrong one is an
`InternalError` from the start. No message echoes a value that broke a rule,
because a plugin's values are text that no rule has accepted.

This module imports pyarrow for the declared schemas.
"""

import re
import string
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, override

import pyarrow as pa

from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import MAX_INTEGER, JsonValue, is_digest_string
from provsnap._core.dates import DateBound, Excluded
from provsnap._core.derivation import INPUTS, TIERS, Inputs, Tier
from provsnap._core.errors import (
    InternalError,
    PluginIdConflictError,
    PluginInvalidError,
    ProvsnapError,
)
from provsnap._core.model import (
    FILE_NAME_PATTERN,
    NOT_FILE_NAMES,
    SHORT_NAME_PATTERN,
    SOURCE_ID_PATTERN,
)
from provsnap._core.pubchem import PubchemAccounting
from provsnap._core.records import MAX_RECORD_ID_LENGTH
from provsnap._core.schema import (
    DESCRIBED_RESERVED_COLUMNS,
    RECORD_SET_NAME,
    ROLES,
    Schema,
)
from provsnap._core.selection import BUILT_IN_SOURCES, MISSING_REASONS, MissingReason

__all__ = [
    "INPUTS",
    "LOCK_SPECIFIED_SOURCES",
    "MISSING_REASONS",
    "RESERVED_IDS",
    "SELECTION_PARTS",
    "TIERS",
    "AdapterDeclarations",
    "Ceilings",
    "ColumnRole",
    "ContentEncoding",
    "Inputs",
    "MissingReason",
    "Plan",
    "PlannedRequest",
    "RecordSetDeclaration",
    "ResponseClass",
    "Retrieved",
    "SelectionPart",
    "SelectionRule",
    "Tier",
    "check_declarations",
    "check_plugin_claims",
    "is_host",
    "with_record_sets",
]


class ResponseClass(StrEnum):
    """What a response is, which sets its caps and its encoding (ADR 0064)."""

    API = "api"
    """A response from an API, read whole under the policy's caps."""

    FILE = "file"
    """A file download, streamed under a cap that its caller passes."""


class ContentEncoding(StrEnum):
    """The content encodings that a transport hands on, as served (ADR 0032)."""

    IDENTITY = "identity"
    """No encoding: the header was absent or named `identity`."""

    GZIP = "gzip"
    """The gzip encoding, which only a request that asked for it may receive."""


SelectionPart = Literal["ids", "ids_file", "record_sets", "window", "options"]
"""A part of a recipe's selection that a `SelectionRule` may take."""

SELECTION_PARTS = ("ids", "ids_file", "record_sets", "window", "options")
"""The values of `SelectionPart`."""

LOCK_SPECIFIED_SOURCES = frozenset(BUILT_IN_SOURCES)
"""The sources whose normalization the lock specification fixes, and which
declare no selection rule."""

RESERVED_IDS = LOCK_SPECIFIED_SOURCES | {"fixture", "huggingface"}
"""The source IDs of provsnap's built-in adapters, which no plugin may claim.

The fixture and Hugging Face Hub adapters ship with provsnap, and the three
lock-specified providers' adapters are reserved by name (ADR 0031, ADR 0097).
"""

_SOURCE_ID = re.compile(SOURCE_ID_PATTERN, re.ASCII)
_SHORT_NAME = re.compile(SHORT_NAME_PATTERN, re.ASCII)
_FILE_NAME = re.compile(FILE_NAME_PATTERN, re.ASCII)
_HEADER_VALUE = re.compile(r"[\x21-\x7e](?:[\t\x20-\x7e]*[\x21-\x7e])?", re.ASCII)
# The form of a host's text: `https://`, dotted labels of lowercase letters,
# digits, and inner hyphens, and a port without a leading zero. Lengths, the
# port's range, address forms, and the default port are the canonical check's,
# which the engine runs with the network edge's own rules.
_HOST = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
    r"(?::[1-9][0-9]*)?",
    re.ASCII,
)
_ID_PREFIX = re.compile(r"[a-z0-9][a-z0-9._-]*", re.ASCII)
# The longest prefix that leaves room for the colon and one character of a
# local part within the longest `_id`.
_MAX_ID_PREFIX_LENGTH = MAX_RECORD_ID_LENGTH - 2
_INLINE_FLAGS = re.compile(r"\(\?[aiLmsux-]+[:)]", re.ASCII)
_ID_PARTS = frozenset({"ids", "ids_file"})
_MEMBERS = (
    "unit",
    "method",
    "basis",
    "bound",
    "accession",
    "ref_to",
    "digest_of",
    "molecule_type_column",
)
_MEMBER_RULES = {
    "unit": "a non-empty string",
    "method": "a non-empty string",
    "basis": "a non-empty string",
    "bound": "exact or lower_bound",
    "accession": "a bool",
    "ref_to": "a record-set name",
    "digest_of": "a non-empty string",
    "molecule_type_column": "a non-empty string",
}
_BOUNDS = tuple(bound.value for bound in DateBound)
_DECLARATIONS = (
    "id",
    "hosts",
    "normalize_version",
    "record_sets",
    "selection",
    "ceilings",
)
_ABSENT = object()
# Folds ASCII letters only, as "Artifacts" in the lock specification compares
# the names of a source's artifacts.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _is_count(value: object) -> bool:
    # An integer, never a `bool`, within the lock's integer domain.
    return type(value) is int and 0 <= value <= MAX_INTEGER


def is_host(text: object) -> bool:
    """Say whether a declared host has the form of an origin's text.

    Args:
        text: The declared host.

    Returns:
        Whether it is a string `https://<host>` or `https://<host>:<port>`,
        with a host of dotted lowercase labels and a port written without a
        leading zero. The engine then checks that it is canonical.

    Examples:
        >>> is_host("https://fixtures.provsnap.invalid")
        True
        >>> is_host("https://Example.org")
        False
    """
    return type(text) is str and _HOST.fullmatch(text) is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class ColumnRole:
    """A column's role, with the members that the role requires.

    "Field Attributes" and "Roles" in the lock specification name the members
    of each role: `unit` and `method` for `property`; `basis`, `bound`, and
    `accession` for `date.public`; `basis` and `bound` for `date.deposited`
    and `date.modified`; `ref_to` for `ref`; `digest_of` and
    `molecule_type_column` for `sequence.digest`; none for any other role.
    A role's members are given, and no other.

    Attributes:
        role: The role, one of the closed vocabulary.
        unit: The unit of a `property`, a nonempty string.
        method: How a `property` was measured or computed, a nonempty string.
        basis: The data field that a date comes from, a nonempty string.
        bound: Whether a date is `exact` or a `lower_bound`, as a string or a
            `DateBound`, which is kept as its string.
        accession: Whether a `date.public` is the date of accession.
        ref_to: The record-set name that a `ref` names.
        digest_of: The column that a `sequence.digest` hashes.
        molecule_type_column: The column that holds the molecule type that a
            `sequence.digest` hashes with.
    """

    role: str
    unit: str | None = None
    method: str | None = None
    basis: str | None = None
    bound: str | None = None
    accession: bool | None = None
    ref_to: str | None = None
    digest_of: str | None = None
    molecule_type_column: str | None = None

    def __post_init__(self) -> None:
        """Check the role and its members.

        Raises:
            PluginInvalidError: If the role is not one of the vocabulary, a
                member that the role requires is missing or of the wrong
                kind, or a member that it does not take is given.
        """
        if type(self.role) is not str or self.role not in ROLES:
            msg = "a column's role is one of the roles of the lock specification"
            raise PluginInvalidError(msg)
        members = ROLES[self.role].members
        for name in _MEMBERS:
            value = getattr(self, name)
            if name not in members:
                if value is not None:
                    msg = f"the role {self.role} takes no member {name}"
                    raise PluginInvalidError(msg)
            elif not _is_member(name, value):
                msg = f"the role {self.role} needs {name}, {_MEMBER_RULES[name]}"
                raise PluginInvalidError(msg)
        if self.bound is not None:
            # A `DateBound` is kept as its plain string, as JSON holds it.
            object.__setattr__(self, "bound", DateBound(self.bound).value)

    def description(self) -> dict[str, JsonValue]:
        """Return the role's part of a field of a schema description.

        Returns:
            `role` and each member that the role takes, as a field of a
            schema description holds them.
        """
        members = ROLES[self.role].members
        entry: dict[str, JsonValue] = {"role": self.role}
        for name in _MEMBERS:
            if name in members:
                entry[name] = getattr(self, name)
        return entry


def _is_member(name: str, value: object) -> bool:
    if name == "accession":
        return type(value) is bool
    if name == "bound":
        return isinstance(value, str) and value in _BOUNDS
    if name == "ref_to":
        return type(value) is str and RECORD_SET_NAME.fullmatch(value) is not None
    return type(value) is str and value != ""


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetDeclaration:
    """What an adapter declares about one of its record sets.

    Its schema description is derived when it is made, so a declaration that
    a reader of the lock would refuse is never made.

    Attributes:
        schema: The record set's Arrow schema: `_id`, `_public_on`, and
            `_public_precision`, and the adapter's own columns, and no other
            reserved column, which the engine adds.
        roles: Each column that has a role, with its `ColumnRole`; a column
            not named has no role. `_id` has the role `key`, and `_public_on`
            the role `date.public`.
        hashed: The columns that enter the record hash, the three reserved
            columns among them.
        id_prefix: The prefix of every `_id`, before its colon, as "The
            `_id`" in the lock specification writes one.
        tier: The record set's tier.
        inputs: Whether its inputs are `listed` or `observed`.
        selected_by: The column whose value is the selection ID that a record
            answers, or `None` when no column is.
        description: The checked schema description, derived from the other
            fields; not given.
    """

    schema: pa.Schema
    roles: Mapping[str, ColumnRole]
    hashed: frozenset[str]
    id_prefix: str
    tier: Tier
    inputs: Inputs
    selected_by: str | None
    description: Schema = field(init=False, repr=False, compare=False)

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""

    def __post_init__(self) -> None:
        """Check the fields, and derive the schema description.

        Raises:
            PluginInvalidError: If a field is of the wrong kind, or a role,
                a hashed column, or `selected_by` names no column of the
                schema. Or if a reserved column is not hashed, the prefix
                breaks its grammar, or the derived description breaks a rule
                of the lock specification. The message then names the
                condition's code, and the condition is the error's cause.
        """
        self._check_columns()
        if (
            type(self.id_prefix) is not str
            or len(self.id_prefix) > _MAX_ID_PREFIX_LENGTH
            or _ID_PREFIX.fullmatch(self.id_prefix) is None
        ):
            msg = (
                "an _id prefix is a-z or 0-9, then a-z, 0-9, ., _, or -, at most"
                f" {_MAX_ID_PREFIX_LENGTH} characters"
            )
            raise PluginInvalidError(msg)
        if type(self.tier) is not str or self.tier not in TIERS:
            msg = f"a record set's tier is one of {', '.join(TIERS)}"
            raise PluginInvalidError(msg)
        if type(self.inputs) is not str or self.inputs not in INPUTS:
            msg = f"a record set's inputs are one of {', '.join(INPUTS)}"
            raise PluginInvalidError(msg)
        if self.selected_by is not None and (
            type(self.selected_by) is not str
            or self.selected_by not in self.schema.names
        ):
            msg = "a record set's selected_by names a column of its schema, or is None"
            raise PluginInvalidError(msg)
        roles = MappingProxyType(dict(self.roles))
        object.__setattr__(self, "roles", roles)
        try:
            description = describe_schema(
                self.schema,
                {name: role.description() for name, role in roles.items()},
                self.hashed,
            )
        except ProvsnapError as error:
            # The reader's message may quote a column's name, which is the
            # plugin's text; the code names the rule, and the cause keeps the
            # rest for a developer.
            msg = (
                "a record set's schema description breaks a rule of the lock"
                f" specification: {error.code}"
            )
            raise PluginInvalidError(msg) from error
        object.__setattr__(self, "description", description)

    def _check_columns(self) -> None:
        # The schema, and the roles and hashed columns that name its columns.
        if not isinstance(self.schema, pa.Schema):
            msg = "a record set's schema is an Arrow schema"
            raise PluginInvalidError(msg)
        columns = frozenset(self.schema.names)
        if not isinstance(self.roles, Mapping) or not all(
            type(name) is str and type(role) is ColumnRole
            for name, role in self.roles.items()
        ):
            msg = "a record set's roles map column names to ColumnRole"
            raise PluginInvalidError(msg)
        if not set(self.roles) <= columns:
            msg = "a record set's roles name a column that its schema lacks"
            raise PluginInvalidError(msg)
        if type(self.hashed) is not frozenset or not self.hashed <= columns:
            msg = "a record set's hashed columns are a frozenset of its columns"
            raise PluginInvalidError(msg)
        if not self.hashed >= set(DESCRIBED_RESERVED_COLUMNS):
            msg = "_id, _public_on, and _public_precision are hashed"
            raise PluginInvalidError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectionRule:
    """How the core normalizes a recipe's selection of a source.

    The core applies the general rules of "Recipe Normalization" in the lock
    specification. The IDs are checked against the pattern, deduplicated, and
    sorted in byte order. The record sets are checked against the declared
    names, deduplicated, sorted, and defaulted. When `window` is in `parts`,
    `[source.select.public]` is normalized to `window`; when `options` is in
    `parts`, `[source.select.options]` is checked against the lock's general
    JSON rules. Any part that the rule does not take is refused.

    Attributes:
        parts: The parts of a recipe's selection that the source takes.
        id_pattern: When the source takes IDs, by `ids` or `ids_file`, the
            pattern that an ID matches whole: ASCII, anchored with `^` and
            `$`, with no inline flag, so that no case is folded; otherwise
            `None`.
        default_record_sets: The short names of the record sets selected when
            the recipe names none, at least one.
    """

    parts: frozenset[SelectionPart]
    id_pattern: str | None
    default_record_sets: frozenset[str]
    _compiled: re.Pattern[str] | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            PluginInvalidError: If a part is not one of `SELECTION_PARTS`,
                or the pattern is given exactly when no ID part is taken. Or
                if the pattern is not anchored ASCII without inline flags or
                does not compile, or the defaults are not one short name or
                more.
        """
        if type(self.parts) is not frozenset or not all(
            type(part) is str and part in SELECTION_PARTS for part in self.parts
        ):
            msg = (
                "a selection rule's parts are a frozenset of"
                f" {', '.join(SELECTION_PARTS)}"
            )
            raise PluginInvalidError(msg)
        takes_ids = bool(self.parts & _ID_PARTS)
        if takes_ids != (self.id_pattern is not None):
            msg = (
                "a selection rule has an ID pattern exactly when it takes ids or"
                " ids_file"
            )
            raise PluginInvalidError(msg)
        compiled = None if self.id_pattern is None else _compile(self.id_pattern)
        object.__setattr__(self, "_compiled", compiled)
        if (
            type(self.default_record_sets) is not frozenset
            or not self.default_record_sets
            or not all(
                type(name) is str and _SHORT_NAME.fullmatch(name) is not None
                for name in self.default_record_sets
            )
        ):
            msg = (
                "a selection rule's default record sets are a frozenset of one"
                " short name or more"
            )
            raise PluginInvalidError(msg)

    def matches(self, token: str) -> bool:
        """Say whether a token is an ID of the source.

        Args:
            token: The token, as the recipe or its ID file gives it.

        Returns:
            Whether the rule takes IDs and the token matches its pattern
            whole, with no case folded.
        """
        if self._compiled is None:
            return False
        return self._compiled.fullmatch(token) is not None


def _compile(pattern: object) -> re.Pattern[str]:
    # The pattern compiled with `re.ASCII`, so that `\d`, `\w`, and `\s`
    # match ASCII characters only.
    if (
        type(pattern) is not str
        or not pattern.isascii()
        or not pattern.startswith("^")
        or not pattern.endswith("$")
        or _INLINE_FLAGS.search(pattern) is not None
    ):
        msg = (
            "an ID pattern is ASCII, starts with ^, ends with $, and has no inline flag"
        )
        raise PluginInvalidError(msg)
    try:
        return re.compile(pattern, re.ASCII)
    except re.error:
        msg = "an ID pattern does not compile as a regular expression"
        raise PluginInvalidError(msg) from None


@dataclass(frozen=True, slots=True, kw_only=True)
class Ceilings:
    """The ceilings that bound a run of one adapter (ADR 0062).

    A flag of `lock` may set either for a run, above or below the declared
    value.

    Attributes:
        max_requests: For each declared host, the most requests that a run
            may send it.
        max_bytes: The most bytes that a run's file downloads may declare.
    """

    max_requests: Mapping[str, int]
    max_bytes: int

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""

    def __post_init__(self) -> None:
        """Check the fields, and keep a read-only copy of the hosts' ceilings.

        Raises:
            PluginInvalidError: If a host is not of a host's form, or a
                ceiling is not an integer from 0 to 2**53 - 1.
        """
        if not isinstance(self.max_requests, Mapping) or not all(
            is_host(host) and _is_count(ceiling)
            for host, ceiling in self.max_requests.items()
        ):
            msg = f"a request ceiling maps a host to an integer from 0 to {MAX_INTEGER}"
            raise PluginInvalidError(msg)
        if not _is_count(self.max_bytes):
            msg = f"a byte ceiling is an integer from 0 to {MAX_INTEGER}"
            raise PluginInvalidError(msg)
        object.__setattr__(
            self, "max_requests", MappingProxyType(dict(self.max_requests))
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class PlannedRequest:
    """One request of a plan.

    Its `repr` shows no URL: the core cannot redact one, and a URL in clear
    may hold a query value that is the user's.

    Attributes:
        url: The URL, `https://` and the rest, which the engine parses and
            checks by the URL rules before anything is sent.
        response_class: Whether the response is read whole as an API
            response or downloaded as a file.
        normalized: Whether `normalize` is called with what the request
            retrieves.
        size: The bytes that the file is declared to have, or `None` when its
            size is unknown.
        unpacked: The bytes that the file takes once unpacked, which the
            store's preflight adds; zero when nothing is unpacked.
        artifact: The filename of a pinned artifact ("Artifacts" in the lock
            specification), or `None` for an observed response.
        body: The body bytes of a read-only POST API request, or `None` for
            GET (ADR 0093). Allowed only when `response_class` is `api`.
        content_type: The `Content-Type` header value sent with `body`, or
            `None`; allowed only when `body` is given.
        record_sets: The full record-set names that receive this pinned
            artifact as a listed input, or `None` for every `listed` record
            set of the source; allowed only when `artifact` is given.
    """

    url: str
    response_class: ResponseClass
    normalized: bool
    size: int | None = None
    unpacked: int = 0
    artifact: str | None = None
    body: bytes | None = None
    content_type: str | None = None
    record_sets: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            PluginInvalidError: If the URL is not a string that starts with
                `https://`, the response class is not a `ResponseClass`,
                `normalized` is not a `bool`, a size is not an integer from 0
                to 2**53 - 1, or the artifact's name is not a filename. Or if
                `body`, `content_type`, or `record_sets` breaks its rule.
        """
        if type(self.url) is not str or not self.url.startswith("https://"):
            msg = "a planned request's URL is a string that starts with https://"
            raise PluginInvalidError(msg)
        if type(self.response_class) is not ResponseClass:
            msg = "a planned request's response class is a ResponseClass"
            raise PluginInvalidError(msg)
        if type(self.normalized) is not bool:
            msg = "a planned request's normalized flag is a bool"
            raise PluginInvalidError(msg)
        if self.size is not None and not _is_count(self.size):
            msg = (
                "a planned request's size is None or an integer from 0 to"
                f" {MAX_INTEGER}"
            )
            raise PluginInvalidError(msg)
        if not _is_count(self.unpacked):
            msg = (
                "a planned request's unpacked size is an integer from 0 to"
                f" {MAX_INTEGER}"
            )
            raise PluginInvalidError(msg)
        if self.artifact is not None and not _is_file_name(self.artifact):
            msg = "a pinned artifact's name is a filename of the lock specification"
            raise PluginInvalidError(msg)
        self._check_body()
        self._check_record_sets()

    def _check_body(self) -> None:
        if self.body is not None:
            if type(self.body) is not bytes:
                msg = "a planned request's body is bytes or None"
                raise PluginInvalidError(msg)
            if self.response_class is not ResponseClass.API:
                msg = "only an api planned request may carry a body"
                raise PluginInvalidError(msg)
        if self.content_type is not None:
            if self.body is None:
                msg = "a planned request's content_type is given only with a body"
                raise PluginInvalidError(msg)
            if (
                type(self.content_type) is not str
                or _HEADER_VALUE.fullmatch(self.content_type) is None
            ):
                msg = (
                    "a planned request's content_type is a non-empty ASCII header value"
                )
                raise PluginInvalidError(msg)

    def _check_record_sets(self) -> None:
        if self.record_sets is None:
            return
        if self.artifact is None:
            msg = "a planned request's record_sets is given only for a pinned artifact"
            raise PluginInvalidError(msg)
        if (
            type(self.record_sets) is not tuple
            or not self.record_sets
            or not all(
                type(name) is str and RECORD_SET_NAME.fullmatch(name) is not None
                for name in self.record_sets
            )
            or len(set(self.record_sets)) != len(self.record_sets)
        ):
            msg = (
                "a planned request's record_sets is a non-empty tuple of distinct"
                " record-set names"
            )
            raise PluginInvalidError(msg)

    @override
    def __repr__(self) -> str:
        """Show the request without its URL or body bytes.

        Returns:
            The class name, the response class, whether it is normalized, its
            sizes, the artifact's name, and optional body length or record sets.
        """
        extra = ""
        if self.body is not None:
            extra += f", body={len(self.body)} bytes"
        if self.record_sets is not None:
            extra += f", record_sets={self.record_sets!r}"
        return (
            f"PlannedRequest({self.response_class}, normalized={self.normalized},"
            f" size={self.size}, unpacked={self.unpacked},"
            f" artifact={self.artifact!r}{extra})"
        )


def _is_file_name(name: object) -> bool:
    return (
        type(name) is str
        and _FILE_NAME.fullmatch(name) is not None
        and name not in NOT_FILE_NAMES
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Plan:
    """What `plan` returns: the requests to send, and the IDs known to be missing.

    A plan answers one source, whose artifacts "Artifacts" in the lock
    specification names uniquely, letter case ignored, so no two of its
    requests pin artifacts whose names are equal or differ only in ASCII
    letter case.

    Attributes:
        requests: The planned requests, in the order to send them.
        missing: Each requested ID that the plan already knows to be missing,
            with its reason, such as `removed`. A requested ID that no record
            answers and that is not here is `not_found`.
        excluded: For a windowed selection, the counts of candidates excluded
            as `imprecise` or `undated`, or `None` when the selection has no
            window or none were excluded.
    """

    requests: tuple[PlannedRequest, ...]
    missing: Mapping[str, MissingReason]
    excluded: Excluded | None = None
    parts: PubchemAccounting | None = None

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""

    def __post_init__(self) -> None:
        """Check the fields, and keep a read-only copy of the missing IDs.

        Raises:
            PluginInvalidError: If `requests` is not a tuple of
                `PlannedRequest`, or two pin artifacts with case-folded equal
                names. Also raised if `missing`, `excluded`, or `parts` has
                an invalid type or value.
        """
        if type(self.requests) is not tuple or not all(
            type(request) is PlannedRequest for request in self.requests
        ):
            msg = "a plan's requests are a tuple of PlannedRequest"
            raise PluginInvalidError(msg)
        folded = [
            request.artifact.translate(_ASCII_LOWER)
            for request in self.requests
            if request.artifact is not None
        ]
        if len(set(folded)) != len(folded):
            msg = (
                "a plan pins two artifacts whose names are equal or differ only in"
                " ASCII letter case"
            )
            raise PluginInvalidError(msg)
        if not isinstance(self.missing, Mapping) or not all(
            type(token) is str and type(reason) is str and reason in MISSING_REASONS
            for token, reason in self.missing.items()
        ):
            msg = (
                "a plan's missing IDs map each ID to one of"
                f" {', '.join(MISSING_REASONS)}"
            )
            raise PluginInvalidError(msg)
        if self.excluded is not None and type(self.excluded) is not Excluded:
            msg = "a plan's excluded counts are an Excluded or None"
            raise PluginInvalidError(msg)
        if self.parts is not None and type(self.parts) is not PubchemAccounting:
            msg = "a plan's pubchem accounting is a PubchemAccounting or None"
            raise PluginInvalidError(msg)
        object.__setattr__(self, "missing", MappingProxyType(dict(self.missing)))


@dataclass(frozen=True, slots=True, kw_only=True)
class Retrieved:
    """One artifact that a context read and stored as a blob.

    Only a context of provsnap's makes one. Its `repr` shows the URL as
    shown, which is redacted, and the body's length, never a byte of it.

    Attributes:
        request: The planned request that it answers, or `None` for a read
            by URL outside the plan, through `AdapterContext.read_api`.
        shown_url: The URL in redacted form, as the journal and the retrieval
            manifest show it.
        raw_sha256: The digest of the blob's bytes as served.
        content_sha256: The digest of the blob's content.
        size: The blob's size in bytes.
        content_encoding: The content encoding that it was served with.
        body: The decoded body of an API response, or `None` for a file,
            which `AdapterContext.read_blob` reads.
    """

    request: PlannedRequest | None
    shown_url: str
    raw_sha256: str
    content_sha256: str
    size: int
    content_encoding: ContentEncoding
    body: bytes | None

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If a field is of the wrong kind, a digest is not a
                digest string, or a body is given exactly when the response
                is a file's.
        """
        if self.request is not None and type(self.request) is not PlannedRequest:
            msg = "a retrieved artifact's request is a PlannedRequest or None"
            raise InternalError(msg)
        if type(self.shown_url) is not str:
            msg = "a retrieved artifact's shown URL is a string"
            raise InternalError(msg)
        if not is_digest_string(self.raw_sha256) or not is_digest_string(
            self.content_sha256
        ):
            msg = "a retrieved artifact's digests are digest strings"
            raise InternalError(msg)
        if not _is_count(self.size):
            msg = f"a retrieved artifact's size is an integer from 0 to {MAX_INTEGER}"
            raise InternalError(msg)
        if type(self.content_encoding) is not ContentEncoding:
            msg = "a retrieved artifact's content encoding is a ContentEncoding"
            raise InternalError(msg)
        is_file = (
            self.request is not None
            and self.request.response_class is ResponseClass.FILE
        )
        if is_file != (self.body is None) or not (
            self.body is None or type(self.body) is bytes
        ):
            msg = (
                "a retrieved artifact has a body of bytes exactly when it is an"
                " API response"
            )
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the artifact without a byte of its body.

        Returns:
            The class name, the URL as shown, the digests, the size, the
            encoding, and the body's length.
        """
        body = "no body" if self.body is None else f"body of {len(self.body)} bytes"
        return (
            f"Retrieved({self.shown_url!r}, raw {self.raw_sha256}, content"
            f" {self.content_sha256}, {self.size} bytes, {self.content_encoding},"
            f" {body})"
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterDeclarations:
    """The declarations of one adapter class, checked.

    Build one with `check_declarations`.

    Attributes:
        id: The source ID.
        hosts: The declared hosts, sorted.
        normalize_version: The version of the adapter's transform.
        record_sets: Each full record-set name, sorted, with its declaration.
        selection: The selection rule, or `None` for a source whose
            normalization the lock specification fixes.
        ceilings: The declared ceilings, with a request ceiling for each
            host.
    """

    id: str
    hosts: tuple[str, ...]
    normalize_version: int
    record_sets: Mapping[str, RecordSetDeclaration]
    selection: SelectionRule | None
    ceilings: Ceilings

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""


def check_declarations(adapter: object) -> AdapterDeclarations:
    """Check the declarations of an adapter class against the protocol's rules.

    The checks run in the order of the declarations, and stop at the first
    rule broken. A message names the adapter's ID once the ID has passed, and
    never a declared value that broke a rule.

    Args:
        adapter: The adapter class, whose class attributes declare it.

    Returns:
        The checked declarations.

    Raises:
        PluginInvalidError: If `adapter` is not a class, lacks a declaration,
            or breaks a rule of a declaration. The ID is a source ID. The
            hosts are a tuple of distinct hosts of a host's form (possibly
            empty for local or database adapters). The version is an integer
            from 1. The record sets are a mapping of one record set or more,
            each named `<id>.<short name>`. A source that the lock
            specification fixes declares no selection rule, and any other
            declares one that defaults to its own record sets. The ceilings
            give each declared host, and no other, its request ceiling.
    """
    if not isinstance(adapter, type):
        msg = "an adapter is a class whose class attributes declare it"
        raise PluginInvalidError(msg)
    declared = {name: getattr(adapter, name, _ABSENT) for name in _DECLARATIONS}
    for name, value in declared.items():
        if value is _ABSENT:
            msg = f"the adapter class lacks its declaration {name}"
            raise PluginInvalidError(msg)
    source_id = declared["id"]
    if type(source_id) is not str or _SOURCE_ID.fullmatch(source_id) is None:
        msg = "an adapter's id is a source ID: a-z, then up to 31 of a-z, 0-9, _"
        raise PluginInvalidError(msg)
    hosts = _check_hosts(source_id, declared["hosts"])
    version = _check_version(source_id, declared["normalize_version"])
    record_sets = _check_record_sets(source_id, declared["record_sets"])
    return AdapterDeclarations(
        id=source_id,
        hosts=hosts,
        normalize_version=version,
        record_sets=record_sets,
        selection=_check_selection(source_id, declared["selection"], record_sets),
        ceilings=_check_ceilings(source_id, declared["ceilings"], hosts),
    )


def _check_hosts(source_id: str, hosts: object) -> tuple[str, ...]:
    # `is_host` holds only for a string, so `str` changes no host it keeps,
    # and a host given twice leaves fewer distinct hosts than were given.
    # An empty tuple is allowed for local or non-HTTP adapters.
    if type(hosts) is not tuple:
        msg = (
            f"the adapter {source_id} declares its hosts as a tuple of distinct"
            " https://<host> or https://<host>:<port>"
        )
        raise PluginInvalidError(msg)
    checked = sorted({str(host) for host in hosts if is_host(host)})
    if len(checked) != len(hosts):
        msg = (
            f"the adapter {source_id} declares its hosts as a tuple of distinct"
            " https://<host> or https://<host>:<port>"
        )
        raise PluginInvalidError(msg)
    return tuple(checked)


def _check_version(source_id: str, version: object) -> int:
    if type(version) is not int or not 1 <= version <= MAX_INTEGER:
        msg = (
            f"the adapter {source_id} declares normalize_version as an integer"
            f" from 1 to {MAX_INTEGER}"
        )
        raise PluginInvalidError(msg)
    return version


def _check_record_sets(
    source_id: str, record_sets: object, *, allow_empty: bool = False
) -> Mapping[str, RecordSetDeclaration]:
    if not isinstance(record_sets, Mapping) or (
        not record_sets and not allow_empty and source_id != "chembl"
    ):
        msg = f"the adapter {source_id} declares one record set or more, as a mapping"
        raise PluginInvalidError(msg)
    checked: dict[str, RecordSetDeclaration] = {}
    for name, declaration in record_sets.items():
        if (
            type(name) is not str
            or RECORD_SET_NAME.fullmatch(name) is None
            or not name.startswith(f"{source_id}.")
        ):
            msg = (
                f"the adapter {source_id} names each record set {source_id}."
                "<short name>, with a short name of a-z, then up to 63 of a-z,"
                " 0-9, _"
            )
            raise PluginInvalidError(msg)
        if type(declaration) is not RecordSetDeclaration:
            msg = (
                f"the adapter {source_id} declares the record set {name} with"
                " a RecordSetDeclaration"
            )
            raise PluginInvalidError(msg)
        checked[name] = declaration
    return MappingProxyType(dict(sorted(checked.items())))


def with_record_sets(
    declarations: AdapterDeclarations,
    record_sets: Mapping[str, RecordSetDeclaration],
) -> AdapterDeclarations:
    """Return a copy of `declarations` with dynamic record sets checked and bound.

    Used for query-driven built-in adapters such as `chembl`, whose record
    sets are declared per recipe query rather than on the adapter class.

    Args:
        declarations: Checked static declarations of the adapter.
        record_sets: Mapping of full record-set names to `RecordSetDeclaration`.

    Returns:
        New `AdapterDeclarations` carrying the checked record sets.
    """
    checked = _check_record_sets(declarations.id, record_sets, allow_empty=False)
    return AdapterDeclarations(
        id=declarations.id,
        hosts=declarations.hosts,
        normalize_version=declarations.normalize_version,
        record_sets=checked,
        selection=declarations.selection,
        ceilings=declarations.ceilings,
    )


def _check_selection(
    source_id: str, selection: object, record_sets: Mapping[str, RecordSetDeclaration]
) -> SelectionRule | None:
    if source_id in LOCK_SPECIFIED_SOURCES:
        if selection is not None:
            msg = (
                f"the adapter {source_id} declares no selection rule: the lock"
                " specification fixes its normalization"
            )
            raise PluginInvalidError(msg)
        return None
    if type(selection) is not SelectionRule:
        msg = f"the adapter {source_id} declares its selection as a SelectionRule"
        raise PluginInvalidError(msg)
    short_names = {name[len(source_id) + 1 :] for name in record_sets}
    if not selection.default_record_sets <= short_names:
        msg = (
            f"the adapter {source_id}'s selection rule defaults to a record set"
            " that it does not declare"
        )
        raise PluginInvalidError(msg)
    return selection


def _check_ceilings(
    source_id: str, ceilings: object, hosts: tuple[str, ...]
) -> Ceilings:
    if type(ceilings) is not Ceilings or set(ceilings.max_requests) != set(hosts):
        msg = (
            f"the adapter {source_id} declares its ceilings as Ceilings, with a"
            " request ceiling for each declared host and no other"
        )
        raise PluginInvalidError(msg)
    return ceilings


def check_plugin_claims(
    source_ids: Iterable[str], claims: Iterable[tuple[str, str]]
) -> None:
    """Check the plugins that claim the source IDs that a recipe names.

    It reads names only, before any plugin is imported, and only for the IDs
    that the recipe names, so that an unrelated plugin never stops a run
    (ADR 0031).

    Args:
        source_ids: The source IDs that the recipe names.
        claims: Each plugin's claim: the source ID that its entry point
            names, and the name of the distribution that supplies it.

    Raises:
        PluginIdConflictError: If a plugin claims the ID of a built-in
            adapter, or plugins of two entry points claim one ID. The ID
            checked first in byte order is named, with the distributions.
    """
    claimants: dict[str, list[str]] = {}
    for source_id, distribution in claims:
        claimants.setdefault(source_id, []).append(distribution)
    for source_id in sorted(set(source_ids)):
        found = sorted(claimants.get(source_id, ()))
        if source_id in RESERVED_IDS and found:
            msg = (
                f"the source ID {source_id} is reserved for a built-in adapter,"
                f" and a plugin claims it, from {', '.join(found)}"
            )
            raise PluginIdConflictError(msg)
        if len(found) > 1:
            msg = (
                f"two plugins or more claim the source ID {source_id}, from"
                f" {', '.join(found)}"
            )
            raise PluginIdConflictError(msg)
