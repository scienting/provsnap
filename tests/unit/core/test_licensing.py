# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for license facts, the registry, the verdict, and the `licensing` section.

Covers "`licensing`" and "The Verdict" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0030. Every license ID here is a
`LicenseRef-test-` identifier, and every fact is a test input, not a statement
about a real license.
"""

import copy
import datetime as dt
import string
from collections.abc import Callable, Iterator, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any, override

import pytest
from exact_errors import raises_exactly, untyped
from pydantic import ValidationError

from provsnap._core import license_ids
from provsnap._core.canonical import MAX_INTEGER, digest
from provsnap._core.errors import (
    ColumnMismatchError,
    InternalError,
    InvalidRegistryError,
    LockStructureError,
    TypeMismatchError,
)
from provsnap._core.license_ids import fold_case, is_reserved_license
from provsnap._core.licensing import (
    _FACT_CODES,
    _FACTS,
    _LOCK_MODEL,
    _PAIR,
    _RECORD_SET_MEMBERS,
    _REGISTRY_MEMBERS,
    _RULE_MEMBERS,
    ASCII_WHITESPACE,
    ASSIGNED_COLUMNS,
    CONFLICT,
    MAX_STATEMENT_URL_LENGTH,
    REASON_CLASSES,
    REGISTRY_VERSION,
    RESERVED_LICENSES,
    RULE_ID,
    STATEMENT_URL,
    UNVERIFIED,
    Assignment,
    CodeClass,
    LicenseCounts,
    LicenseFacts,
    LicenseVerdict,
    Licensing,
    Mode,
    Obligation,
    Permission,
    ReasonCode,
    RecordSetLicensing,
    Registry,
    RegistryReference,
    Rule,
    Verdict,
    assign_license,
    compute_verdict,
    load_registry,
    parse_licensing,
    read_registry,
    redistribution_allowed,
)

ASCII = [chr(code) for code in range(128)]

PD = "LicenseRef-test-public-domain"
BY = "LicenseRef-test-attribution"
SA = "LicenseRef-test-share-alike"
SA2 = "LicenseRef-test-share-alike-2"
NC = "LicenseRef-test-non-commercial"
ABSENT = "LicenseRef-test-absent"

CASE_VARIANTS = [
    "licenseref-provsnap-unverified",
    "LICENSEREF-PROVSNAP-UNVERIFIED",
    "LicenseRef-Provsnap-Unverified",
    "licenseref-provsnap-conflict",
    "LicenseRef-provsnap-CONFLICT",
]
"""Spellings of the reserved IDs in other letter cases."""

LOOKALIKES = [
    "LicenseRef-provsnap-unverif\u0131ed",
    "\u212aicenseRef-provsnap-conflict",
    "LicenseRef-provsnap-unverified\u200b",
]
"""Non-ASCII spellings that only Unicode case folding would make reserved."""


ANNOTATIONS = "pubchem.annotations"
KEY_COLUMNS = ["license_note", "license_url", "source_name"]


def _facts(
    redistribution: str = "allowed",
    commercial_use: str = "allowed",
    share_alike: str = "not_required",
    attribution: str = "not_required",
) -> dict[str, object]:
    return {
        "redistribution": redistribution,
        "commercial_use": commercial_use,
        "share_alike": share_alike,
        "attribution": attribution,
    }


STATEMENT = "https://example.org/terms"
CHECKED_ON = "2026-11-28"


def _rule(record_set: str, license_id: str, **match: object) -> dict[str, object]:
    # Each key column of the record set that `match` leaves out, or gives as
    # `None`, goes to the rule's `null` list, so that the rule gives every one.
    columns = KEY_COLUMNS if record_set == ANNOTATIONS else []
    return {
        "record_set": record_set,
        "match": {
            column: value for column, value in match.items() if value is not None
        },
        "null": [column for column in columns if match.get(column) is None],
        "license": license_id,
        "statement_url": STATEMENT,
        "checked_on": CHECKED_ON,
    }


def _document(**members: object) -> dict[str, Any]:
    document: dict[str, Any] = {
        "version": "2026.11.0",
        "licenses": {
            PD: _facts(),
            BY: _facts(attribution="required"),
            SA: _facts(share_alike="required", attribution="required"),
            SA2: _facts(share_alike="required", attribution="required"),
            NC: _facts(commercial_use="forbidden", attribution="required"),
        },
        "share_alike_compatible": [],
        "record_sets": {
            ANNOTATIONS: {"columns": list(KEY_COLUMNS)},
            "pubchem.compounds": {"columns": []},
        },
        "rules": {
            "pubchem.compounds.default": _rule("pubchem.compounds", PD),
            "pubchem.annotations.by": _rule(
                ANNOTATIONS,
                BY,
                source_name="Source A",
                license_note="Attribution note",
                license_url="https://example.org/a",
            ),
            "pubchem.annotations.pd": _rule(
                ANNOTATIONS, PD, source_name="Source B", license_note="Public note"
            ),
            "pubchem.annotations.nc": _rule(
                ANNOTATIONS, NC, source_name="Source C", license_note="NC note"
            ),
        },
    }
    document.update(members)
    return document


REGISTRY = load_registry(_document())


def _key(
    source_name: str | None = None,
    license_note: str | None = None,
    license_url: str | None = None,
) -> dict[str, str | None]:
    return {
        "source_name": source_name,
        "license_note": license_note,
        "license_url": license_url,
    }


def _verdict(*license_ids: str, registry: Registry = REGISTRY) -> LicenseVerdict:
    return compute_verdict(license_ids, registry, mode=Mode.REDISTRIBUTION)


def _rejected(document: object, message: str) -> None:
    with raises_exactly(InvalidRegistryError, message):
        load_registry(document)


def test_the_reserved_license_ids_are_those_of_the_specification() -> None:
    """The lock specification reserves exactly two license IDs."""
    assert UNVERIFIED == "LicenseRef-provsnap-unverified"
    assert CONFLICT == "LicenseRef-provsnap-conflict"
    assert {UNVERIFIED, CONFLICT} == RESERVED_LICENSES


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        (Permission, ["allowed", "unknown", "forbidden"]),
        (Obligation, ["not_required", "unknown", "required"]),
        (Verdict, ["ok", "ok-with-obligations", "blocked"]),
        (CodeClass, ["blocking", "obligation"]),
        (Mode, ["redistribution"]),
        (
            ReasonCode,
            [
                "unverified",
                "redistribution_forbidden",
                "redistribution_unknown",
                "share_alike_unknown",
                "share_alike_conflict",
                "share_alike_with_non_commercial",
                "commercial_use_forbidden",
                "commercial_use_unknown",
                "share_alike_required",
                "attribution_required",
                "attribution_unknown",
            ],
        ),
    ],
)
def test_each_enumeration_is_closed(kind: type[StrEnum], values: list[str]) -> None:
    """Exactly the members of "The Verdict" in the lock specification, in order."""
    assert [member.value for member in kind] == values
    for extra in ("maybe", "", "ALLOWED", "ok_with_obligations"):
        with pytest.raises(ValueError, match="is not a valid"):
            kind(extra)


def test_each_reason_code_has_the_class_of_the_specification() -> None:
    """Six blocking codes and five obligations, as the lock specification has them."""
    blocking = {
        "unverified",
        "redistribution_forbidden",
        "redistribution_unknown",
        "share_alike_unknown",
        "share_alike_conflict",
        "share_alike_with_non_commercial",
    }
    assert set(REASON_CLASSES) == set(ReasonCode)
    for code, kind in REASON_CLASSES.items():
        assert kind is (
            CodeClass.BLOCKING if code in blocking else CodeClass.OBLIGATION
        )
    assert isinstance(REASON_CLASSES, MappingProxyType)


SPECIFICATION_FACT_CODES = {
    ("redistribution", "forbidden"): "redistribution_forbidden",
    ("redistribution", "unknown"): "redistribution_unknown",
    ("commercial_use", "forbidden"): "commercial_use_forbidden",
    ("commercial_use", "unknown"): "commercial_use_unknown",
    ("share_alike", "required"): "share_alike_required",
    ("share_alike", "unknown"): "share_alike_unknown",
    ("attribution", "required"): "attribution_required",
    ("attribution", "unknown"): "attribution_unknown",
}
"""The rows of the verdict's table of reason codes that one license decides."""


def test_the_fact_codes_are_those_of_the_specification() -> None:
    """Each fact state that makes a code hold, and the four facts' kinds."""
    assert {
        (fact, str(state)): str(code) for (fact, state), code in _FACT_CODES.items()
    } == SPECIFICATION_FACT_CODES
    assert dict(_FACTS) == {
        "redistribution": Permission,
        "commercial_use": Permission,
        "share_alike": Obligation,
        "attribution": Obligation,
    }


def _every_facts() -> Iterator[LicenseFacts]:
    for redistribution in Permission:
        for commercial_use in Permission:
            for share_alike in Obligation:
                for attribution in Obligation:
                    yield LicenseFacts(
                        redistribution, commercial_use, share_alike, attribution
                    )


@pytest.mark.parametrize("facts", list(_every_facts()), ids=str)
def test_one_license_makes_the_codes_of_its_facts_hold(facts: LicenseFacts) -> None:
    """All 81 combinations of states, against the verdict's table of reason codes."""
    states = {
        "redistribution": facts.redistribution.value,
        "commercial_use": facts.commercial_use.value,
        "share_alike": facts.share_alike.value,
        "attribution": facts.attribution.value,
    }
    expected = {
        code
        for (fact, state), code in SPECIFICATION_FACT_CODES.items()
        if states[fact] == state
    }
    assert {str(code) for code in facts.reason_codes()} == expected


def _alphabet(pattern: Callable[[str], object], template: str) -> set[str]:
    return {c for c in ASCII if pattern(template.replace("#", c, 1)) is not None}


def test_the_registry_version_follows_its_grammar() -> None:
    """The pattern `^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$` of the lock specification."""
    alphanumeric = set(string.ascii_letters + string.digits)
    assert _alphabet(REGISTRY_VERSION.fullmatch, "#") == alphanumeric
    assert _alphabet(REGISTRY_VERSION.fullmatch, "a#") == alphanumeric | set(".+_-")
    assert REGISTRY_VERSION.fullmatch("a" * 64)
    assert not REGISTRY_VERSION.fullmatch("a" * 65)
    assert not REGISTRY_VERSION.fullmatch("")


def test_a_rule_id_follows_its_grammar() -> None:
    """`^[a-z0-9][a-z0-9._-]{0,127}$`."""
    first = set(string.ascii_lowercase + string.digits)
    assert _alphabet(RULE_ID.fullmatch, "#") == first
    assert _alphabet(RULE_ID.fullmatch, "a#") == first | set("._-")
    assert RULE_ID.fullmatch("a" * 128)
    assert not RULE_ID.fullmatch("a" * 129)
    assert not RULE_ID.fullmatch("")


def test_trimming_removes_the_six_ascii_whitespace_characters_only() -> None:
    """The six ASCII whitespace characters, and none that only Unicode defines."""
    assert sorted(ASCII_WHITESPACE) == sorted(" \t\n\r\f\v")
    assert len(ASCII_WHITESPACE) == 6
    assert {"_license", "_license_rule"} == ASSIGNED_COLUMNS


def test_a_statement_url_follows_its_grammar() -> None:
    """`https://`, a host of letters, digits, `.`, and `-`, then a path."""
    host = set(string.ascii_letters + string.digits)
    assert _alphabet(STATEMENT_URL.fullmatch, "https://#") == host
    assert _alphabet(STATEMENT_URL.fullmatch, "https://a#") == host | set(".-/")
    printable = {chr(code) for code in range(0x21, 0x7F)}
    assert _alphabet(STATEMENT_URL.fullmatch, "https://a/#") == printable
    assert not STATEMENT_URL.fullmatch("https://")
    assert MAX_STATEMENT_URL_LENGTH == 2048


