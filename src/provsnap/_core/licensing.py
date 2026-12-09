# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""License facts, the license registry, the verdict, and the `licensing` section.

Implements "`licensing`" and "The Verdict" in the lock specification
(`docs/spec/lock-v1.md`): the `licensing` section of a lock, how the rules
of a registry give a record its license, the verdict with its reason codes,
and the reader's check of a verdict against its codes. ADR 0030, The License
Engine, gives the reasons. Lock version 1 leaves the registry's file format
to provsnap, as "Scope" in the lock specification says, and this module
defines it.

Four rules make the engine safe by construction:

- **No fact has a default.** The registry gives each license four facts, each
  in one of three states, and a missing fact fails at load.
- **Rules match exactly.** A rule gives one value for each key column of its
  record set, compared by equality after the ASCII whitespace at both ends is
  trimmed. The loader rejects two rules that can match the same key, so
  neither rule order nor precedence exists. A record whose keys match rules
  with different licenses gets `CONFLICT`.
- **Unknown is never permission.** A license is unverified when it is one of
  the two reserved IDs, in any letter case, or is absent from the registry.
  The export gate, `redistribution_allowed`, tests `redistribution` for
  `allowed`, never for "not forbidden".
- **The verdict is a monotone join.** It is a function of the set of distinct
  license IDs, and every reason code stays true when a license is added.

A registry file is UTF-8 TOML 1.0.0, which `read_registry` reads. Its
document, which `load_registry` checks, is a table with exactly five members:

    version                 the registry's version: ^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$
    licenses                {license ID: {redistribution, commercial_use,
                             share_alike, attribution}}
    share_alike_compatible  [[license ID, license ID], ...], unordered pairs
    record_sets             {record-set name: {columns: [key column, ...]}}
    rules                   {rule ID: {record_set, match: {key column: text},
                             null: [key column, ...], license,
                             statement_url, checked_on}}

A rule cites the provider statement it rests on, `statement_url`, an `https`
URL, and the date someone last read it, `checked_on`. It gives each key
column of its record set exactly once: in `match`, with the text it
expects, or in `null`, when it expects null, which TOML cannot write as a
value. `null` may be left out when no column expects null. A column given in
neither is a malformed rule, never a silent null. Matching keeps null and the
empty string apart, but the overlap test counts null, the empty string, and
blank text as one value, so two rules that differ only there are rejected.
"""

import datetime as dt
import functools
import itertools
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Self, override

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    ValidationError,
    WithJsonSchema,
    model_validator,
)

from provsnap._core.canonical import (
    MAX_INTEGER,
    decode_utf8,
    digest,
    is_digest_string,
    misuse,
    type_mismatch,
)
from provsnap._core.dates import Precision, public_interval
from provsnap._core.errors import (
    ColumnMismatchError,
    InternalError,
    InvalidDateError,
    InvalidRegistryError,
    InvalidUnicodeError,
    LockStructureError,
)
from provsnap._core.license_ids import (
    LICENSE_ID,
    fold_case,
    is_license_id,
    is_reserved_license,
)
from provsnap._core.schema import COLUMN_NAME, RECORD_SET_NAME
from provsnap._core.toml_text import read_toml

UNVERIFIED = "LicenseRef-provsnap-unverified"
"""The license of a record that no rule matched."""

CONFLICT = "LicenseRef-provsnap-conflict"
"""The license of a record that matched rules with different licenses."""

RESERVED_LICENSES = frozenset({UNVERIFIED, CONFLICT})
"""The two reserved license IDs, which are always unverified.

A license ID in another letter case, such as `licenseref-provsnap-unverified`,
is treated as reserved too, so that no spelling of one reads as verified."""

REGISTRY_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}", re.ASCII)
"""The grammar of a registry's version."""

RULE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}", re.ASCII)
"""The grammar of a rule's ID, such as `pubchem.compounds.default`."""

STATEMENT_URL = re.compile(r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?:/[!-~]*)?", re.ASCII)
"""The grammar of a rule's `statement_url`: `https://`, a host, and a path of
printable ASCII without spaces."""

MAX_STATEMENT_URL_LENGTH = 2048
"""The most characters a `statement_url` may have."""

ASCII_WHITESPACE = " \t\n\r\f\v"
"""What a rule trims from both ends of a value: the six ASCII whitespace
characters, and nothing that only Unicode calls whitespace."""

ASSIGNED_COLUMNS = frozenset({"_license", "_license_rule"})
"""The columns that license assignment writes, so that no rule matches on them."""


class Permission(StrEnum):
    """The state of a permission: `redistribution` or `commercial_use`.

    The members run from the least restrictive to the most restrictive.
    """

    ALLOWED = "allowed"
    UNKNOWN = "unknown"
    FORBIDDEN = "forbidden"


class Obligation(StrEnum):
    """The state of an obligation: `share_alike` or `attribution`.

    The members run from the least restrictive to the most restrictive.
    """

    NOT_REQUIRED = "not_required"
    UNKNOWN = "unknown"
    REQUIRED = "required"


class Verdict(StrEnum):
    """What may be done with the whole set, as its reason codes decide.

    The members run from the least restrictive to the most restrictive.
    """

    OK = "ok"
    OK_WITH_OBLIGATIONS = "ok-with-obligations"
    BLOCKED = "blocked"


class CodeClass(StrEnum):
    """The class of a reason code, which decides the verdict."""

    BLOCKING = "blocking"
    OBLIGATION = "obligation"


class ReasonCode(StrEnum):
    """A reason code of the verdict.

    The members are in the order of the table in "The Verdict" in the lock
    specification.
    """

    UNVERIFIED = "unverified"
    REDISTRIBUTION_FORBIDDEN = "redistribution_forbidden"
    REDISTRIBUTION_UNKNOWN = "redistribution_unknown"
    SHARE_ALIKE_UNKNOWN = "share_alike_unknown"
    SHARE_ALIKE_CONFLICT = "share_alike_conflict"
    SHARE_ALIKE_WITH_NON_COMMERCIAL = "share_alike_with_non_commercial"
    COMMERCIAL_USE_FORBIDDEN = "commercial_use_forbidden"
    COMMERCIAL_USE_UNKNOWN = "commercial_use_unknown"
    SHARE_ALIKE_REQUIRED = "share_alike_required"
    ATTRIBUTION_REQUIRED = "attribution_required"
    ATTRIBUTION_UNKNOWN = "attribution_unknown"