def test_letter_case_is_folded_by_an_ascii_table() -> None:
    """A to Z become a to z, and every other character stays as it is."""
    assert fold_case(string.ascii_uppercase) == string.ascii_lowercase
    others = "".join(
        chr(code) for code in range(256) if chr(code) not in string.ascii_uppercase
    )
    assert fold_case(others) == others
    # The Kelvin sign and the dotted capital I fold to ASCII under Unicode.
    assert fold_case("\u212a\u0130") == "\u212a\u0130"
    folded = {fold_case(license_id) for license_id in RESERVED_LICENSES}
    assert folded == license_ids._RESERVED_FOLDED  # noqa: SLF001 - a constant under test
    assert {
        "licenseref-provsnap-unverified",
        "licenseref-provsnap-conflict",
    } == folded
    assert all(map(is_reserved_license, RESERVED_LICENSES))


def test_the_registry_tables_have_exactly_their_members() -> None:
    """The member sets that the loader requires, and nothing else."""
    assert {
        "version",
        "licenses",
        "share_alike_compatible",
        "record_sets",
        "rules",
    } == _REGISTRY_MEMBERS
    assert {"columns"} == _RECORD_SET_MEMBERS
    assert {
        "record_set",
        "match",
        "license",
        "statement_url",
        "checked_on",
    } == _RULE_MEMBERS
    assert _PAIR == 2


def test_a_registry_loads_with_its_facts_pairs_columns_and_rules() -> None:
    """Every part of a valid document reaches the registry."""
    document = _document(share_alike_compatible=[[SA, SA2]])
    registry = load_registry(document)
    assert registry.version == "2026.11.0"
    assert registry.licenses[NC] == LicenseFacts(
        Permission.ALLOWED,
        Permission.FORBIDDEN,
        Obligation.NOT_REQUIRED,
        Obligation.REQUIRED,
    )
    assert set(registry.licenses) == {PD, BY, SA, SA2, NC}
    assert dict(registry.compatible) == {SA: {SA2}, SA2: {SA}}
    assert dict(registry.columns) == {
        ANNOTATIONS: ("license_note", "license_url", "source_name"),
        "pubchem.compounds": (),
    }
    rule = registry.rules[ANNOTATIONS, ("Public note", None, "Source B")]
    assert rule == Rule(
        "pubchem.annotations.pd",
        ANNOTATIONS,
        ("Public note", None, "Source B"),
        PD,
        STATEMENT,
        dt.date(2026, 11, 28),
    )
    assert registry.rules["pubchem.compounds", ()].license == PD
    assert len(registry.rules) == 4


def test_a_loaded_registry_cannot_change() -> None:
    """Its mappings are read-only views."""
    for mapping in (
        REGISTRY.licenses,
        REGISTRY.compatible,
        REGISTRY.columns,
        REGISTRY.rules,
    ):
        assert isinstance(mapping, MappingProxyType)
    with pytest.raises(AttributeError):
        REGISTRY.version = "2"  # ty: ignore[invalid-assignment]


def test_an_empty_registry_loads() -> None:
    """Nothing but the five members, all empty."""
    registry = load_registry(
        {
            "version": "1",
            "licenses": {},
            "share_alike_compatible": [],
            "record_sets": {},
            "rules": {},
        }
    )
    assert registry.licenses == {}
    assert registry.rules == {}


def test_a_registry_gives_facts_only_for_verified_licenses() -> None:
    """A reserved ID or a license absent from the registry has no facts."""
    assert REGISTRY.facts(PD) is REGISTRY.licenses[PD]
    assert REGISTRY.facts(ABSENT) is None
    for license_id in sorted(RESERVED_LICENSES):
        assert REGISTRY.facts(license_id) is None
    described = Registry("1", {UNVERIFIED: REGISTRY.licenses[PD]}, {}, {}, {})
    assert described.facts(UNVERIFIED) is None


@pytest.mark.parametrize("document", [None, [], "registry", MappingProxyType({})])
def test_the_registry_is_a_table(document: object) -> None:
    """A document that is not a dict, even a read-only mapping, is rejected."""
    _rejected(document, "the registry must be a table")


def test_every_member_of_the_registry_is_required() -> None:
    """No member has a default."""
    document = _document()
    del document["licenses"], document["rules"]
    _rejected(document, "the registry lacks licenses, rules")


def test_an_unknown_member_of_the_registry_is_rejected() -> None:
    """Fail closed on a member the loader does not know."""
    _rejected(
        _document(notes="x", aliases={}),
        "the registry has the unknown member aliases",
    )


def test_a_key_that_is_not_a_string_is_rejected() -> None:
    """Every key of every table is a string."""
    document = _document()
    document[untyped(1)] = "x"
    _rejected(document, "the registry has a key that is not a string")
    document = _document()
    document["licenses"][None] = _facts()
    _rejected(document, "licenses has a key that is not a string")


@pytest.mark.parametrize("version", [1, None, "", " 1", "1 ", "a" * 65, "-1", "1/2"])
def test_the_version_follows_its_grammar(version: object) -> None:
    """The version that `licensing.registry.version` will hold."""
    _rejected(
        _document(version=version),
        f"the registry's version {version!r} is not 1 to 64 letters, digits,"
        " '.', '+', '_', or '-' that start with a letter or digit",
    )


@pytest.mark.parametrize("member", ["licenses", "record_sets", "rules"])
def test_each_map_of_the_registry_is_a_table(member: str) -> None:
    """`licenses`, `record_sets`, and `rules` are tables."""
    _rejected(_document(**{member: []}), f"{member} must be a table")


@pytest.mark.parametrize("license_id", ["", "CC BY", "-x", "a" * 129])
def test_a_described_license_has_a_license_id(license_id: str) -> None:
    """The license-ID grammar of "`licensing`" in the lock specification."""
    document = _document(licenses={license_id: _facts()})
    _rejected(document, f"{license_id!r} is not a license ID")


@pytest.mark.parametrize("license_id", sorted(RESERVED_LICENSES))
def test_the_registry_may_not_describe_a_reserved_license(license_id: str) -> None:
    """A reserved ID is unverified whatever a registry says."""
    document = _document(licenses={license_id: _facts()})
    _rejected(
        document, f"{license_id} is reserved, so the registry may not describe it"
    )


@pytest.mark.parametrize("license_id", CASE_VARIANTS)
def test_the_registry_may_not_describe_a_reserved_license_in_any_case(
    license_id: str,
) -> None:
    """A reserved ID with permissive facts, in another case, would read as `ok`."""
    document = _document(licenses={license_id: _facts()}, rules={})
    _rejected(
        document, f"{license_id} is reserved, so the registry may not describe it"
    )


@pytest.mark.parametrize("license_id", LOOKALIKES)
def test_a_non_ascii_lookalike_fails_the_grammar(license_id: str) -> None:
    """A license ID is ASCII, so no Unicode spelling reaches the case check."""
    document = _document(licenses={license_id: _facts()}, rules={})
    _rejected(document, f"{license_id!r} is not a license ID")


@pytest.mark.parametrize(
    ("first", "second"),
    [(NC, NC.upper()), ("LicenseRef-test-x", "licenseref-test-X")],
)
def test_two_license_ids_that_differ_only_in_case_are_rejected(
    first: str, second: str
) -> None:
    """A record's letter case must never choose its facts."""
    licenses = {first: _facts(), second: _facts(commercial_use="forbidden")}
    _rejected(
        _document(licenses=licenses, rules={}),
        f"{first} and {second} differ only in letter case",
    )


def test_a_license_entry_is_a_table() -> None:
    """Its facts are members of a table."""
    _rejected(_document(licenses={PD: "allowed"}), f"the license {PD} must be a table")


@pytest.mark.parametrize(
    "fact", ["redistribution", "commercial_use", "share_alike", "attribution"]
)
def test_every_fact_is_required(fact: str) -> None:
    """No fact has a default: a missing fact fails at load."""
    facts = _facts()
    del facts[fact]
    _rejected(_document(licenses={PD: facts}), f"the license {PD} lacks {fact}")


def test_an_unknown_fact_is_rejected() -> None:
    """Only the four facts of "The Verdict" in the lock specification."""
    facts = _facts() | {"derivatives": "allowed"}
    _rejected(
        _document(licenses={PD: facts}),
        f"the license {PD} has the unknown member derivatives",
    )


@pytest.mark.parametrize(
    ("fact", "value", "states"),
    [
        ("redistribution", "yes", "allowed, unknown, forbidden"),
        ("redistribution", "required", "allowed, unknown, forbidden"),
        ("commercial_use", "not_required", "allowed, unknown, forbidden"),
        ("commercial_use", True, "allowed, unknown, forbidden"),
        ("share_alike", "allowed", "not_required, unknown, required"),
        ("share_alike", False, "not_required, unknown, required"),
        ("attribution", "forbidden", "not_required, unknown, required"),
        ("attribution", None, "not_required, unknown, required"),
        ("attribution", Obligation.REQUIRED, "not_required, unknown, required"),
        ("redistribution", "Allowed", "allowed, unknown, forbidden"),
        ("redistribution", " allowed", "allowed, unknown, forbidden"),
    ],
)
def test_each_fact_takes_one_of_its_three_states(
    fact: str, value: object, states: str
) -> None:
    """Booleans, another kind's states, and near misses are all rejected."""
    facts = _facts() | {fact: value}
    _rejected(
        _document(licenses={PD: facts}),
        f"the license {PD}: {fact} is {value!r}, not one of {states}",
    )


@pytest.mark.parametrize(
    "facts",
    [
        ("allowed", "allowed", "not_required", "not_required"),
        ("forbidden", "unknown", "required", "unknown"),
        ("unknown", "forbidden", "unknown", "required"),
    ],
)
def test_each_state_loads_as_its_member(facts: tuple[str, str, str, str]) -> None:
    """Every state of each kind is accepted and becomes the enumeration member."""
    loaded = load_registry(_document(licenses={PD: _facts(*facts)}, rules={})).licenses[
        PD
    ]
    assert (
        loaded.redistribution,
        loaded.commercial_use,
        loaded.share_alike,
        loaded.attribution,
    ) == (
        Permission(facts[0]),
        Permission(facts[1]),
        Obligation(facts[2]),
        Obligation(facts[3]),
    )
    assert type(loaded.redistribution) is Permission
    assert type(loaded.share_alike) is Obligation


def test_license_facts_hold_only_states_of_their_kind() -> None:
    """A bare string, or a state of the other kind, is a defect in the caller."""
    allowed, required = Permission.ALLOWED, Obligation.REQUIRED
    with raises_exactly(
        InternalError, "expected a state of Permission as redistribution, not str"
    ):
        LicenseFacts(untyped("allowed"), allowed, required, required)
    with raises_exactly(
        InternalError,
        "expected a state of Permission as commercial_use, not Obligation",
    ):
        LicenseFacts(allowed, untyped(required), required, required)
    with raises_exactly(
        InternalError, "expected a state of Obligation as share_alike, not Permission"
    ):
        LicenseFacts(allowed, allowed, untyped(allowed), required)
    with raises_exactly(
        InternalError, "expected a state of Obligation as attribution, not str"
    ):
        LicenseFacts(allowed, allowed, required, untyped("required"))


def test_compatible_pairs_are_an_array_of_pairs() -> None:
    """Each pair is an array of exactly two license IDs."""
    _rejected(
        _document(share_alike_compatible={}), "share_alike_compatible must be an array"
    )
    for pair in ([SA], [SA, SA2, PD], (SA, SA2), "ab"):
        _rejected(
            _document(share_alike_compatible=[pair]),
            f"share_alike_compatible holds {pair!r}, which is not a pair",
        )


@pytest.mark.parametrize("other", [ABSENT, UNVERIFIED, 5, None])
def test_a_compatible_pair_names_described_licenses(other: object) -> None:
    """Both members of a pair must be licenses that the registry describes."""
    for pair in ([SA, other], [other, SA]):
        _rejected(
            _document(share_alike_compatible=[pair]),
            f"share_alike_compatible names {other!r}, which the registry does not"
            " describe",
        )


def test_a_license_is_not_paired_with_itself() -> None:
    """A pair is two different licenses."""
    _rejected(
        _document(share_alike_compatible=[[SA, SA]]),
        f"share_alike_compatible pairs {SA} with itself",
    )


@pytest.mark.parametrize("second", [[SA, SA2], [SA2, SA]])
def test_a_compatible_pair_is_not_repeated(second: list[str]) -> None:
    """A pair is unordered, so it is a repeat in either order."""
    _rejected(
        _document(share_alike_compatible=[[SA, SA2], second]),
        f"share_alike_compatible holds the pair {second[0]} and {second[1]} twice",
    )


def test_compatibility_is_symmetric_and_collects_every_partner() -> None:
    """One license may be compatible with several others."""
    registry = load_registry(_document(share_alike_compatible=[[SA, SA2], [SA, NC]]))
    assert dict(registry.compatible) == {SA: {SA2, NC}, SA2: {SA}, NC: {SA}}
    assert all(type(partners) is frozenset for partners in registry.compatible.values())


@pytest.mark.parametrize("name", ["pubchem", "Pubchem.x", "a.b.c", "pubchem.", ".x"])
def test_a_record_set_with_rules_has_a_record_set_name(name: str) -> None:
    """The record-set name grammar of "Record Sets" in the lock specification."""
    _rejected(
        _document(record_sets={name: {"columns": []}}, rules={}),
        f"{name!r} is not a record-set name",
    )


def test_a_record_set_entry_holds_exactly_its_columns() -> None:
    """The entry is a table whose one member is `columns`, an array."""
    where = f"the record set {ANNOTATIONS}"
    _rejected(
        _document(record_sets={ANNOTATIONS: []}, rules={}), f"{where} must be a table"
    )
    _rejected(
        _document(record_sets={ANNOTATIONS: {}}, rules={}), f"{where} lacks columns"
    )
    _rejected(
        _document(record_sets={ANNOTATIONS: {"columns": [], "x": 1}}, rules={}),
        f"{where} has the unknown member x",
    )
    _rejected(
        _document(record_sets={ANNOTATIONS: {"columns": "license_note"}}, rules={}),
        f"{where}: columns must be an array",
    )


@pytest.mark.parametrize("column", ["Note", "a b", "", 5, None, "a" * 65])
def test_a_key_column_has_a_column_name(column: object) -> None:
    """The column-name grammar of "Columns and Names" in the lock specification."""
    _rejected(
        _document(record_sets={ANNOTATIONS: {"columns": [column]}}, rules={}),
        f"the record set {ANNOTATIONS}: {column!r} is not a column name",
    )


@pytest.mark.parametrize("column", sorted(ASSIGNED_COLUMNS))
def test_no_rule_matches_on_what_license_assignment_writes(column: str) -> None:
    """A rule cannot depend on its own output."""
    _rejected(
        _document(record_sets={ANNOTATIONS: {"columns": [column]}}, rules={}),
        f"the record set {ANNOTATIONS}: license assignment writes {column}",
    )


def test_other_reserved_columns_may_be_key_columns() -> None:
    """A rule may match on the source or release of a record."""
    registry = load_registry(
        _document(
            record_sets={ANNOTATIONS: {"columns": ["_release", "_source"]}}, rules={}
        )
    )
    assert registry.columns[ANNOTATIONS] == ("_release", "_source")


@pytest.mark.parametrize("columns", [["b", "a"], ["a", "a"], ["a", "c", "b"]])
def test_key_columns_are_sorted_without_repeats(columns: list[str]) -> None:
    """One spelling for each set of key columns."""
    _rejected(
        _document(record_sets={ANNOTATIONS: {"columns": columns}}, rules={}),
        f"the record set {ANNOTATIONS}: columns must be sorted, without repeats",
    )


@pytest.mark.parametrize("rule_id", ["", "Rule", "a b", "-a", "a" * 129])
def test_a_rule_has_a_rule_id(rule_id: str) -> None:
    """The grammar of `RULE_ID`."""
    _rejected(
        _document(rules={rule_id: _rule("pubchem.compounds", PD)}),
        f"{rule_id!r} is not a rule ID",
    )


def test_a_rule_holds_exactly_its_three_members() -> None:
    """`record_set`, `match`, and `license`, with no default."""
    _rejected(_document(rules={"r": "x"}), "the rule r must be a table")
    rule = _rule("pubchem.compounds", PD)
    del rule["match"]
    _rejected(_document(rules={"r": rule}), "the rule r lacks match")
    rule = _rule("pubchem.compounds", PD) | {"priority": 1}
    _rejected(
        _document(rules={"r": rule}), "the rule r has the unknown member priority"
    )


@pytest.mark.parametrize("record_set", ["pubchem.other", 5, None])
def test_a_rule_names_a_declared_record_set(record_set: object) -> None:
    """Its record set must declare its key columns."""
    rule = _rule("pubchem.compounds", PD) | {"record_set": record_set}
    _rejected(
        _document(rules={"r": rule}),
        f"the rule r names {record_set!r}, which record_sets does not declare",
    )


@pytest.mark.parametrize("license_id", [ABSENT, UNVERIFIED, CONFLICT])
def test_a_rule_assigns_a_described_license(license_id: str) -> None:
    """Not an absent license, and not a reserved one."""
    rule = _rule("pubchem.compounds", PD) | {"license": license_id}
    _rejected(
        _document(rules={"r": rule}),
        f"the rule r assigns {license_id}, which licenses does not describe",
    )


@pytest.mark.parametrize("license_id", ["CC BY 4.0", "", 5, None])
def test_a_rule_assigns_a_license_id(license_id: object) -> None:
    """A rule whose license is not a license ID is malformed."""
    rule = _rule("pubchem.compounds", PD) | {"license": license_id}
    _rejected(
        _document(rules={"r": rule}),
        f"the rule r assigns {license_id!r}, which is not a license ID",
    )


def test_a_rule_matches_only_key_columns_with_strings() -> None:
    """`match` is a table of key columns, each with a string."""
    rule = _rule(ANNOTATIONS, PD) | {"match": []}
    _rejected(_document(rules={"r": rule}), "the rule r: match must be a table")
    rule = _rule(ANNOTATIONS, PD, source_name="A", title="B", year="C")
    _rejected(
        _document(rules={"r": rule}),
        "the rule r matches title, which is not a key column of pubchem.annotations",
    )
    for value in (5, ["A"], True):
        rule = _rule(ANNOTATIONS, PD, source_name=value)
        _rejected(
            _document(rules={"r": rule}),
            "the rule r: the value of source_name must be a string",
        )
    rule = _rule(ANNOTATIONS, PD, source_name="A") | {"match": {"source_name": None}}
    _rejected(
        _document(rules={"r": rule}),
        "the rule r: the value of source_name must be a string",
    )


def test_a_rule_gives_every_key_column_once() -> None:
    """A rule that leaves out a key column is malformed, never a silent null."""
    rule = _rule(ANNOTATIONS, PD, source_name="A") | {"null": ["license_note"]}
    _rejected(
        _document(rules={"r": rule}),
        "the rule r gives no value for the key column license_url",
    )
    rule = _rule(ANNOTATIONS, PD, source_name="A")
    del rule["null"]
    _rejected(
        _document(rules={"r": rule}),
        "the rule r gives no value for the key column license_note",
    )
    both = _rule(ANNOTATIONS, PD, source_name="A")
    both["null"] = ["license_note", "license_url", "source_name"]
    _rejected(
        _document(rules={"r": both}),
        "the rule r gives the key column source_name both text and null",
    )


def test_a_rule_names_its_null_columns_once_each() -> None:
    """`null` is an array of key columns, without repeats."""
    rule = _rule(ANNOTATIONS, PD, source_name="A") | {"null": "license_note"}
    _rejected(_document(rules={"r": rule}), "the rule r: null must be an array")
    for column in ("title", 5, None):
        rule = _rule(ANNOTATIONS, PD, source_name="A")
        rule["null"] = ["license_note", "license_url", column]
        _rejected(
            _document(rules={"r": rule}),
            f"the rule r: null names {column!r}, which is not a key column of"
            " pubchem.annotations",
        )
    rule = _rule(ANNOTATIONS, PD, source_name="A")
    rule["null"] = ["license_note", "license_url", "license_note"]
    _rejected(_document(rules={"r": rule}), "the rule r: null names license_note twice")


def test_null_may_be_left_out_when_no_column_expects_null() -> None:
    """A rule that gives every key column as text needs no null list."""
    rule = _rule(ANNOTATIONS, PD, source_name="A", license_note="B", license_url="C")
    assert rule.pop("null") == []
    registry = load_registry(_document(rules={"r": rule}))
    assert registry.rules[ANNOTATIONS, ("B", "C", "A")].id == "r"
    default = _rule("pubchem.compounds", PD)
    del default["null"]
    registry = load_registry(_document(rules={"r": default}))
    assert registry.rules["pubchem.compounds", ()].id == "r"


def test_a_rule_key_is_trimmed_and_holds_none_for_null() -> None:
    """Rule values are trimmed of ASCII whitespace; null or left out is None."""
    rule = _rule(ANNOTATIONS, PD, source_name=" \t A b \r\n", license_url="\f\v")
    registry = load_registry(_document(rules={"r": rule}))
    assert registry.rules[ANNOTATIONS, (None, "", "A b")].id == "r"
    rule = _rule(ANNOTATIONS, PD, source_name="A", license_note=None)
    registry = load_registry(_document(rules={"r": rule}))
    assert registry.rules[ANNOTATIONS, (None, None, "A")].id == "r"


@pytest.mark.parametrize("code", [0xA0, 0x85, 0x1C, 0x2003, 0x3000, 0xFEFF])
def test_a_rule_value_keeps_what_only_unicode_calls_whitespace(code: int) -> None:
    """Only the six ASCII characters are trimmed, as from a record's value."""
    space = chr(code)
    rule = _rule(ANNOTATIONS, PD, source_name=f"{space}A{space}")
    registry = load_registry(_document(rules={"r": rule}))
    assert registry.rules[ANNOTATIONS, (None, None, f"{space}A{space}")].id == "r"
    assert assign_license(registry, ANNOTATIONS, [_key("A")]).license == UNVERIFIED
    matched = assign_license(registry, ANNOTATIONS, [_key(f"{space}A{space}")])
    assert matched.license == PD


def test_two_rules_that_can_match_the_same_key_are_rejected() -> None:
    """No rule order and no precedence: overlap fails at load."""
    first = _rule(ANNOTATIONS, PD, source_name="A")
    for second in (
        _rule(ANNOTATIONS, BY, source_name="A"),
        _rule(ANNOTATIONS, PD, source_name="A"),
        _rule(ANNOTATIONS, BY, source_name=" A\t"),
    ):
        _rejected(
            _document(rules={"one": first, "two": second}),
            "the rules one and two can match the same key",
        )
    defaults = {
        "one": _rule("pubchem.compounds", PD),
        "two": _rule("pubchem.compounds", BY),
    }
    _rejected(_document(rules=defaults), "the rules one and two can match the same key")


@pytest.mark.parametrize("blank", ["", " ", "\t\r\n"])
def test_rules_that_differ_only_by_null_against_blank_text_overlap(blank: str) -> None:
    """No text is one value, whether left out, empty, or blank: the safe reading."""
    rules = {
        "null": _rule(ANNOTATIONS, PD, source_name="A"),
        "blank": _rule(ANNOTATIONS, BY, source_name="A", license_url=blank),
    }
    _rejected(_document(rules=rules), "the rules null and blank can match the same key")