REASON_CLASSES: Mapping[ReasonCode, CodeClass] = MappingProxyType(
    {
        ReasonCode.UNVERIFIED: CodeClass.BLOCKING,
        ReasonCode.REDISTRIBUTION_FORBIDDEN: CodeClass.BLOCKING,
        ReasonCode.REDISTRIBUTION_UNKNOWN: CodeClass.BLOCKING,
        ReasonCode.SHARE_ALIKE_UNKNOWN: CodeClass.BLOCKING,
        ReasonCode.SHARE_ALIKE_CONFLICT: CodeClass.BLOCKING,
        ReasonCode.SHARE_ALIKE_WITH_NON_COMMERCIAL: CodeClass.BLOCKING,
        ReasonCode.COMMERCIAL_USE_FORBIDDEN: CodeClass.OBLIGATION,
        ReasonCode.COMMERCIAL_USE_UNKNOWN: CodeClass.OBLIGATION,
        ReasonCode.SHARE_ALIKE_REQUIRED: CodeClass.OBLIGATION,
        ReasonCode.ATTRIBUTION_REQUIRED: CodeClass.OBLIGATION,
        ReasonCode.ATTRIBUTION_UNKNOWN: CodeClass.OBLIGATION,
    }
)
"""The class of each reason code."""


class Mode(StrEnum):
    """What a verdict is for.

    Lock version 1 defines one mode, the one whose verdict a lock stores:
    redistribution of the whole set as one merged dataset.
    """

    REDISTRIBUTION = "redistribution"


# Each fact's states that make a reason code hold.
_FACT_CODES: Mapping[tuple[str, str], ReasonCode] = MappingProxyType(
    {
        ("redistribution", Permission.FORBIDDEN): ReasonCode.REDISTRIBUTION_FORBIDDEN,
        ("redistribution", Permission.UNKNOWN): ReasonCode.REDISTRIBUTION_UNKNOWN,
        ("commercial_use", Permission.FORBIDDEN): ReasonCode.COMMERCIAL_USE_FORBIDDEN,
        ("commercial_use", Permission.UNKNOWN): ReasonCode.COMMERCIAL_USE_UNKNOWN,
        ("share_alike", Obligation.REQUIRED): ReasonCode.SHARE_ALIKE_REQUIRED,
        ("share_alike", Obligation.UNKNOWN): ReasonCode.SHARE_ALIKE_UNKNOWN,
        ("attribution", Obligation.REQUIRED): ReasonCode.ATTRIBUTION_REQUIRED,
        ("attribution", Obligation.UNKNOWN): ReasonCode.ATTRIBUTION_UNKNOWN,
    }
)

# The four facts and the states each one takes.
_FACTS: Mapping[str, type[Permission] | type[Obligation]] = MappingProxyType(
    {
        "redistribution": Permission,
        "commercial_use": Permission,
        "share_alike": Obligation,
        "attribution": Obligation,
    }
)


@dataclass(frozen=True, slots=True)
class LicenseFacts:
    """The four facts that the registry gives one license.

    Attributes:
        redistribution: Whether the license allows redistribution.
        commercial_use: Whether it allows commercial use.
        share_alike: Whether it requires adaptations to carry it.
        attribution: Whether it requires attribution.
    """

    redistribution: Permission
    commercial_use: Permission
    share_alike: Obligation
    attribution: Obligation

    def __post_init__(self) -> None:
        """Check that each fact is a state of its kind, never a bare string.

        Raises:
            InternalError: If a fact is not a `Permission` or `Obligation` as
                its name requires.
        """
        for name, kind in _FACTS.items():
            if type(getattr(self, name)) is not kind:
                raise misuse(
                    getattr(self, name), f"a state of {kind.__name__} as {name}"
                )

    def reason_codes(self) -> frozenset[ReasonCode]:
        """Return the reason codes that this license alone makes hold.

        Returns:
            The reason codes that hold for a set of this one verified
            license.
        """
        states = (
            ("redistribution", self.redistribution),
            ("commercial_use", self.commercial_use),
            ("share_alike", self.share_alike),
            ("attribution", self.attribution),
        )
        return frozenset(_FACT_CODES[state] for state in states if state in _FACT_CODES)


@dataclass(frozen=True, slots=True)
class Rule:
    """One rule of the registry: a key of its record set, and a license.

    Attributes:
        id: The rule's ID, which a record's `_license_rule` names.
        record_set: The record set whose records the rule matches.
        key: The value it expects in each key column of the record set, in
            the order of `Registry.columns`, trimmed; `None` for null.
        license: The license ID it assigns.
        statement_url: The provider statement that the rule rests on.
        checked_on: The day someone last read that statement.
    """

    id: str
    record_set: str
    key: tuple[str | None, ...]
    license: str
    statement_url: str
    checked_on: dt.date


@dataclass(frozen=True, slots=True)
class Registry:
    """A loaded license registry. Build one with `read_registry`.

    Attributes:
        version: The registry's own version.
        licenses: The facts of each license that the registry describes.
        compatible: For each license, the licenses that the registry declares
            share-alike compatible with it. The relation is symmetric.
        columns: The key columns of each record set that the registry
            declares, sorted. A declared record set may have no rule.
        rules: Each rule, by its record set and its key.
    """

    version: str
    licenses: Mapping[str, LicenseFacts]
    compatible: Mapping[str, frozenset[str]]
    columns: Mapping[str, tuple[str, ...]]
    rules: Mapping[tuple[str, tuple[str | None, ...]], Rule]

    def facts(self, license_id: str) -> LicenseFacts | None:
        """Return the facts of a verified license.

        Args:
            license_id: A license ID.

        Returns:
            Its facts, or `None` when it is unverified: one of the two
            reserved IDs in any letter case, or absent from the registry.

        Raises:
            InternalError: If the license ID is not a string.
        """
        if type(license_id) is not str:
            raise misuse(license_id, "a license ID as a string")
        if is_reserved_license(license_id):
            return None
        return self.licenses.get(license_id)

    def assigned(self, record_set: str) -> frozenset[str]:
        """Return the license IDs that the rules assign to one record set.

        A label of a `pubchem` selection is one of these for
        `pubchem.annotations`, as "Recipe Normalization" in the lock
        specification requires.

        Args:
            record_set: A record-set name, such as `pubchem.annotations`.

        Returns:
            The license of each rule of the record set, each once.
        """
        return frozenset(
            rule.license
            for rule in self.rules.values()
            if rule.record_set == record_set
        )