def test_rules_that_differ_in_one_column_or_in_case_both_load() -> None:
    """Letter case is never folded in a key."""
    rules = {
        "upper": _rule(ANNOTATIONS, PD, source_name="A"),
        "lower": _rule(ANNOTATIONS, PD, source_name="a"),
        "other": _rule(ANNOTATIONS, BY, source_name="A", license_note="n"),
    }
    registry = load_registry(_document(rules=rules))
    assert len(registry.rules) == 3


@pytest.mark.parametrize("member", ["statement_url", "checked_on"])
def test_every_rule_cites_its_statement_and_when_it_was_read(member: str) -> None:
    """A rule without its citation fails at load."""
    rule = _rule("pubchem.compounds", PD)
    del rule[member]
    _rejected(_document(rules={"r": rule}), f"the rule r lacks {member}")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/terms",
        "https://",
        "https:///terms",
        "https://-example.org",
        "https://example.org terms",
        "https://example.org/a b",
        "https://example.org/\u00e9",
        "https://ex\u00e4mple.org",
        "HTTPS://example.org",
        "ftp://example.org",
        "https://example.org?x",
        "https://example.org/" + "a" * 2029,
        " https://example.org",
        "",
        5,
        None,
    ],
)
def test_a_statement_url_is_an_https_url_of_printable_ascii(url: object) -> None:
    """A host, then a path without spaces, at most 2,048 characters."""
    rule = _rule("pubchem.compounds", PD) | {"statement_url": url}
    _rejected(
        _document(rules={"r": rule}),
        f"the rule r: statement_url {url!r} is not an https URL",
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org",
        "https://a",
        "https://Example-1.ORG/",
        "https://example.org/terms?lang=en#data",
        "https://example.org/" + "a" * 2028,
    ],
)
def test_a_valid_statement_url_reaches_the_rule(url: str) -> None:
    """The URL is kept exactly as written."""
    rule = _rule("pubchem.compounds", PD) | {"statement_url": url}
    registry = load_registry(_document(rules={"r": rule}))
    assert registry.rules["pubchem.compounds", ()].statement_url == url


@pytest.mark.parametrize(
    ("checked_on", "expected"),
    [("2026-11-28", dt.date(2026, 11, 28)), (dt.date(2027, 1, 1), dt.date(2027, 1, 1))],
)
def test_checked_on_is_a_date_string_or_a_toml_date(
    checked_on: object, expected: dt.date
) -> None:
    """Both forms become a `datetime.date`."""
    rule = _rule("pubchem.compounds", PD) | {"checked_on": checked_on}
    loaded = load_registry(_document(rules={"r": rule})).rules["pubchem.compounds", ()]
    assert loaded.checked_on == expected
    assert type(loaded.checked_on) is dt.date


@pytest.mark.parametrize(
    ("checked_on", "message"),
    [
        (
            dt.datetime(2026, 11, 28, tzinfo=dt.UTC),
            "the rule r: checked_on is a datetime, not a date",
        ),
        (20261128, "the rule r: checked_on is a int, not a date"),
        (None, "the rule r: checked_on is a NoneType, not a date"),
        (
            "2026-02-30",
            (
                "the rule r: checked_on: '2026-02-30' names no day from 0001-01-01"
                " to 9999-12-31"
            ),
        ),
        (
            "2026-11-28T00:00:00Z",
            (
                "the rule r: checked_on: '2026-11-28T00:00:00Z' is not a date string"
                " of the form YYYY-MM-DD"
            ),
        ),
        (
            "\u0662\u0660\u0662\u0666-11-28",
            (
                "the rule r: checked_on: '\u0662\u0660\u0662\u0666-11-28' is not a"
                " date string of the form YYYY-MM-DD"
            ),
        ),
    ],
)
def test_checked_on_must_name_a_real_day(checked_on: object, message: str) -> None:
    """Read as a date string: no date-time, and no other digits."""
    rule = _rule("pubchem.compounds", PD) | {"checked_on": checked_on}
    _rejected(_document(rules={"r": rule}), message)


REGISTRY_FILE = b"""\
# A registry for the tests. Its facts are test inputs.
version = "2026.11.0"
share_alike_compatible = []

[licenses."LicenseRef-test-public-domain"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "not_required"

[record_sets."pubchem.compounds"]
columns = []

[rules."pubchem.compounds.default"]
record_set = "pubchem.compounds"
match = {}
license = "LicenseRef-test-public-domain"
statement_url = "https://example.org/terms"
checked_on = 2026-11-28
"""


def test_a_registry_lists_the_licenses_that_it_assigns_to_a_record_set() -> None:
    """The licenses of the rules of one record set, each once."""
    assert REGISTRY.assigned(ANNOTATIONS) == {BY, PD, NC}
    assert REGISTRY.assigned("pubchem.compounds") == {PD}
    assert REGISTRY.assigned("rcsb.entries") == frozenset()


def test_a_registry_file_is_read_with_the_digest_of_its_bytes() -> None:
    """The reference and the registry come from the same bytes."""
    registry, reference = read_registry(REGISTRY_FILE)
    assert reference == RegistryReference(
        version="2026.11.0", sha256=digest(REGISTRY_FILE)
    )
    assert registry.version == "2026.11.0"
    rule = registry.rules["pubchem.compounds", ()]
    assert (rule.id, rule.license, rule.checked_on) == (
        "pubchem.compounds.default",
        PD,
        dt.date(2026, 11, 28),
    )
    assert assign_license(registry, "pubchem.compounds", [{}]).license == PD


def test_the_digest_covers_the_bytes_not_the_document() -> None:
    """A changed comment changes the reference, and nothing else."""
    changed = REGISTRY_FILE.replace(b"for the tests", b"for these tests")
    registry, reference = read_registry(changed)
    assert registry == read_registry(REGISTRY_FILE)[0]
    assert reference.sha256 == digest(changed)
    assert reference.sha256 != digest(REGISTRY_FILE)


@pytest.mark.parametrize(
    "repeat",
    [
        b'version = "2"\n',
        b'[licenses."LicenseRef-test-public-domain"]\nredistribution = "forbidden"\n',
        b'[rules."pubchem.compounds.default"]\nlicense = "x"\n',
    ],
)
def test_a_repeated_key_is_rejected_never_replaced(repeat: bytes) -> None:
    """TOML forbids a second entry, which a JSON reader would let through."""
    with pytest.raises(InvalidRegistryError) as caught:
        read_registry(repeat + REGISTRY_FILE)
    assert type(caught.value) is InvalidRegistryError
    assert str(caught.value).startswith("the registry file is not TOML: ")


ANNOTATIONS_FILE = b"""\
version = "2026.11.0"
share_alike_compatible = []

[licenses."LicenseRef-test-public-domain"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "not_required"

[record_sets."pubchem.annotations"]
columns = ["license_note", "license_url", "source_name"]

[rules."pubchem.annotations.a"]
record_set = "pubchem.annotations"
match = MATCH
null = ["license_note", "license_url"]
license = "LicenseRef-test-public-domain"
statement_url = "https://example.org/terms"
checked_on = CHECKED
"""
"""A registry file with one rule, whose match and date the tests fill in."""


def _annotations_file(
    match: bytes = b'{source_name = "A"}', checked_on: bytes = b"2026-11-28"
) -> bytes:
    return ANNOTATIONS_FILE.replace(b"MATCH", match).replace(b"CHECKED", checked_on)


def _line_of(placeholder: bytes) -> int:
    return 1 + ANNOTATIONS_FILE[: ANNOTATIONS_FILE.index(placeholder)].count(b"\n")


TOML_1_1_ADDITIONS = {
    "escape-x": (
        {"match": b'{source_name = "\\x41"}'},
        "the escape \\xHH in a basic string",
    ),
    "escape-e": (
        {"match": b'{source_name = "\\e"}'},
        "the escape \\e in a basic string",
    ),
    "trailing-comma": (
        {"match": b'{source_name = "A",}'},
        "a trailing comma in an inline table",
    ),
    "newline": ({"match": b'{\nsource_name = "A"}'}, "a newline in an inline table"),
    "time-without-seconds": (
        {"checked_on": b"2026-11-28T12:00Z"},
        "a time without seconds",
    ),
}
"""Each addition of TOML 1.1.0 in the rule of `ANNOTATIONS_FILE`."""


def test_the_annotations_file_is_a_valid_registry() -> None:
    """The base of the TOML 1.0.0 tests reads, with its one rule."""
    rule = read_registry(_annotations_file())[0].rules[ANNOTATIONS, (None, None, "A")]
    assert (rule.id, rule.checked_on) == (
        "pubchem.annotations.a",
        dt.date(2026, 11, 28),
    )


@pytest.mark.parametrize("name", sorted(TOML_1_1_ADDITIONS))
def test_a_registry_file_is_toml_1_0_on_every_interpreter(name: str) -> None:
    """The additions of TOML 1.1.0 are refused whatever tomllib reads."""
    parts, addition = TOML_1_1_ADDITIONS[name]
    line = _line_of(b"MATCH" if "match" in parts else b"CHECKED")
    with raises_exactly(
        InvalidRegistryError,
        f"the registry file is not TOML 1.0.0: {addition}, at line {line}",
    ):
        read_registry(_annotations_file(**parts))
    # Every line counts, the first one too.
    with raises_exactly(
        InvalidRegistryError,
        f"the registry file is not TOML 1.0.0: {addition}, at line {line + 2}",
    ):
        read_registry(b"\n\n" + _annotations_file(**parts))


def test_a_toml_1_1_addition_in_a_comment_or_literal_string_is_text() -> None:
    """Only the scan's findings are refused, never what merely looks alike."""
    commented = b"# {a = 1,} and \\e and 12:00\n" + _annotations_file()
    assert read_registry(commented)[0].version == "2026.11.0"
    literal = _annotations_file(match=b"{source_name = '\\x41'}")
    rules = read_registry(literal)[0].rules
    assert rules[ANNOTATIONS, (None, None, "\\x41")].id == "pubchem.annotations.a"


_OUTSIDE = "the registry file is outside the TOML limits of the lock specification: "

TOML_LIMITS = {
    "integer-of-5000-digits": (
        b"x = " + b"1" * 5000,
        "an integer outside the 64-bit range",
    ),
    "integer-above-int64": (
        b"x = 9223372036854775808",
        "an integer outside the 64-bit range",
    ),
    "integer-below-int64": (
        b"x = -9223372036854775809",
        "an integer outside the 64-bit range",
    ),
    "hex-above-int64": (
        b"x = 0x8000000000000000",
        "an integer outside the 64-bit range",
    ),
    "float-overflow": (b"x = 1e400", "a float that rounds to an infinity"),
    "negative-float-overflow": (b"x = -1e400", "a float that rounds to an infinity"),
    "33-arrays": (
        b"x = " + b"[" * 33 + b"]" * 33,
        "arrays and inline tables nested deeper than 32",
    ),
    "33-inline-tables": (
        b"x = " + b"{a = " * 33 + b"1" + b"}" * 33,
        "arrays and inline tables nested deeper than 32",
    ),
    "100000-arrays": (
        b"a = " + b"[" * 100_000 + b"]" * 100_000,
        "arrays and inline tables nested deeper than 32",
    ),
    "key-of-33-parts": (b"a" + b".a" * 32 + b" = 1", "a key of more than 32 parts"),
    "header-of-1001-parts": (
        b"[a" + b".a" * 1000 + b"]",
        "a key of more than 32 parts",
    ),
    "inline-key-of-5001-parts": (
        b"t = {a" + b".a" * 5000 + b" = 1}",
        "a key of more than 32 parts",
    ),
}
"""A line that breaks each limit of the TOML step, with what it breaks."""