_REGISTRY_MEMBERS = frozenset(
    {"version", "licenses", "share_alike_compatible", "record_sets", "rules"}
)
_RECORD_SET_MEMBERS = frozenset({"columns"})
_RULE_MEMBERS = frozenset(
    {"record_set", "match", "license", "statement_url", "checked_on"}
)
_RULE_OPTIONAL = frozenset({"null"})
_PAIR = 2


def read_registry(data: bytes) -> tuple[Registry, "RegistryReference"]:
    """Read a registry file, and the reference that a lock records for it.

    The file is UTF-8 TOML 1.0.0, read by the same step as the TOML of a
    recipe, as "`licensing`" in the lock specification requires: alike on
    every interpreter, with the same four limits, on integers, floats,
    nesting, and the parts of a key. TOML forbids a repeated key, so a second
    entry for one license or rule can never silently replace the first, as it
    could through a JSON reader. The reference holds the digest of exactly
    these bytes, which `licensing.registry.sha256` records, so the registry
    and its digest always come from one file.

    Args:
        data: The bytes of the registry file.

    Returns:
        The registry, and its `licensing.registry` member.

    Raises:
        InternalError: If `data` is not `bytes`; or if the call stack runs
            out while a text within the limits is read, which is a fault of
            the run and not of the file.
        InvalidRegistryError: If the bytes are not UTF-8 without a byte-order
            mark; are not TOML 1.0.0, which includes an addition of TOML
            1.1.0; or break a limit of the step: an integer beyond 64 bits, a
            float that rounds to an infinity, nesting deeper than 32, or a key
            of more than 32 parts; or if the document breaks a rule of
            `load_registry`.

    Examples:
        >>> registry, reference = read_registry(b'''
        ... version = "1"
        ... share_alike_compatible = []
        ... record_sets = {}
        ... rules = {}
        ... [licenses."CC0-1.0"]
        ... redistribution = "allowed"
        ... commercial_use = "allowed"
        ... share_alike = "not_required"
        ... attribution = "not_required"
        ... ''')
        >>> sorted(registry.licenses), reference.version
        (['CC0-1.0'], '1')
    """
    if type(data) is not bytes:
        raise misuse(data, "the bytes of a registry file")
    try:
        text = decode_utf8(data)
    except InvalidUnicodeError as error:
        msg = f"the registry file is not UTF-8 text: {error}"
        raise InvalidRegistryError(msg) from error
    # Decoded UTF-8 holds no surrogate, so the check of the text passes, and
    # what the step rejects is a registry error.
    document = read_toml(text, error=InvalidRegistryError, document="the registry file")
    registry = load_registry(document)
    return registry, RegistryReference(version=registry.version, sha256=digest(data))


def load_registry(document: object) -> Registry:
    """Load a parsed registry document, checking every rule of its shape.

    The document is described in this module's docstring. Nothing has a
    default: a missing member or fact fails, and so does an unknown one. A
    caller that parses the text itself must use a reader that rejects a
    repeated key; `read_registry` does, and is the way to read a file.

    Args:
        document: The parsed registry, as a TOML reader returns it.

    Returns:
        The registry.

    Raises:
        InvalidRegistryError: If the document breaks a rule: if a member is
            missing, unknown, or of the wrong form, or a fact is not one of
            its three states. If a reserved ID is described in any letter
            case, or two license IDs differ only in letter case. If a
            compatible pair or a rule names a license that the registry does
            not describe. If a rule is malformed: it
            names an undeclared record set, does not give each key column
            exactly once, gives a value that is not a string, or names a
            license that is not a license ID. If a rule lacks a valid
            citation, or two rules can match the same key.

    Examples:
        >>> registry = load_registry({
        ...     "version": "1",
        ...     "licenses": {"CC0-1.0": {
        ...         "redistribution": "allowed", "commercial_use": "allowed",
        ...         "share_alike": "not_required", "attribution": "not_required",
        ...     }},
        ...     "share_alike_compatible": [],
        ...     "record_sets": {"demo.items": {"columns": []}},
        ...     "rules": {"demo.items.all": {
        ...         "record_set": "demo.items", "match": {}, "license": "CC0-1.0",
        ...         "statement_url": "https://example.org/terms",
        ...         "checked_on": "2026-11-28",
        ...     }},
        ... })
        >>> assign_license(registry, "demo.items", [{}]).license
        'CC0-1.0'
    """
    root = _table(document, "the registry", _REGISTRY_MEMBERS)
    version = root["version"]
    if type(version) is not str or REGISTRY_VERSION.fullmatch(version) is None:
        msg = (
            f"the registry's version {version!r} is not 1 to 64 letters, digits,"
            " '.', '+', '_', or '-' that start with a letter or digit"
        )
        raise InvalidRegistryError(msg)
    licenses = _load_licenses(root["licenses"])
    compatible = _load_compatible(root["share_alike_compatible"], licenses)
    columns = _load_record_sets(root["record_sets"])
    rules = _load_rules(root["rules"], licenses, columns)
    return Registry(
        version=version,
        licenses=MappingProxyType(licenses),
        compatible=MappingProxyType(compatible),
        columns=MappingProxyType(columns),
        rules=MappingProxyType(rules),
    )


def _table(
    value: object,
    where: str,
    members: frozenset[str] | None = None,
    optional: frozenset[str] = frozenset(),
) -> dict[str, object]:
    if type(value) is not dict:
        msg = f"{where} must be a table"
        raise InvalidRegistryError(msg)
    table: dict[str, object] = {}
    for key, member in value.items():
        if type(key) is not str:
            msg = f"{where} has a key that is not a string"
            raise InvalidRegistryError(msg)
        table[key] = member
    if members is not None:
        missing = sorted(members - table.keys())
        if missing:
            msg = f"{where} lacks {', '.join(missing)}"
            raise InvalidRegistryError(msg)
        unknown = sorted(table.keys() - members - optional)
        if unknown:
            msg = f"{where} has the unknown member {unknown[0]}"
            raise InvalidRegistryError(msg)
    return table


def _load_licenses(value: object) -> dict[str, LicenseFacts]:
    licenses: dict[str, LicenseFacts] = {}
    spellings: dict[str, str] = {}
    for license_id, entry in _table(value, "licenses").items():
        if not is_license_id(license_id):
            msg = f"{license_id!r} is not a license ID"
            raise InvalidRegistryError(msg)
        if is_reserved_license(license_id):
            msg = f"{license_id} is reserved, so the registry may not describe it"
            raise InvalidRegistryError(msg)
        # Two spellings of one ID would let a record's letter case pick its
        # facts.
        other = spellings.setdefault(fold_case(license_id), license_id)
        if other != license_id:
            msg = f"{other} and {license_id} differ only in letter case"
            raise InvalidRegistryError(msg)
        where = f"the license {license_id}"
        facts = _table(entry, where, frozenset(_FACTS))
        licenses[license_id] = LicenseFacts(
            redistribution=_state(Permission, facts, "redistribution", where),
            commercial_use=_state(Permission, facts, "commercial_use", where),
            share_alike=_state(Obligation, facts, "share_alike", where),
            attribution=_state(Obligation, facts, "attribution", where),
        )
    return licenses


def _state[StateT: StrEnum](
    kind: type[StateT], facts: Mapping[str, object], name: str, where: str
) -> StateT:
    value = facts[name]
    if type(value) is str:
        for state in kind:
            if state.value == value:
                return state
    msg = f"{where}: {name} is {value!r}, not one of {', '.join(kind)}"
    raise InvalidRegistryError(msg)


def _load_compatible(
    value: object, licenses: Mapping[str, LicenseFacts]
) -> dict[str, frozenset[str]]:
    if type(value) is not list:
        msg = "share_alike_compatible must be an array"
        raise InvalidRegistryError(msg)
    partners: dict[str, set[str]] = {}
    for pair in value:
        if type(pair) is not list or len(pair) != _PAIR:
            msg = f"share_alike_compatible holds {pair!r}, which is not a pair"
            raise InvalidRegistryError(msg)
        named: list[str] = []
        for license_id in pair:
            if type(license_id) is not str or license_id not in licenses:
                msg = (
                    f"share_alike_compatible names {license_id!r}, which the"
                    " registry does not describe"
                )
                raise InvalidRegistryError(msg)
            named.append(license_id)
        first, second = named
        if first == second:
            msg = f"share_alike_compatible pairs {first} with itself"
            raise InvalidRegistryError(msg)
        if second in partners.get(first, ()):
            msg = f"share_alike_compatible holds the pair {first} and {second} twice"
            raise InvalidRegistryError(msg)
        partners.setdefault(first, set()).add(second)
        partners.setdefault(second, set()).add(first)
    return {license_id: frozenset(others) for license_id, others in partners.items()}


def _load_record_sets(value: object) -> dict[str, tuple[str, ...]]:
    columns: dict[str, tuple[str, ...]] = {}
    for name, entry in _table(value, "record_sets").items():
        if RECORD_SET_NAME.fullmatch(name) is None:
            msg = f"{name!r} is not a record-set name"
            raise InvalidRegistryError(msg)
        where = f"the record set {name}"
        declared = _table(entry, where, _RECORD_SET_MEMBERS)["columns"]
        if type(declared) is not list:
            msg = f"{where}: columns must be an array"
            raise InvalidRegistryError(msg)
        names: list[str] = []
        for column in declared:
            if type(column) is not str or COLUMN_NAME.fullmatch(column) is None:
                msg = f"{where}: {column!r} is not a column name"
                raise InvalidRegistryError(msg)
            if column in ASSIGNED_COLUMNS:
                msg = f"{where}: license assignment writes {column}"
                raise InvalidRegistryError(msg)
            names.append(column)
        if any(before >= after for before, after in itertools.pairwise(names)):
            msg = f"{where}: columns must be sorted, without repeats"
            raise InvalidRegistryError(msg)
        columns[name] = tuple(names)
    return columns


def _load_rules(
    value: object,
    licenses: Mapping[str, LicenseFacts],
    columns: Mapping[str, tuple[str, ...]],
) -> dict[tuple[str, tuple[str | None, ...]], Rule]:
    rules: dict[tuple[str, tuple[str | None, ...]], Rule] = {}
    overlaps: dict[tuple[str, tuple[str | None, ...]], Rule] = {}
    for rule_id, entry in _table(value, "rules").items():
        if RULE_ID.fullmatch(rule_id) is None:
            msg = f"{rule_id!r} is not a rule ID"
            raise InvalidRegistryError(msg)
        where = f"the rule {rule_id}"
        members = _table(entry, where, _RULE_MEMBERS, _RULE_OPTIONAL)
        record_set = members["record_set"]
        if type(record_set) is not str or record_set not in columns:
            msg = f"{where} names {record_set!r}, which record_sets does not declare"
            raise InvalidRegistryError(msg)
        license_id = members["license"]
        if not is_license_id(license_id):
            msg = f"{where} assigns {license_id!r}, which is not a license ID"
            raise InvalidRegistryError(msg)
        if license_id not in licenses:
            msg = f"{where} assigns {license_id}, which licenses does not describe"
            raise InvalidRegistryError(msg)
        key = _rule_key(
            members["match"],
            members.get("null", []),
            record_set,
            columns[record_set],
            where,
        )
        rule = Rule(
            id=rule_id,
            record_set=record_set,
            key=key,
            license=license_id,
            statement_url=_statement_url(members["statement_url"], where),
            checked_on=_checked_on(members["checked_on"], where),
        )
        # Two rules that can match the same key are both rejected, whatever
        # licenses they name, because neither takes precedence over the other.
        # For this test null and blank text count as one value, though matching
        # keeps them apart.
        other = overlaps.setdefault((record_set, _overlap_key(key)), rule)
        if other is not rule:
            msg = f"the rules {other.id} and {rule_id} can match the same key"
            raise InvalidRegistryError(msg)
        rules[record_set, key] = rule
    return rules


def _rule_key(
    match_value: object,
    null_value: object,
    record_set: str,
    key_columns: tuple[str, ...],
    where: str,
) -> tuple[str | None, ...]:
    # One expected value for each key column, a trimmed string from match or
    # null from the null list, and nothing for a column that is not a key
    # column.
    texts: dict[str, str] = {}
    for column, expected in _table(match_value, f"{where}: match").items():
        if column not in key_columns:
            msg = f"{where} matches {column}, which is not a key column of {record_set}"
            raise InvalidRegistryError(msg)
        if type(expected) is not str:
            msg = f"{where}: the value of {column} must be a string"
            raise InvalidRegistryError(msg)
        texts[column] = expected.strip(ASCII_WHITESPACE)
    nulls = _null_columns(null_value, record_set, key_columns, where)
    key: list[str | None] = []
    for column in key_columns:
        if column in nulls:
            if column in texts:
                msg = f"{where} gives the key column {column} both text and null"
                raise InvalidRegistryError(msg)
            key.append(None)
        elif column in texts:
            key.append(texts[column])
        else:
            msg = f"{where} gives no value for the key column {column}"
            raise InvalidRegistryError(msg)
    return tuple(key)