@pytest.mark.parametrize("name", sorted(TOML_LIMITS))
def test_a_registry_file_keeps_the_limits_of_the_toml_step(name: str) -> None:
    """As in a recipe: 64-bit integers, finite floats, 32 deep at most.

    The text decides, before tomllib reads it: no digit limit, conversion,
    or recursion limit of the interpreter does.
    """
    line, limit = TOML_LIMITS[name]
    with raises_exactly(InvalidRegistryError, f"{_OUTSIDE}{limit}, at line 1"):
        read_registry(line + b"\n" + _annotations_file())
    with raises_exactly(InvalidRegistryError, f"{_OUTSIDE}{limit}, at line 3"):
        read_registry(b"\n\n" + line + b"\n" + _annotations_file())


@pytest.mark.parametrize(
    "line",
    [
        b"x = 9223372036854775807",
        b"x = -9223372036854775808",
        b"x = 0x7FFF_FFFF_FFFF_FFFF",
        b"x = 1.7976931348623157e308",
        b"x = inf",
        b"x = " + b"[" * 32 + b"]" * 32,
        b"99999999999999999999 = 1",
        b"q" + b".a" * 31 + b" = 1",
    ],
)
def test_a_registry_file_within_the_limits_reaches_the_loader(line: bytes) -> None:
    """The step passes, and the loader refuses the member it does not know."""
    key = line.split(b" ")[0].decode().split(".")[0]
    with pytest.raises(InvalidRegistryError) as caught:
        read_registry(line + b"\n" + _annotations_file())
    assert not str(caught.value).startswith("the registry file is")
    assert key in str(caught.value)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            b"\xff",
            (
                "the registry file is not UTF-8 text: the bytes are not well-formed"
                " UTF-8 at offset 0"
            ),
        ),
        (
            b"\xef\xbb\xbf" + REGISTRY_FILE,
            (
                "the registry file is not UTF-8 text: the text starts with a"
                " byte-order mark"
            ),
        ),
    ],
)
def test_a_registry_file_is_utf8_toml_that_can_be_read(
    data: bytes, message: str
) -> None:
    """Every failure is a registry error, never a raw exception."""
    with raises_exactly(InvalidRegistryError, message):
        read_registry(data)


def test_a_read_registry_passes_the_checks_of_the_loader() -> None:
    """The document is checked as `load_registry` checks it."""
    data = REGISTRY_FILE.replace(b'attribution = "not_required"\n', b"")
    with raises_exactly(InvalidRegistryError, f"the license {PD} lacks attribution"):
        read_registry(data)
    with raises_exactly(
        InternalError, "expected the bytes of a registry file, not str"
    ):
        read_registry(untyped(REGISTRY_FILE.decode()))


def test_a_record_gets_the_license_of_the_rule_its_key_matches() -> None:
    """Exact equality on every key column."""
    key = _key("Source A", "Attribution note", "https://example.org/a")
    assert assign_license(REGISTRY, ANNOTATIONS, [key]) == Assignment(
        BY, ("pubchem.annotations.by",)
    )
    assert assign_license(REGISTRY, "pubchem.compounds", [{}]) == Assignment(
        PD, ("pubchem.compounds.default",)
    )


@pytest.mark.parametrize("space", list(ASCII_WHITESPACE))
def test_a_record_value_is_trimmed_of_each_ascii_whitespace_character(
    space: str,
) -> None:
    """At either end, repeated, and in any mix."""
    key = _key(f"{space}Source B{space}{space}", f"{space}Public note")
    assert assign_license(REGISTRY, ANNOTATIONS, [key]).license == PD


@pytest.mark.parametrize(
    "variant",
    [
        "\u00a0Source B",
        "Source B\u2003",
        "\u0085Source B",
        "Source B\x1c",
        "\ufeffSource B",
        "Source\u00a0B",
        "Source  B",
        "source b",
        "SOURCE B",
        "Source B.",
        "",
    ],
)
def test_nothing_else_is_normalized(variant: str) -> None:
    """No Unicode whitespace, no inner whitespace, no case folding."""
    key = _key(variant, "Public note")
    assert assign_license(REGISTRY, ANNOTATIONS, [key]) == Assignment(UNVERIFIED, ())


@pytest.mark.parametrize("blank", ["", " \t ", "\r\n"])
def test_null_is_not_the_empty_string_in_matching(blank: str) -> None:
    """Null matches only null, and blank text trims to ""."""
    null_rule = _key("Source B", "Public note")
    assert assign_license(REGISTRY, ANNOTATIONS, [null_rule]) == Assignment(
        PD, ("pubchem.annotations.pd",)
    )
    blank_key = _key("Source B", "Public note", blank)
    assert assign_license(REGISTRY, ANNOTATIONS, [blank_key]) == Assignment(
        UNVERIFIED, ()
    )
    rule = _rule(ANNOTATIONS, BY, source_name="A", license_note="", license_url=" ")
    registry = load_registry(_document(rules={"r": rule}))
    assert assign_license(registry, ANNOTATIONS, [_key("A", blank, blank)]) == (
        Assignment(BY, ("r",))
    )
    assert assign_license(registry, ANNOTATIONS, [_key("A")]) == Assignment(
        UNVERIFIED, ()
    )
    assert assign_license(registry, ANNOTATIONS, [_key("A", blank)]) == Assignment(
        UNVERIFIED, ()
    )


def test_a_record_that_matches_no_rule_is_unverified() -> None:
    """A missing rule never defaults to a license."""
    assert assign_license(REGISTRY, ANNOTATIONS, [_key("Source Z")]) == Assignment(
        UNVERIFIED, ()
    )
    assert assign_license(REGISTRY, "rcsb.entries", [{}]) == Assignment(UNVERIFIED, ())
    assert assign_license(REGISTRY, ANNOTATIONS, []) == Assignment(UNVERIFIED, ())


def test_keys_that_match_rules_of_different_licenses_give_the_conflict_license() -> (
    None
):
    """The conflict outranks an unmatched key."""
    by = _key("Source A", "Attribution note", "https://example.org/a")
    pd = _key("Source B", "Public note")
    nc = _key("Source C", "NC note")
    expected = Assignment(
        CONFLICT, ("pubchem.annotations.by", "pubchem.annotations.pd")
    )
    assert assign_license(REGISTRY, ANNOTATIONS, [pd, by]) == expected
    assert assign_license(REGISTRY, ANNOTATIONS, [by, _key("Z"), pd]) == expected
    three = assign_license(REGISTRY, ANNOTATIONS, [nc, pd, by])
    assert three.license == CONFLICT
    assert three.rules == (
        "pubchem.annotations.by",
        "pubchem.annotations.nc",
        "pubchem.annotations.pd",
    )


def test_one_unmatched_key_makes_the_record_unverified() -> None:
    """Every key must match for a record to be verified."""
    pd = _key("Source B", "Public note")
    assert assign_license(REGISTRY, ANNOTATIONS, [pd, _key("Source Z")]) == Assignment(
        UNVERIFIED, ("pubchem.annotations.pd",)
    )
    assert assign_license(REGISTRY, ANNOTATIONS, [_key("Z"), pd]).license == UNVERIFIED


def test_keys_that_match_rules_of_one_license_give_that_license() -> None:
    """Several rules, or one rule several times, agree."""
    rules = {
        "one": _rule(ANNOTATIONS, PD, source_name="A"),
        "two": _rule(ANNOTATIONS, PD, source_name="B"),
    }
    registry = load_registry(_document(rules=rules))
    a, b = _key("A"), _key("B")
    assert assign_license(registry, ANNOTATIONS, [b, a, b]) == Assignment(
        PD, ("one", "two")
    )
    assert assign_license(registry, ANNOTATIONS, iter([a, a])) == Assignment(
        PD, ("one",)
    )


def test_a_key_is_any_mapping_of_exactly_the_key_columns() -> None:
    """A column that is not a key column is a mismatch."""
    key = MappingProxyType(_key("Source B", "Public note"))
    assert assign_license(REGISTRY, ANNOTATIONS, [key]).license == PD
    for extra in ("_id", 5):
        record = _key("Source B", "Public note") | {extra: "x"}
        with raises_exactly(
            ColumnMismatchError,
            f"the record's key holds {extra!r}, which is not a key column",
        ):
            assign_license(REGISTRY, ANNOTATIONS, [untyped(record)])


def test_assign_license_takes_a_registry_a_name_and_mappings() -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected a Registry, not dict"):
        assign_license(untyped({}), ANNOTATIONS, [])
    with raises_exactly(
        InternalError, "expected a record-set name as a string, not int"
    ):
        assign_license(REGISTRY, untyped(5), [])
    # A key comes from an adapter's data, so its fault is a data condition:
    # one that is no mapping holds none of the key columns, in a record set
    # with rules or without.
    for record_set in (ANNOTATIONS, "rcsb.entries"):
        for key in (["Source B"], "Source B", None, 5):
            with raises_exactly(
                ColumnMismatchError,
                f"a record's key is a {type(key).__name__}, which holds no key column",
            ):
                assign_license(REGISTRY, record_set, [_key("Source B"), untyped(key)])
    for value in (_key("Source B"), "Source B", b"x", None):
        with raises_exactly(
            InternalError,
            "expected the record's keys as a collection of mappings, not"
            f" {type(value).__name__}",
        ):
            assign_license(REGISTRY, ANNOTATIONS, untyped(value))


def test_a_key_holds_each_key_column_as_text_or_null() -> None:
    """A key has the conditions that a record has for the same faults."""
    key = _key("Source B", "Public note")
    del key["license_url"]
    with raises_exactly(
        ColumnMismatchError, "the record's key lacks the key column license_url"
    ):
        assign_license(REGISTRY, ANNOTATIONS, [key])
    for value in (5, b"Source B", ["Source B"], True):
        with raises_exactly(
            TypeMismatchError,
            "expected a string or null in the key column source_name, not"
            f" {type(value).__name__}",
        ):
            assign_license(REGISTRY, ANNOTATIONS, [_key() | {"source_name": value}])


@pytest.mark.parametrize("value", [5, b"x", True, ["x"]])
def test_every_key_holds_only_strings_and_nulls_in_any_record_set(
    value: object,
) -> None:
    """A record set without rules still gets its keys' values checked."""
    with raises_exactly(
        TypeMismatchError,
        f"expected a string or null in the key column x, not {type(value).__name__}",
    ):
        assign_license(REGISTRY, "rcsb.entries", [{"x": "a"}, {"x": value}])
    # Its key columns are unknown, so its columns are not checked, and it
    # stays unverified.
    keys = [{"x": "a", "y": None}, {}]
    assert assign_license(REGISTRY, "rcsb.entries", keys) == Assignment(UNVERIFIED, ())


def _codes(verdict: LicenseVerdict) -> list[str]:
    return [str(code) for code in verdict.reason_codes]


def test_the_verdict_of_no_license_is_ok() -> None:
    """Nothing to report."""
    verdict = _verdict()
    assert verdict.model_dump(mode="json") == {
        "verdict": "ok",
        "commercial_use": "allowed",
        "share_alike": "not_required",
        "reason_codes": [],
    }


def test_the_verdict_takes_any_iterable_once_per_license() -> None:
    """Order and repeats never matter."""
    once = compute_verdict([SA, NC], REGISTRY, mode=Mode.REDISTRIBUTION)
    assert (
        compute_verdict(iter([NC, SA, NC, SA]), REGISTRY, mode=Mode.REDISTRIBUTION)
        == once
    )
    assert (
        compute_verdict((x for x in (SA, NC)), REGISTRY, mode=Mode.REDISTRIBUTION)
        == once
    )


@pytest.mark.parametrize("license_id", [ABSENT, UNVERIFIED, CONFLICT])
def test_an_unverified_license_blocks_and_makes_every_fact_unknown(
    license_id: str,
) -> None:
    """Unknown never reads as permission."""
    verdict = _verdict(PD, license_id)
    assert verdict.verdict is Verdict.BLOCKED
    assert verdict.commercial_use is Permission.UNKNOWN
    assert verdict.share_alike is Obligation.UNKNOWN
    assert _codes(verdict) == ["unverified"]


@pytest.mark.parametrize("license_id", CASE_VARIANTS)
def test_a_reserved_license_in_any_case_is_unverified(license_id: str) -> None:
    """Even a registry built by hand cannot make one verified."""
    facts = REGISTRY.licenses[PD]
    registry = Registry("1", {license_id: facts}, {}, {}, {})
    assert registry.facts(license_id) is None
    assert _codes(_verdict(license_id, registry=registry)) == ["unverified"]
    assert redistribution_allowed(registry, license_id) is False


def test_facts_takes_a_license_id_as_a_string() -> None:
    """Another type is a defect in the caller."""
    with raises_exactly(InternalError, "expected a license ID as a string, not int"):
        REGISTRY.facts(untyped(5))
    assert REGISTRY.facts("CC BY") is None
    assert REGISTRY.facts(PD.upper()) is None


def test_a_reserved_license_is_unverified_even_if_a_registry_describes_it() -> None:
    """The reserved IDs are tested before the registry is consulted."""
    facts = LicenseFacts(
        Permission.ALLOWED,
        Permission.ALLOWED,
        Obligation.NOT_REQUIRED,
        Obligation.NOT_REQUIRED,
    )
    registry = Registry(
        version="1",
        licenses={UNVERIFIED: facts, CONFLICT: facts},
        compatible={},
        columns={},
        rules={},
    )
    assert _codes(_verdict(UNVERIFIED, registry=registry)) == ["unverified"]
    assert _codes(_verdict(CONFLICT, registry=registry)) == ["unverified"]
    assert not redistribution_allowed(registry, UNVERIFIED)
    assert not redistribution_allowed(registry, CONFLICT)


def test_forbidden_commercial_use_outranks_unknown() -> None:
    """A verified license that forbids commercial use decides it."""
    assert _verdict(NC, ABSENT).commercial_use is Permission.FORBIDDEN
    assert _verdict(SA, ABSENT).share_alike is Obligation.REQUIRED


def test_one_share_alike_and_non_commercial_license_does_not_conflict_with_itself() -> (
    None
):
    """The combined code needs two different licenses."""
    both = LicenseFacts(
        Permission.ALLOWED,
        Permission.FORBIDDEN,
        Obligation.REQUIRED,
        Obligation.REQUIRED,
    )
    registry = _registry({"x": both, "y": both})
    alone = _codes(_verdict(_test_id("x"), registry=registry))
    assert alone == [
        "attribution_required",
        "commercial_use_forbidden",
        "share_alike_required",
    ]
    pair = _codes(_verdict(_test_id("x"), _test_id("y"), registry=registry))
    assert pair == [
        "attribution_required",
        "commercial_use_forbidden",
        "share_alike_conflict",
        "share_alike_required",
        "share_alike_with_non_commercial",
    ]


@pytest.mark.parametrize(
    ("share_alike", "non_commercial", "holds"),
    [
        ({"s"}, {"n"}, True),
        ({"s", "n"}, {"n"}, True),
        ({"s"}, {"s", "n"}, True),
        ({"s"}, {"s"}, False),
        ({"s"}, set(), False),
        (set(), {"n"}, False),
    ],
)
def test_share_alike_with_non_commercial_needs_two_different_licenses(
    share_alike: set[str],
    non_commercial: set[str],
    holds: bool,  # noqa: FBT001 - the expected outcome
) -> None:
    """A share-alike license and a different noncommercial one."""
    licenses = {
        name: LicenseFacts(
            Permission.ALLOWED,
            Permission.FORBIDDEN if name in non_commercial else Permission.ALLOWED,
            Obligation.REQUIRED if name in share_alike else Obligation.NOT_REQUIRED,
            Obligation.NOT_REQUIRED,
        )
        for name in share_alike | non_commercial
    }
    compatible = {name: frozenset(share_alike - {name}) for name in share_alike}
    registry = _registry(licenses, compatible)
    codes = _codes(_verdict(*map(_test_id, licenses), registry=registry))
    assert ("share_alike_with_non_commercial" in codes) is holds
    assert "share_alike_conflict" not in codes
    assert "unverified" not in codes


def _test_id(name: str) -> str:
    return f"LicenseRef-test-{name}"


def _registry(
    licenses: Mapping[str, LicenseFacts],
    compatible: Mapping[str, frozenset[str]] | None = None,
) -> Registry:
    # A registry built directly, so that a test can give it shapes that
    # `load_registry` would refuse.
    named = {_test_id(name): facts for name, facts in licenses.items()}
    pairs = {
        _test_id(name): frozenset(map(_test_id, others))
        for name, others in (compatible or {}).items()
    }
    return Registry(version="1", licenses=named, compatible=pairs, columns={}, rules={})


def _share_alike_registry(compatible: Mapping[str, frozenset[str]]) -> Registry:
    facts = LicenseFacts(
        Permission.ALLOWED,
        Permission.ALLOWED,
        Obligation.REQUIRED,
        Obligation.NOT_REQUIRED,
    )
    return _registry(dict.fromkeys("abc", facts), compatible)


def _conflict(registry: Registry, *names: str) -> bool:
    codes = _codes(_verdict(*map(_test_id, names), registry=registry))
    assert "unverified" not in codes
    return "share_alike_conflict" in codes


def test_share_alike_licenses_conflict_unless_every_pair_is_compatible() -> None:
    """Every two different share-alike licenses must be declared compatible."""
    chain = _share_alike_registry(
        {"a": frozenset("b"), "b": frozenset("ac"), "c": frozenset("b")}
    )
    assert not _conflict(chain, "a")
    assert not _conflict(chain, "a", "b")
    assert not _conflict(chain, "b", "c")
    assert _conflict(chain, "a", "c")
    assert _conflict(chain, "a", "b", "c")
    clique = _share_alike_registry(
        {"a": frozenset("bc"), "b": frozenset("ac"), "c": frozenset("ab")}
    )
    assert not _conflict(clique, "a", "b", "c")
    assert _conflict(_share_alike_registry({}), "a", "b")


def test_a_conflict_is_found_even_in_a_malformed_registry() -> None:
    """A self-pair or a one-sided pair never hides a conflict."""
    assert _conflict(
        _share_alike_registry({"a": frozenset("a"), "b": frozenset("b")}), "a", "b"
    )
    assert _conflict(_share_alike_registry({"a": frozenset("ab")}), "a", "b")
    # The order in which a pair is formed follows string hashing, so a pair
    # named one way only is tried both ways.
    for one_sided in ({"a": frozenset("b")}, {"b": frozenset("a")}):
        assert _conflict(_share_alike_registry(one_sided), "a", "b")
    assert not _conflict(
        _share_alike_registry({"a": frozenset("b"), "b": frozenset("a")}), "a", "b"
    )


def test_the_loaded_compatible_pairs_remove_the_conflict() -> None:
    """`share_alike_compatible` reaches the verdict."""
    assert _codes(_verdict(SA, SA2)) == [
        "attribution_required",
        "share_alike_conflict",
        "share_alike_required",
    ]
    registry = load_registry(_document(share_alike_compatible=[[SA2, SA]]))
    assert _codes(_verdict(SA, SA2, registry=registry)) == [
        "attribution_required",
        "share_alike_required",
    ]


@pytest.mark.parametrize(
    ("licenses", "expected"),
    [
        ((PD,), ("ok", "allowed", "not_required")),
        ((BY,), ("ok-with-obligations", "allowed", "not_required")),
        ((NC,), ("ok-with-obligations", "forbidden", "not_required")),
        ((SA, NC), ("blocked", "forbidden", "required")),
    ],
)
def test_the_verdict_members_follow_from_the_licenses(
    licenses: tuple[str, ...], expected: tuple[str, str, str]
) -> None:
    """The verdict, commercial use, and share-alike of a few sets."""
    verdict = _verdict(*licenses)
    assert (verdict.verdict, verdict.commercial_use, verdict.share_alike) == expected
    assert type(verdict) is LicenseVerdict


def test_compute_verdict_takes_license_ids_a_registry_and_a_mode() -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected a Registry, not dict"):
        compute_verdict([], untyped({}), mode=Mode.REDISTRIBUTION)
    with raises_exactly(InternalError, "expected a Mode, not str"):
        compute_verdict([], REGISTRY, mode=untyped("redistribution"))
    with raises_exactly(InternalError, "expected a Mode, not NoneType"):
        compute_verdict([], REGISTRY, mode=untyped(None))
    for value in ("", "CC BY", None, 5):
        with raises_exactly(InternalError, f"{value!r} is not a license ID"):
            compute_verdict([PD, untyped(value)], REGISTRY, mode=Mode.REDISTRIBUTION)
    for value in (PD, PD.encode(), {PD: 1}, MappingProxyType({PD: 1}), None, 5):
        with raises_exactly(
            InternalError,
            "expected license IDs as a collection of strings, not"
            f" {type(value).__name__}",
        ):
            compute_verdict(untyped(value), REGISTRY, mode=Mode.REDISTRIBUTION)