def _null_columns(
    value: object, name: str, key_columns: tuple[str, ...], where: str
) -> frozenset[str]:
    if type(value) is not list:
        msg = f"{where}: null must be an array"
        raise InvalidRegistryError(msg)
    nulls: set[str] = set()
    for column in value:
        if type(column) is not str or column not in key_columns:
            msg = f"{where}: null names {column!r}, which is not a key column of {name}"
            raise InvalidRegistryError(msg)
        if column in nulls:
            msg = f"{where}: null names {column} twice"
            raise InvalidRegistryError(msg)
        nulls.add(column)
    return frozenset(nulls)


def _overlap_key(key: tuple[str | None, ...]) -> tuple[str | None, ...]:
    # A trimmed key as the overlap test compares it:
    # an empty string, which is all that blank text trims to, as null.
    return tuple(value or None for value in key)


def _statement_url(value: object, where: str) -> str:
    if (
        type(value) is not str
        or len(value) > MAX_STATEMENT_URL_LENGTH
        or STATEMENT_URL.fullmatch(value) is None
    ):
        msg = f"{where}: statement_url {value!r} is not an https URL"
        raise InvalidRegistryError(msg)
    return value


def _checked_on(value: object, where: str) -> dt.date:
    # A date string, or a TOML local date. A date-time is not a date.
    if type(value) is dt.date:
        return value
    if type(value) is not str:
        msg = f"{where}: checked_on is a {type(value).__name__}, not a date"
        raise InvalidRegistryError(msg)
    try:
        public_interval(value, Precision.DAY)
    except InvalidDateError as error:
        msg = f"{where}: checked_on: {error}"
        raise InvalidRegistryError(msg) from error
    # The text is now a valid `YYYY-MM-DD` of ASCII digits.
    return dt.date.fromisoformat(value)


def _iterable(value: object, expected: str) -> None:
    # A text or a mapping iterates too, but over characters or keys, which
    # would be a defect in the caller.
    if not isinstance(value, Iterable) or isinstance(value, str | bytes | Mapping):
        raise misuse(value, expected)


@dataclass(frozen=True, slots=True)
class Assignment:
    """The license of one record, and the rules behind it.

    Attributes:
        license: The license ID for the record's `_license`.
        rules: The IDs of the rules that matched one of its keys, sorted. A
            record that is unverified because only some of its keys matched
            still names the rules that did.
    """

    license: str
    rules: tuple[str, ...]


def assign_license(
    registry: Registry, record_set: str, keys: Iterable[Mapping[str, object]]
) -> Assignment:
    """Assign one record its license by the registry's rules.

    A record has one key for each statement of terms that it rests on, such
    as each reference that an annotation cites. Each key gives a value, or
    `None`, for every key column of the record set. A key matches the one rule
    that agrees with it in every key column: both null, or both strings that
    are equal after the six ASCII whitespace characters are trimmed from both
    ends. Null is not the empty string, and nothing else is normalized.

    - When the matched rules give two or more licenses, the record gets
      `CONFLICT`, even when another key matches no rule.
    - Otherwise, when a key matches no rule, or the record has no key, or the
      record set has no rules, it gets `UNVERIFIED`. A record whose keys match
      only in part is unverified, and its assignment names the rules that
      matched.
    - Otherwise, every key matched a rule of one license, which it gets. In a
      record set with no key column, the one rule matches every key.

    A key comes from an adapter's data, so a malformed one raises a data
    condition, which a defect in an adapter that provsnap ships turns into
    exit code 1.

    Args:
        registry: The registry.
        record_set: The record set's name.
        keys: The record's keys. Each maps exactly the key columns of the
            record set to a string or `None`.

    Returns:
        The license and the rules that matched.

    Raises:
        InternalError: If the registry is not a `Registry`, the name is not a
            string, or the keys are a mapping or a string rather than a
            collection of keys.
        TypeMismatchError: If a key holds a value that is neither a string nor
            `None`, in any record set.
        ColumnMismatchError: If a key is not a mapping, in any record set; or
            if it lacks a key column of a record set that the registry
            declares, or holds a column that is not one.
    """
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")
    if type(record_set) is not str:
        raise misuse(record_set, "a record-set name as a string")
    _iterable(keys, "the record's keys as a collection of mappings")
    columns = registry.columns.get(record_set)
    found: list[Rule | None] = []
    for key in keys:
        values = _key_values(key)
        found.append(
            None
            if columns is None
            else registry.rules.get((record_set, _record_key(values, columns)))
        )
    matched = {rule.id: rule for rule in found if rule is not None}
    rules = tuple(sorted(matched))
    licenses = {rule.license for rule in matched.values()}
    if len(licenses) > 1:
        return Assignment(license=CONFLICT, rules=rules)
    if None in found or not licenses:
        return Assignment(license=UNVERIFIED, rules=rules)
    (license_id,) = licenses
    return Assignment(license=license_id, rules=rules)


def _key_values(key: object) -> dict[object, str | None]:
    # A key is a mapping from columns to strings or nulls, which holds for
    # every key, in a record set with rules or without. A key that is no
    # mapping holds none of the key columns, as a line of the record carrier
    # that is no object holds none of its columns.
    if not isinstance(key, Mapping):
        msg = f"a record's key is a {type(key).__name__}, which holds no key column"
        raise ColumnMismatchError(msg)
    values: dict[object, str | None] = {}
    for column, value in key.items():
        if value is not None and type(value) is not str:
            raise type_mismatch(value, f"a string or null in the key column {column}")
        values[column] = value
    return values


def _record_key(
    key: Mapping[object, str | None], columns: tuple[str, ...]
) -> tuple[str | None, ...]:
    # A key holds exactly the key columns of the record set.
    for column in key:
        if column not in columns:
            msg = f"the record's key holds {column!r}, which is not a key column"
            raise ColumnMismatchError(msg)
    values: list[str | None] = []
    for column in columns:
        if column not in key:
            msg = f"the record's key lacks the key column {column}"
            raise ColumnMismatchError(msg)
        value = key[column]
        values.append(None if value is None else value.strip(ASCII_WHITESPACE))
    return tuple(values)