class _Counted[V](Mapping[str, V]):
    """A mapping that counts its lookups, to show how much work a call does."""

    def __init__(self, data: Mapping[str, V]) -> None:
        self._data = dict(data)
        self.lookups = 0

    @override
    def __getitem__(self, key: str) -> V:
        self.lookups += 1
        return self._data[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    @override
    def __len__(self) -> int:
        return len(self._data)


def test_the_verdict_looks_up_each_distinct_license_once() -> None:
    """A hostile set of 100,000 distinct IDs costs 100,000 lookups, not more."""
    licenses = _Counted(dict(REGISTRY.licenses))
    registry = Registry("1", licenses, REGISTRY.compatible, {}, {})
    hostile = [f"LicenseRef-test-x{index}" for index in range(100_000)]
    verdict = compute_verdict(
        [*hostile, *hostile, PD], registry, mode=Mode.REDISTRIBUTION
    )
    assert _codes(verdict) == ["unverified"]
    assert licenses.lookups == 100_001


def test_only_pairs_of_verified_licenses_are_formed() -> None:
    """A hostile set of 100,000 unverified IDs forms no pair at all."""
    facts = LicenseFacts(
        Permission.ALLOWED,
        Permission.ALLOWED,
        Obligation.REQUIRED,
        Obligation.NOT_REQUIRED,
    )
    names = [f"LicenseRef-test-s{index}" for index in range(3)]
    compatible = _Counted({name: frozenset(names) - {name} for name in names})
    registry = Registry("1", dict.fromkeys(names, facts), compatible, {}, {})
    hostile = [f"LicenseRef-test-x{index}" for index in range(100_000)]
    verdict = compute_verdict([*hostile, *names], registry, mode=Mode.REDISTRIBUTION)
    assert "share_alike_conflict" not in _codes(verdict)
    # Three pairs, each looked up from both of its licenses.
    assert compatible.lookups == 6


@pytest.mark.parametrize(
    ("redistribution", "allowed"),
    [("allowed", True), ("unknown", False), ("forbidden", False)],
)
def test_the_export_gate_tests_redistribution_for_allowed(
    redistribution: str,
    allowed: bool,  # noqa: FBT001 - the expected outcome
) -> None:
    """`unknown` is not permission: the gate never tests "not forbidden"."""
    licenses = {PD: _facts(redistribution=redistribution)}
    registry = load_registry(_document(licenses=licenses, rules={}))
    assert redistribution_allowed(registry, PD) is allowed


@pytest.mark.parametrize("license_id", [ABSENT, UNVERIFIED, CONFLICT])
def test_the_export_gate_closes_for_an_unverified_license(license_id: str) -> None:
    """A license the registry does not describe never travels."""
    assert redistribution_allowed(REGISTRY, license_id) is False


def test_the_export_gate_takes_a_registry_and_a_license_id() -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(InternalError, "expected a Registry, not dict"):
        redistribution_allowed(untyped({}), PD)
    with raises_exactly(InternalError, "'CC BY' is not a license ID"):
        redistribution_allowed(REGISTRY, "CC BY")


DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def _section(**members: object) -> dict[str, Any]:
    section: dict[str, Any] = {
        "registry": {"version": "2026.11.0", "sha256": DIGEST_A},
        "record_sets": [
            {
                "name": "demo.items",
                "license_root_sha256": DIGEST_B,
                "licenses": {BY: 2, PD: 1},
            },
            {"name": "demo.others", "license_root_sha256": DIGEST_B, "licenses": {}},
        ],
        "verdict": {
            "verdict": "ok-with-obligations",
            "commercial_use": "allowed",
            "share_alike": "not_required",
            "reason_codes": ["attribution_required"],
        },
    }
    section.update(members)
    return section


def _verdict_object(
    verdict: str, commercial_use: str, share_alike: str, *codes: str
) -> dict[str, object]:
    return {
        "verdict": verdict,
        "commercial_use": commercial_use,
        "share_alike": share_alike,
        "reason_codes": list(codes),
    }


def _refused(section: object, message: str) -> None:
    with raises_exactly(LockStructureError, message):
        parse_licensing(section)


def test_a_licensing_section_parses_and_dumps_as_it_was() -> None:
    """The model holds the parsed JSON value, member for member."""
    section = _section()
    licensing = parse_licensing(section)
    assert licensing.model_dump(mode="json") == section
    assert licensing.registry == RegistryReference(version="2026.11.0", sha256=DIGEST_A)
    assert licensing.record_sets[0] == RecordSetLicensing(
        name="demo.items", license_root_sha256=DIGEST_B, licenses={BY: 2, PD: 1}
    )
    assert licensing.verdict.verdict is Verdict.OK_WITH_OBLIGATIONS
    assert licensing.verdict.reason_codes == (ReasonCode.ATTRIBUTION_REQUIRED,)
    assert licensing.license_ids() == {BY, PD}
    assert type(licensing.record_sets) is tuple
    assert type(licensing.verdict.reason_codes) is tuple
    assert type(licensing.record_sets[0].licenses) is LicenseCounts
    assert type(licensing.model_dump()["record_sets"][0]["licenses"]) is dict


def test_the_section_models_are_strict_frozen_and_closed() -> None:
    """The settings of ADR 0010, which the mutation tester cannot reach."""
    assert _LOCK_MODEL == {"strict": True, "frozen": True, "extra": "forbid"}
    for model in (RegistryReference, LicenseVerdict, Licensing):
        assert model.model_config == _LOCK_MODEL
    # `LicenseCounts` is checked by its own validator, so pydantic may hold it.
    assert RecordSetLicensing.model_config == {
        **_LOCK_MODEL,
        "arbitrary_types_allowed": True,
    }
    licensing = parse_licensing(_section())
    with pytest.raises(ValidationError):
        licensing.verdict = licensing.verdict
    with pytest.raises(ValidationError):
        licensing.registry.version = "2"


def test_a_parsed_section_cannot_be_changed_at_any_depth() -> None:
    """No append, no item assignment, so no check can be undone afterward."""
    licensing = parse_licensing(_section())
    codes = untyped(licensing.verdict.reason_codes)
    with pytest.raises(AttributeError):
        codes.append(ReasonCode.SHARE_ALIKE_CONFLICT)
    with pytest.raises(AttributeError):
        untyped(licensing.record_sets).append(licensing.record_sets[0])
    counts = untyped(licensing.record_sets[0].licenses)
    with pytest.raises(TypeError):
        counts[UNVERIFIED] = 1
    with pytest.raises(AttributeError):
        counts.pop(PD)
    with pytest.raises(AttributeError):
        counts.update({UNVERIFIED: 1})
    assert licensing.model_dump(mode="json") == _section()


def test_a_section_is_hashable_by_its_contents() -> None:
    """Two parses of one section are equal and hash alike."""
    first, second = parse_licensing(_section()), parse_licensing(_section())
    assert first == second
    assert hash(first) == hash(second)
    assert hash(first.record_sets[0]) == hash(second.record_sets[0])
    changed = _section()
    changed["record_sets"][0]["licenses"] = {BY: 1, PD: 2}
    assert parse_licensing(changed) != first
    assert hash(parse_licensing(changed).record_sets[0].licenses) != hash(
        first.record_sets[0].licenses
    )
    assert {first, second} == {first}


def test_license_counts_is_a_read_only_mapping() -> None:
    """It holds a copy, compares as a mapping, and shows its contents."""
    source = {BY: 2, PD: 1}
    counts = LicenseCounts(source)
    source[PD] = 9
    assert counts == {BY: 2, PD: 1}
    assert counts[BY] == 2
    assert list(counts) == [BY, PD]
    assert len(counts) == 2
    assert repr(counts) == f"LicenseCounts({{{BY!r}: 2, {PD!r}: 1}})"
    assert hash(counts) == hash(LicenseCounts({PD: 1, BY: 2}))


def test_license_counts_from_python_are_checked_again() -> None:
    """A `LicenseCounts` built by hand passes the same checks as JSON."""
    entry = RecordSetLicensing(
        name="demo.items",
        license_root_sha256=DIGEST_B,
        licenses=LicenseCounts({PD: 3}),
    )
    assert entry.licenses == {PD: 3}
    with pytest.raises(ValidationError, match="'CC BY' is not a license ID"):
        RecordSetLicensing(
            name="demo.items",
            license_root_sha256=DIGEST_B,
            licenses=LicenseCounts({"CC BY": 1}),
        )


def test_a_copy_is_validated_as_a_new_section() -> None:
    """`model_copy` cannot carry a change past the checks."""
    licensing = parse_licensing(_section())
    with pytest.raises(ValidationError, match="its reason codes give ok-with"):
        licensing.verdict.model_copy(update={"verdict": "ok"})
    with pytest.raises(ValidationError, match="reason_codes"):
        licensing.verdict.model_copy(update={"reason_codes": ["bogus"]})
    entry = licensing.record_sets[1].model_copy(update={"licenses": {CONFLICT: 1}})
    with pytest.raises(ValidationError, match="'unverified' must be present"):
        licensing.model_copy(update={"record_sets": [licensing.record_sets[0], entry]})
    with pytest.raises(ValidationError, match="Extra inputs"):
        licensing.registry.model_copy(update={"url": "x"})
    copied = licensing.model_copy(
        update={"registry": {"version": "2", "sha256": DIGEST_B}}
    )
    assert copied.registry == RegistryReference(version="2", sha256=DIGEST_B)
    assert copied.verdict is licensing.verdict
    assert licensing.model_copy(deep=True) == licensing
    assert type(licensing.model_copy()) is Licensing


def test_the_section_is_an_object() -> None:
    """Anything else is a structure error."""
    for value in (None, [], "licensing"):
        with pytest.raises(LockStructureError) as caught:
            parse_licensing(value)
        assert str(caught.value).startswith("licensing: ")


@pytest.mark.parametrize("member", ["registry", "record_sets", "verdict"])
def test_every_member_of_the_section_is_required(member: str) -> None:
    """No member has a default."""
    section = _section()
    del section[member]
    _refused(section, f"licensing.{member}: Field required")


def test_an_unknown_member_is_refused_at_every_level() -> None:
    """An unknown member is a structure error."""
    _refused(_section(note="x"), "licensing.note: Extra inputs are not permitted")
    section = _section()
    section["registry"]["url"] = "x"
    _refused(section, "licensing.registry.url: Extra inputs are not permitted")
    section = _section()
    section["record_sets"][1]["records"] = 0
    _refused(
        section, "licensing.record_sets[1].records: Extra inputs are not permitted"
    )
    section = _section()
    section["verdict"]["reasons"] = []
    _refused(section, "licensing.verdict.reasons: Extra inputs are not permitted")


@pytest.mark.parametrize("version", ["", "a b", "a" * 65, "-1"])
def test_the_registry_version_has_its_grammar(version: str) -> None:
    """The pattern of "`licensing`" in the lock specification."""
    _refused(
        _section(registry={"version": version, "sha256": DIGEST_A}),
        f"licensing.registry.version: {version!r} is not a registry version",
    )


@pytest.mark.parametrize(
    "sha256", ["a" * 64, DIGEST_A.upper(), DIGEST_A + " ", "sha256:"]
)
def test_each_digest_is_a_digest_string(sha256: str) -> None:
    """A digest string, for the registry and for each license root."""
    _refused(
        _section(registry={"version": "1", "sha256": sha256}),
        f"licensing.registry.sha256: {sha256!r} is not a digest string",
    )
    section = _section()
    section["record_sets"][0]["license_root_sha256"] = sha256
    _refused(
        section,
        f"licensing.record_sets[0].license_root_sha256: {sha256!r} is not a"
        " digest string",
    )


@pytest.mark.parametrize("name", ["demo", "Demo.items", "demo.items.x"])
def test_each_record_set_has_a_record_set_name(name: str) -> None:
    """The pattern of "Record Sets" in the lock specification."""
    section = _section()
    section["record_sets"][0]["name"] = name
    _refused(
        section, f"licensing.record_sets[0].name: {name!r} is not a record-set name"
    )


@pytest.mark.parametrize(
    "names",
    [["demo.others", "demo.items"], ["demo.items", "demo.items"]],
)
def test_the_record_sets_are_sorted_by_name_without_repeats(names: list[str]) -> None:
    """A sorted array of the lock is strictly ascending."""
    section = _section()
    for entry, name in zip(section["record_sets"], names, strict=True):
        entry["name"] = name
    _refused(section, "licensing: record_sets must be sorted by name, without repeats")


def test_each_license_count_is_a_license_id_and_a_positive_integer() -> None:
    """Strict, so a boolean is not a count."""
    section = _section()
    section["record_sets"][0]["licenses"] = {"CC BY": 1}
    _refused(
        section,
        "licensing.record_sets[0].licenses: 'CC BY' is not a license ID",
    )
    for count in (0, True, 1.0, "1", MAX_INTEGER + 1, None):
        section = _section()
        section["record_sets"][0]["licenses"] = {PD: count}
        _refused(
            section,
            f"licensing.record_sets[0].licenses: the count of {PD} is {count!r},"
            " not 1 to 2^53 - 1",
        )
    section = _section()
    section["record_sets"][0]["licenses"] = {PD: MAX_INTEGER, BY: 1}
    assert parse_licensing(section).record_sets[0].licenses == {PD: MAX_INTEGER, BY: 1}
    for value in ([], "CC0-1.0", None):
        section = _section()
        section["record_sets"][0]["licenses"] = value
        _refused(
            section,
            "licensing.record_sets[0].licenses: licenses must be an object, not"
            f" {type(value).__name__}",
        )


@pytest.mark.parametrize(
    ("member", "value", "kind"),
    [
        ("verdict", "okay", "Verdict"),
        ("verdict", "OK", "Verdict"),
        ("commercial_use", "required", "Permission"),
        ("share_alike", "allowed", "Obligation"),
    ],
)
def test_each_verdict_member_is_one_of_its_states(
    member: str, value: str, kind: str
) -> None:
    """An unknown state fails closed."""
    section = _section()
    section["verdict"][member] = value
    _refused(section, f"licensing.verdict.{member}: {value!r} is not a valid {kind}")


@pytest.mark.parametrize("value", [1, None, True, b"ok"])
def test_a_verdict_member_that_is_not_a_string_is_refused(value: object) -> None:
    """Strict: no conversion from another type."""
    section = _section()
    section["verdict"]["verdict"] = value
    with pytest.raises(LockStructureError) as caught:
        parse_licensing(section)
    assert str(caught.value).startswith("licensing.verdict.verdict: ")


def test_an_unknown_reason_code_is_refused() -> None:
    """A reader fails closed on a code it does not know."""
    section = _section()
    section["verdict"]["reason_codes"] = [
        "attribution_required",
        "derivatives_forbidden",
    ]
    _refused(
        section,
        "licensing.verdict.reason_codes[1]: 'derivatives_forbidden' is not a valid"
        " ReasonCode",
    )
    section["verdict"]["reason_codes"] = "attribution_required"
    with raises_exactly(
        LockStructureError,
        "licensing.verdict.reason_codes: Input should be a valid tuple",
    ):
        parse_licensing(section)


@pytest.mark.parametrize("shape", [dict.fromkeys, set])
def test_an_array_is_an_array_and_never_an_object_or_a_set(
    shape: Callable[[list[str]], object],
) -> None:
    """Only an array becomes a tuple, so an object's keys never pass as codes."""
    section = _section()
    section["verdict"]["reason_codes"] = shape(["attribution_required"])
    with pytest.raises(LockStructureError) as caught:
        parse_licensing(section)
    assert str(caught.value).startswith("licensing.verdict.reason_codes: ")
    section = _section()
    section["record_sets"] = shape(["demo.items"])
    with pytest.raises(LockStructureError) as caught:
        parse_licensing(section)
    assert str(caught.value).startswith("licensing.record_sets: ")


@pytest.mark.parametrize(
    "codes",
    [
        ["commercial_use_forbidden", "attribution_required"],
        ["attribution_required", "attribution_required"],
    ],
)
def test_the_reason_codes_are_sorted_without_repeats(codes: list[str]) -> None:
    """Out of order, and repeated: each breaks the order of a sorted array."""
    section = _section(
        verdict=_verdict_object(
            "ok-with-obligations", "forbidden", "not_required", *codes
        )
    )
    _refused(section, "licensing.verdict: reason_codes must be sorted, without repeats")


@pytest.mark.parametrize(
    ("verdict", "message"),
    [
        (
            _verdict_object("ok", "allowed", "not_required", "attribution_required"),
            "verdict is ok, but its reason codes give ok-with-obligations",
        ),
        (
            _verdict_object(
                "blocked", "allowed", "not_required", "attribution_required"
            ),
            "verdict is blocked, but its reason codes give ok-with-obligations",
        ),
        (
            _verdict_object("ok-with-obligations", "allowed", "unknown", "unverified"),
            "verdict is ok-with-obligations, but its reason codes give blocked",
        ),
        (
            _verdict_object("ok-with-obligations", "allowed", "not_required"),
            "verdict is ok-with-obligations, but its reason codes give ok",
        ),
        (
            _verdict_object(
                "ok-with-obligations", "unknown", "not_required", "attribution_required"
            ),
            "commercial_use is unknown, but its reason codes give allowed",
        ),
        (
            _verdict_object("blocked", "allowed", "unknown", "unverified"),
            "commercial_use is allowed, but its reason codes give unknown",
        ),
        (
            _verdict_object(
                "ok-with-obligations",
                "unknown",
                "not_required",
                "commercial_use_forbidden",
            ),
            "commercial_use is unknown, but its reason codes give forbidden",
        ),
        (
            _verdict_object(
                "ok-with-obligations",
                "allowed",
                "not_required",
                "commercial_use_unknown",
            ),
            "commercial_use is allowed, but its reason codes give unknown",
        ),
        (
            _verdict_object(
                "ok-with-obligations", "allowed", "unknown", "share_alike_required"
            ),
            "share_alike is unknown, but its reason codes give required",
        ),
        (
            _verdict_object("blocked", "unknown", "not_required", "unverified"),
            "share_alike is not_required, but its reason codes give unknown",
        ),
        (
            _verdict_object(
                "blocked", "allowed", "not_required", "share_alike_unknown"
            ),
            "share_alike is not_required, but its reason codes give unknown",
        ),
        (
            _verdict_object("blocked", "allowed", "required", "share_alike_unknown"),
            "share_alike is required, but its reason codes give unknown",
        ),
    ],
)
def test_the_verdict_members_must_follow_from_the_codes(
    verdict: dict[str, object], message: str
) -> None:
    """The reader's check of the verdict against its own reason codes."""
    _refused(_section(verdict=verdict), f"licensing.verdict: {message}")


def test_a_combined_code_requires_its_parts() -> None:
    """Both combined codes: share_alike_conflict and share_alike_with_non_commercial."""
    conflict = _verdict_object(
        "blocked", "allowed", "not_required", "share_alike_conflict"
    )
    _refused(
        _section(verdict=conflict),
        "licensing.verdict: share_alike_conflict holds without share_alike_required",
    )
    message = (
        "licensing.verdict: share_alike_with_non_commercial holds without both"
        " share_alike_required and commercial_use_forbidden"
    )
    for codes, commercial_use, share_alike in (
        (["share_alike_with_non_commercial"], "allowed", "not_required"),
        (
            ["share_alike_required", "share_alike_with_non_commercial"],
            "allowed",
            "required",
        ),
        (
            ["commercial_use_forbidden", "share_alike_with_non_commercial"],
            "forbidden",
            "not_required",
        ),
    ):
        verdict = _verdict_object("blocked", commercial_use, share_alike, *codes)
        _refused(_section(verdict=verdict), message)


def test_a_consistent_verdict_with_combined_codes_parses() -> None:
    """Both combined codes, with their parts."""
    codes = [
        "commercial_use_forbidden",
        "share_alike_conflict",
        "share_alike_required",
        "share_alike_with_non_commercial",
    ]
    verdict = _verdict_object("blocked", "forbidden", "required", *codes)
    assert parse_licensing(_section(verdict=verdict)).verdict.verdict is Verdict.BLOCKED


@pytest.mark.parametrize("license_id", sorted(RESERVED_LICENSES))
def test_a_reserved_license_requires_the_code_unverified(license_id: str) -> None:
    """Every registry leaves a reserved ID unverified, so a reader can check it."""
    section = _section()
    section["record_sets"][1]["licenses"] = {license_id: 1}
    _refused(
        section,
        f"licensing: a record carries {license_id}, so 'unverified' must be present",
    )
    section["verdict"] = _verdict_object(
        "blocked", "unknown", "unknown", "attribution_required", "unverified"
    )
    assert parse_licensing(section).license_ids() == {BY, PD, license_id}


@pytest.mark.parametrize("license_id", CASE_VARIANTS)
def test_a_reserved_license_in_any_case_requires_the_code_unverified(
    license_id: str,
) -> None:
    """The reader's check recognizes a reserved ID in every letter case."""
    section = _section()
    section["record_sets"][1]["licenses"] = {license_id: 1}
    _refused(
        section,
        f"licensing: a record carries {license_id}, so 'unverified' must be present",
    )


def test_a_computed_verdict_is_a_valid_section_member() -> None:
    """The verdict object that `compute_verdict` returns parses back."""
    verdict = _verdict(SA, NC, ABSENT)
    section = _section(verdict=verdict.model_dump(mode="json"))
    assert parse_licensing(section).verdict == verdict


def test_a_verdict_object_is_checked_when_it_is_built() -> None:
    """The model refuses an inconsistent verdict object from Python too."""
    with pytest.raises(ValidationError, match="its reason codes give ok"):
        LicenseVerdict(
            verdict=Verdict.BLOCKED,
            commercial_use=Permission.ALLOWED,
            share_alike=Obligation.NOT_REQUIRED,
            reason_codes=[],
        )


def test_a_state_of_another_kind_is_refused_though_it_is_spelled_alike() -> None:
    """`unknown` is a permission and an obligation, but one is not the other."""
    with pytest.raises(ValidationError, match="commercial_use"):
        LicenseVerdict(
            verdict=Verdict.OK_WITH_OBLIGATIONS,
            commercial_use=untyped(Obligation.UNKNOWN),
            share_alike=Obligation.NOT_REQUIRED,
            reason_codes=[ReasonCode.COMMERCIAL_USE_UNKNOWN],
        )
    with pytest.raises(ValidationError, match="share_alike"):
        LicenseVerdict(
            verdict=Verdict.BLOCKED,
            commercial_use=Permission.ALLOWED,
            share_alike=untyped(Permission.UNKNOWN),
            reason_codes=[ReasonCode.SHARE_ALIKE_UNKNOWN],
        )
    members = {
        "verdict": Verdict.OK,
        "commercial_use": Permission.ALLOWED,
        "share_alike": Obligation.NOT_REQUIRED,
        "reason_codes": [],
    }
    assert LicenseVerdict.model_validate(members).verdict is Verdict.OK


def test_the_json_schema_names_every_state() -> None:
    """The lock's JSON Schema can list the closed vocabularies."""
    definitions = Licensing.model_json_schema()["$defs"]
    assert definitions["Verdict"]["enum"] == [member.value for member in Verdict]
    assert definitions["ReasonCode"]["enum"] == [member.value for member in ReasonCode]
    assert definitions["Permission"]["enum"] == [member.value for member in Permission]
    assert definitions["Obligation"]["enum"] == [member.value for member in Obligation]


def test_the_counts_match_the_record_sets_of_content() -> None:
    """Same names, same order, and counts that sum to each record count."""
    licensing = parse_licensing(_section())
    licensing.check_record_counts([("demo.items", 3), ("demo.others", 0)])


@pytest.mark.parametrize(
    "record_sets",
    [
        [("demo.others", 0), ("demo.items", 3)],
        [("demo.items", 3)],
        [("demo.items", 3), ("demo.others", 0), ("demo.more", 0)],
        [],
    ],
)
def test_the_record_sets_must_be_those_of_content(
    record_sets: list[tuple[str, int]],
) -> None:
    """One element per record set, in the same order."""
    with raises_exactly(
        LockStructureError,
        "licensing.record_sets must name the record sets of content, in the same order",
    ):
        parse_licensing(_section()).check_record_counts(record_sets)


@pytest.mark.parametrize(("items", "others"), [(2, 0), (4, 0), (3, 1)])
def test_the_counts_must_sum_to_the_record_count(items: int, others: int) -> None:
    """For a full and for an empty record set."""
    name = "demo.items" if items != 3 else "demo.others"
    with raises_exactly(
        LockStructureError,
        f"licensing.record_sets[{name}].licenses: counts must sum to the record count",
    ):
        parse_licensing(_section()).check_record_counts(
            [("demo.items", items), ("demo.others", others)]
        )


@pytest.mark.parametrize(
    "item",
    [
        ["demo.items", 3],
        ("demo.items",),
        ("demo.items", 3, 0),
        (5, 3),
        ("demo.items", True),
        ("demo.items", "3"),
    ],
)
def test_check_record_counts_takes_pairs_of_a_name_and_a_count(item: object) -> None:
    """Anything else is a defect in the caller."""
    with raises_exactly(
        InternalError,
        "expected a record set's name and record count as a pair, not"
        f" {type(item).__name__}",
    ):
        parse_licensing(_section()).check_record_counts(
            [untyped(item), ("demo.others", 0)]
        )


def test_check_record_counts_takes_a_sequence() -> None:
    """Text, a mapping, a generator, or None is a defect in the caller."""
    licensing = parse_licensing(_section())
    for value in ("demo.items", None, {"demo.items": 3}, iter([("demo.items", 3)])):
        with raises_exactly(
            InternalError,
            "expected a sequence of names and record counts, not"
            f" {type(value).__name__}",
        ):
            licensing.check_record_counts(untyped(value))


def test_a_section_copy_is_independent() -> None:
    """Parsing does not keep a reference to the caller's mutable values."""
    section = _section()
    licensing = parse_licensing(section)
    changed = copy.deepcopy(section)
    section["record_sets"][0]["licenses"][PD] = 7
    assert licensing.model_dump(mode="json") == changed