def compute_verdict(
    license_ids: Iterable[str], registry: Registry, *, mode: Mode
) -> "LicenseVerdict":
    """Compute the verdict of a set of licenses.

    The verdict is a function of the set `S` of distinct license IDs: order
    and repeats in `license_ids` never matter. Its reason codes are the join,
    by set union, of what each license of `S` contributes alone and what
    each unordered pair of two different licenses contributes together, so
    the verdict is commutative, associative, and idempotent in `S`. Every
    code stays true when a license is added, so it is also monotone: adding a
    license never makes the verdict more permissive. The other three members
    follow from the codes, as "The Verdict" in the lock specification sets
    out.

    Only pairs of verified licenses contribute, and every verified license is
    one that the registry describes, so a set of any size costs work linear in
    its size.

    Args:
        license_ids: The license IDs of the records, in any order, repeats
            allowed.
        registry: The registry that gives each license its facts.
        mode: What the verdict is for.

    Returns:
        The verdict object.

    Raises:
        InternalError: If the license IDs are a string or a mapping rather
            than a collection, a value is not a license ID, the registry is
            not a `Registry`, or the mode is not a `Mode`.

    Examples:
        >>> registry = load_registry({
        ...     "version": "1", "share_alike_compatible": [],
        ...     "record_sets": {}, "rules": {},
        ...     "licenses": {"CC-BY-4.0": {
        ...         "redistribution": "allowed", "commercial_use": "allowed",
        ...         "share_alike": "not_required", "attribution": "required",
        ...     }},
        ... })
        >>> verdict = compute_verdict(
        ...     ["CC-BY-4.0", "CC-BY-4.0"], registry, mode=Mode.REDISTRIBUTION
        ... )
        >>> verdict.model_dump(mode="json")
        {'verdict': 'ok-with-obligations', 'commercial_use': 'allowed', 'share_alike': 'not_required', 'reason_codes': ['attribution_required']}
    """  # noqa: E501 - a doctest's expected output is one line
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")
    if type(mode) is not Mode:
        raise misuse(mode, "a Mode")
    _iterable(license_ids, "license IDs as a collection of strings")
    codes: set[ReasonCode] = set()
    verified: dict[str, LicenseFacts] = {}
    for license_id in {_checked_license_id(value) for value in license_ids}:
        facts = registry.facts(license_id)
        if facts is None:
            codes.add(ReasonCode.UNVERIFIED)
        else:
            verified[license_id] = facts
            codes |= facts.reason_codes()
    codes |= _pair_codes(verified, registry.compatible)
    return LicenseVerdict(
        verdict=_verdict_of(codes),
        commercial_use=_commercial_use_of(codes),
        share_alike=_share_alike_of(codes),
        reason_codes=tuple(sorted(codes)),
    )


def _checked_license_id(value: object) -> str:
    # The license IDs come from checked records or a checked lock, so another
    # value is a defect in the caller.
    if not is_license_id(value):
        msg = f"{value!r} is not a license ID"
        raise InternalError(msg)
    return value


def _pair_codes(
    verified: Mapping[str, LicenseFacts], compatible: Mapping[str, frozenset[str]]
) -> set[ReasonCode]:
    # The two reason codes that a pair of different verified licenses makes
    # hold. Only licenses that the registry describes are
    # paired, so a hostile set of IDs cannot make this loop longer.
    share_alike = [
        license_id
        for license_id, facts in verified.items()
        if facts.share_alike is Obligation.REQUIRED
    ]
    non_commercial = [
        license_id
        for license_id, facts in verified.items()
        if facts.commercial_use is Permission.FORBIDDEN
    ]
    codes: set[ReasonCode] = set()
    if any(
        not _declared_compatible(first, second, compatible)
        for first, second in itertools.combinations(share_alike, _PAIR)
    ):
        codes.add(ReasonCode.SHARE_ALIKE_CONFLICT)
    if any(first != second for first in share_alike for second in non_commercial):
        codes.add(ReasonCode.SHARE_ALIKE_WITH_NON_COMMERCIAL)
    return codes


def _declared_compatible(
    first: str, second: str, compatible: Mapping[str, frozenset[str]]
) -> bool:
    # A pair is unordered. A registry that names it one way only, as one built
    # by hand could, does not declare it.
    return second in compatible.get(first, frozenset()) and first in compatible.get(
        second, frozenset()
    )


# Each of the next three functions derives one member of the verdict from the
# codes alone, as "The Verdict" in the lock specification states, so that a
# writer and a reader's check of a verdict agree.


def _verdict_of(codes: Iterable[ReasonCode]) -> Verdict:
    classes = {REASON_CLASSES[code] for code in codes}
    if CodeClass.BLOCKING in classes:
        return Verdict.BLOCKED
    if CodeClass.OBLIGATION in classes:
        return Verdict.OK_WITH_OBLIGATIONS
    return Verdict.OK


def _commercial_use_of(codes: set[ReasonCode] | frozenset[ReasonCode]) -> Permission:
    if ReasonCode.COMMERCIAL_USE_FORBIDDEN in codes:
        return Permission.FORBIDDEN
    if ReasonCode.UNVERIFIED in codes or ReasonCode.COMMERCIAL_USE_UNKNOWN in codes:
        return Permission.UNKNOWN
    return Permission.ALLOWED


def _share_alike_of(codes: set[ReasonCode] | frozenset[ReasonCode]) -> Obligation:
    if ReasonCode.SHARE_ALIKE_REQUIRED in codes:
        return Obligation.REQUIRED
    if ReasonCode.UNVERIFIED in codes or ReasonCode.SHARE_ALIKE_UNKNOWN in codes:
        return Obligation.UNKNOWN
    return Obligation.NOT_REQUIRED


def redistribution_allowed(registry: Registry, license_id: str) -> bool:
    """The export gate for one license: may its records be redistributed?

    The gate tests `redistribution` for `allowed`. It never reads "not
    forbidden" as permission, so `unknown`, a license absent from the
    registry, and the two reserved IDs in any letter case all keep a record
    from traveling.

    Args:
        registry: The registry.
        license_id: The license ID of a record.

    Returns:
        `True` exactly when the license is verified and its
        `redistribution` is `allowed`.

    Raises:
        InternalError: If the registry is not a `Registry`, or the value is
            not a license ID.
    """
    if type(registry) is not Registry:
        raise misuse(registry, "a Registry")
    facts = registry.facts(_checked_license_id(license_id))
    return facts is not None and facts.redistribution is Permission.ALLOWED


_LOCK_MODEL = ConfigDict(strict=True, frozen=True, extra="forbid")

# The JSON Schema of licenses, which a custom type cannot derive.
_COUNTS_SCHEMA = {
    "type": "object",
    "propertyNames": {"pattern": f"^{LICENSE_ID.pattern}$"},
    "additionalProperties": {"type": "integer", "minimum": 1, "maximum": MAX_INTEGER},
}


class LicenseCounts(Mapping[str, int]):
    """The `licenses` of a record set: each license ID and its record count.

    A read-only mapping, which hashes by its contents, so that a parsed
    section can be neither changed nor made inconsistent after its checks.
    """

    __slots__ = ("_counts",)

    def __init__(self, counts: Mapping[str, int]) -> None:
        """Hold a copy of the counts.

        Args:
            counts: Each license ID and its count.
        """
        self._counts = dict(counts)

    @override
    def __getitem__(self, license_id: str) -> int:
        return self._counts[license_id]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._counts)

    @override
    def __len__(self) -> int:
        return len(self._counts)

    @override
    def __hash__(self) -> int:
        return hash(frozenset(self._counts.items()))

    @override
    def __repr__(self) -> str:
        return f"LicenseCounts({self._counts!r})"


def _license_counts(value: object) -> LicenseCounts:
    # A lock's licenses object, each license ID with a count of at least 1, as
    # `LicenseCounts`. A `LicenseCounts` given from Python is checked again.
    if type(value) is LicenseCounts:
        value = dict(value)
    if type(value) is not dict:
        msg = f"licenses must be an object, not {type(value).__name__}"
        raise ValueError(msg)
    counts: dict[str, int] = {}
    for license_id, count in value.items():
        if not is_license_id(license_id):
            msg = f"{license_id!r} is not a license ID"
            raise ValueError(msg)
        if type(count) is not int or not 1 <= count <= MAX_INTEGER:
            msg = f"the count of {license_id} is {count!r}, not 1 to 2^53 - 1"
            raise ValueError(msg)
        counts[license_id] = count
    return LicenseCounts(counts)


def _counts_as_dict(counts: LicenseCounts) -> dict[str, int]:
    return dict(counts)


def _as_tuple(value: object) -> object:
    # A lock's array arrives as a list, which strict validation refuses for
    # a tuple; a tuple keeps the section immutable.
    return tuple(value) if type(value) is list else value


def _as_member(kind: type[StrEnum], value: object) -> object:
    # A lock is validated from its parsed JSON, where a state is a string.
    # Strict validation takes only a member, so an exact string becomes one
    # here, and anything else is left for strict validation to refuse.
    return kind(value) if type(value) is str else value


def _digest_string(value: str) -> str:
    if not is_digest_string(value):
        msg = f"{value!r} is not a digest string"
        raise ValueError(msg)
    return value


def _record_set_name(value: str) -> str:
    if RECORD_SET_NAME.fullmatch(value) is None:
        msg = f"{value!r} is not a record-set name"
        raise ValueError(msg)
    return value


def _registry_version(value: str) -> str:
    if REGISTRY_VERSION.fullmatch(value) is None:
        msg = f"{value!r} is not a registry version"
        raise ValueError(msg)
    return value


def _require(problem: str | None) -> None:
    if problem is not None:
        raise ValueError(problem)


def _validated_copy[ModelT: BaseModel](
    model: ModelT, update: Mapping[str, object] | None
) -> ModelT:
    members = {name: getattr(model, name) for name in type(model).model_fields}
    members.update(update or {})
    return type(model).model_validate(members)


class _LockSection(BaseModel):
    """What every model of the section shares: strict, frozen, and closed.

    Every member is immutable, so a section is hashable, and no check can be
    undone after it passed. `model_copy` validates its result as a new section
    is validated. `model_construct` skips validation, as pydantic documents,
    and is not part of this module's interface.
    """

    model_config = _LOCK_MODEL

    @override
    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        """Return a copy with `update` applied, validated as a new instance.

        Args:
            update: Members to replace.
            deep: Ignored: every member is immutable, so a copy can share them.

        Returns:
            The copy.

        Raises:
            ValidationError: If the copy breaks a rule of the section.
        """
        del deep
        return _validated_copy(self, update)


class RegistryReference(_LockSection):
    """`licensing.registry`: the registry that assessed the licenses.

    Attributes:
        version: The registry's own version.
        sha256: The digest string of the registry file's bytes, as the engine
            loaded them.
    """

    version: Annotated[str, AfterValidator(_registry_version)]
    sha256: Annotated[str, AfterValidator(_digest_string)]


class RecordSetLicensing(_LockSection):
    """One element of `licensing.record_sets`.

    Attributes:
        name: The record set's name.
        license_root_sha256: Its license root.
        licenses: Each license ID that a record carries, with the number of
            records that carry it: at least 1.
    """

    # `LicenseCounts` is not a pydantic type, so it is checked by its own
    # validator, and pydantic only confirms the instance.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: Annotated[str, AfterValidator(_record_set_name)]
    license_root_sha256: Annotated[str, AfterValidator(_digest_string)]
    licenses: Annotated[
        LicenseCounts,
        BeforeValidator(_license_counts),
        PlainSerializer(_counts_as_dict, return_type=dict[str, int]),
        WithJsonSchema(_COUNTS_SCHEMA),
    ]


class LicenseVerdict(_LockSection):
    """`licensing.verdict`: the verdict object.

    Validation applies the reader's check of a verdict against its codes:
    `verdict`, `commercial_use`, and `share_alike` must follow from the
    reason codes, and each combined code must come with its parts.

    Attributes:
        verdict: `ok`, `ok-with-obligations`, or `blocked`.
        commercial_use: Whether the set may be used commercially.
        share_alike: Whether the set carries a share-alike obligation.
        reason_codes: The codes that hold, sorted, without repeats.
    """

    verdict: Annotated[Verdict, BeforeValidator(functools.partial(_as_member, Verdict))]
    commercial_use: Annotated[
        Permission, BeforeValidator(functools.partial(_as_member, Permission))
    ]
    share_alike: Annotated[
        Obligation, BeforeValidator(functools.partial(_as_member, Obligation))
    ]
    reason_codes: Annotated[
        tuple[
            Annotated[
                ReasonCode, BeforeValidator(functools.partial(_as_member, ReasonCode))
            ],
            ...,
        ],
        BeforeValidator(_as_tuple),
    ]

    @model_validator(mode="after")
    def _follows_from_its_codes(self) -> Self:
        _require(_verdict_problem(self))
        return self


class Licensing(_LockSection):
    """`licensing`: the license assessment of a lock.

    Validation checks everything that the section holds on its own: each
    member's form, the order of `record_sets`, and the reader's check of the
    verdict. That check holds the verdict to its own codes, and it requires
    the code `unverified` when a record carries a reserved license ID, in any
    letter case. A reserved ID is unverified under every registry, so without
    the check a lock could call a set with unverified records `ok`. The
    rules that tie the section to `content` are in `check_record_counts`.

    Attributes:
        registry: The registry that assessed the licenses.
        record_sets: One element per record set of `content`, sorted by
            name.
        verdict: The verdict over every license of the lock.
    """

    registry: RegistryReference
    record_sets: Annotated[tuple[RecordSetLicensing, ...], BeforeValidator(_as_tuple)]
    verdict: LicenseVerdict

    @model_validator(mode="after")
    def _holds_together(self) -> Self:
        _require(_licensing_problem(self))
        return self

    def license_ids(self) -> frozenset[str]:
        """Return the set `S` of distinct license IDs over all record sets.

        Returns:
            The set that the verdict is a function of.
        """
        return _license_ids_of(self.record_sets)

    def check_record_counts(self, record_sets: Sequence[tuple[str, int]]) -> None:
        """Check the section against the record sets of `content`.

        The section holds one element for each record set, with the same
        names in the same order, and license counts that sum to the record
        count.

        Args:
            record_sets: The `name` and `records` of each element of
                `content.record_sets`, in order.

        Raises:
            LockStructureError: If the names or their order differ, or a
                record set's counts do not sum to its record count.
            InternalError: If the argument is not a sequence of pairs of a
                name and a count.
        """
        _check_record_counts(self.record_sets, record_sets)


def parse_licensing(value: object) -> Licensing:
    """Check a lock's parsed `licensing` member.

    Args:
        value: The parsed JSON value of the member.

    Returns:
        The section, which cannot be changed.

    Raises:
        LockStructureError: If it breaks a rule that `Licensing` checks. The
            message names the first member at fault.
    """
    try:
        return Licensing.model_validate(value)
    except ValidationError as error:
        raise LockStructureError(_first_problem(error)) from error


def _first_problem(error: ValidationError) -> str:
    detail = error.errors()[0]
    path = "licensing" + "".join(
        f"[{step}]" if type(step) is int else f".{step}" for step in detail["loc"]
    )
    # A `ValueError` from a check of this module carries its own message, which
    # pydantic's "Value error, " would only prefix.
    if detail["type"] == "value_error":
        return f"{path}: {detail['ctx']['error']}"
    return f"{path}: {detail['msg']}"


def _verdict_problem(verdict: LicenseVerdict) -> str | None:
    """Check that a verdict object agrees with its own reason codes.

    A reader cannot tell which codes hold without the registry, but it can
    tell whether the verdict object agrees with its own codes.

    Args:
        verdict: The verdict object.

    Returns:
        What is wrong, or `None` when the object is consistent.
    """
    codes = verdict.reason_codes
    if any(before >= after for before, after in itertools.pairwise(codes)):
        return "reason_codes must be sorted, without repeats"
    present = frozenset(codes)
    for name, stored, expected in (
        ("verdict", verdict.verdict, _verdict_of(present)),
        ("commercial_use", verdict.commercial_use, _commercial_use_of(present)),
        ("share_alike", verdict.share_alike, _share_alike_of(present)),
    ):
        if stored is not expected:
            return f"{name} is {stored}, but its reason codes give {expected}"
    if (
        ReasonCode.SHARE_ALIKE_CONFLICT in present
        and ReasonCode.SHARE_ALIKE_REQUIRED not in present
    ):
        return "share_alike_conflict holds without share_alike_required"
    if ReasonCode.SHARE_ALIKE_WITH_NON_COMMERCIAL in present and not (
        ReasonCode.SHARE_ALIKE_REQUIRED in present
        and ReasonCode.COMMERCIAL_USE_FORBIDDEN in present
    ):
        return (
            "share_alike_with_non_commercial holds without both"
            " share_alike_required and commercial_use_forbidden"
        )
    return None


def _licensing_problem(licensing: Licensing) -> str | None:
    names = [entry.name for entry in licensing.record_sets]
    if any(before >= after for before, after in itertools.pairwise(names)):
        return "record_sets must be sorted by name, without repeats"
    # A reserved ID is unverified under every registry, so this part of the
    # verdict can be checked without one.
    reserved = sorted(filter(is_reserved_license, licensing.license_ids()))
    if reserved and ReasonCode.UNVERIFIED not in licensing.verdict.reason_codes:
        return f"a record carries {reserved[0]}, so 'unverified' must be present"
    return None


def _license_ids_of(record_sets: Iterable[RecordSetLicensing]) -> frozenset[str]:
    return frozenset(
        license_id for entry in record_sets for license_id in entry.licenses
    )


def _check_record_counts(
    entries: Sequence[RecordSetLicensing], record_sets: Sequence[tuple[str, int]]
) -> None:
    if not isinstance(record_sets, Sequence) or isinstance(record_sets, str):
        raise misuse(record_sets, "a sequence of names and record counts")
    names: list[str] = []
    records: dict[str, int] = {}
    for item in record_sets:
        if (
            type(item) is not tuple
            or len(item) != _PAIR
            or type(item[0]) is not str
            or type(item[1]) is not int
        ):
            raise misuse(item, "a record set's name and record count as a pair")
        names.append(item[0])
        records[item[0]] = item[1]
    # The names of entries are sorted without repeats, so equal lists also
    # mean that content repeats no name.
    if [entry.name for entry in entries] != names:
        msg = (
            "licensing.record_sets must name the record sets of content, in the"
            " same order"
        )
        raise LockStructureError(msg)
    for entry in entries:
        if sum(entry.licenses.values()) != records[entry.name]:
            msg = (
                f"licensing.record_sets[{entry.name}].licenses: counts must sum to"
                " the record count"
            )
            raise LockStructureError(msg)
