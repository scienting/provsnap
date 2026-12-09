# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier agree on the license registry and the verdict.

Covers "`licensing`" and "The Verdict" in the lock specification
(`docs/spec/lock-v1.md`): comparing license IDs, the rules of a registry, keys,
matching, assignment, overlap, and the verdict. A registry is drawn as
provsnap's registry document, which `licensing.py` defines, and handed to the
verifier in the form its functions take: the facts of each license, the
compatible pairs, and for each record set its key columns and its rules. The
citation members of a rule, the registry's version, and its other members belong
to provsnap's file format alone, which lock-v1 does not specify, so only the
rules that lock-v1 states are compared. ADR 0030 holds the reasons for these
rules.
"""

import itertools
import string
from typing import cast

from exact_errors import untyped
from hypothesis import assume, event, given
from hypothesis import strategies as st
from property.differential import ACCEPTED, LICENSE_IDS, agree

from oracle.lockv1 import assign_license as oracle_assign_license
from oracle.lockv1 import check_registry_license_ids, load_rules, verdict
from provsnap._core.licensing import (
    CONFLICT,
    UNVERIFIED,
    Mode,
    assign_license,
    compute_verdict,
    load_registry,
)

REGISTRY_INVALID = "registry.invalid"
PERMISSIONS = ("allowed", "unknown", "forbidden")
OBLIGATIONS = ("not_required", "unknown", "required")
ARCHETYPES = (
    ("allowed", "allowed", "not_required", "not_required"),
    ("allowed", "allowed", "not_required", "required"),
    ("allowed", "allowed", "required", "required"),
    ("allowed", "forbidden", "not_required", "required"),
    ("allowed", "forbidden", "required", "required"),
    ("forbidden", "allowed", "not_required", "not_required"),
    ("unknown", "unknown", "unknown", "unknown"),
)
"""Facts like those of CC0, CC-BY, CC-BY-SA, CC-BY-NC, CC-BY-NC-SA, a license
that forbids redistribution, and one that states nothing. They are test
inputs, not statements about real licenses."""

FACT_NAMES = ("redistribution", "commercial_use", "share_alike", "attribution")
KEY_COLUMNS = ("license_note", "license_url", "source_name", "terms")
UNICODE_SPACE = "\xa0\x85\x1c\u2028\u3000"
"""Characters that Python's `str.strip` removes and the trimming of a key's
text does not: a no-break space, a next-line character, a file separator, a line
separator, and `U+3000`, the full-width space."""

KEY_TEXTS = (
    "CC0",
    "cc0",
    "CC0 ",
    "\tCC0\n",
    "CC-BY",
    "",
    " ",
    "\xa0CC0",
    "CC0\u3000",
    "\x85x",
    "x",
    "\xe9",
)
"""Key values: equal after trimming the six ASCII whitespace characters, or
not; blank; and with whitespace that only Unicode defines."""

ASCII_WHITESPACE = " \t\n\r\x0c\x0b"

type Document = dict[str, object]
type OracleRule = dict[str, object]


def _fold(license_id: str) -> str:
    return license_id.translate(
        str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
    )


def _swapcase(license_id: str) -> str:
    # License IDs are ASCII, so only ASCII letters change case.
    return "".join(
        char.lower() if char.isupper() else char.upper() for char in license_id
    )


RESERVED_FOLDED = {_fold(UNVERIFIED), _fold(CONFLICT)}
DESCRIBED_IDS = LICENSE_IDS.filter(
    lambda license_id: _fold(license_id) not in RESERVED_FOLDED
)


@st.composite
def facts(draw: st.DrawFn) -> dict[str, str]:
    """Draw the four facts of one license.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        Each fact's state.
    """
    if draw(st.booleans()):
        return dict(zip(FACT_NAMES, draw(st.sampled_from(ARCHETYPES)), strict=True))
    states = (PERMISSIONS, PERMISSIONS, OBLIGATIONS, OBLIGATIONS)
    return {
        name: draw(st.sampled_from(choices))
        for name, choices in zip(FACT_NAMES, states, strict=True)
    }


def _overlap_key(values: tuple[str | None, ...]) -> tuple[str, ...]:
    # A rule's key as the overlap test compares it: trimmed, with null, the
    # empty string, and blank text as one value.
    return tuple((value or "").strip(ASCII_WHITESPACE) for value in values)


@st.composite
def registries(draw: st.DrawFn) -> Document:
    """Draw a valid registry document of provsnap's format.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The document: up to eight licenses, compatible pairs among them, a
        record set or two with up to three key columns each, and rules that
        never overlap.
    """
    ids = draw(st.lists(DESCRIBED_IDS, min_size=1, max_size=8, unique_by=_fold))
    licenses = {license_id: draw(facts()) for license_id in ids}
    pairs = [
        list(pair) if draw(st.booleans()) else list(reversed(pair))
        for pair in itertools.combinations(ids, 2)
        if draw(st.integers(0, 3)) == 0
    ]
    record_sets: dict[str, object] = {}
    rules: dict[str, object] = {}
    for name in draw(
        st.sampled_from((("demo.items",), ("demo.items", "pubchem.annotations")))
    ):
        columns = sorted(draw(st.sets(st.sampled_from(KEY_COLUMNS), max_size=3)))
        record_sets[name] = {"columns": columns}
        taken: set[tuple[str, ...]] = set()
        for _ in range(draw(st.integers(0, 5))):
            values = tuple(
                draw(st.none() | st.sampled_from(KEY_TEXTS)) for _ in columns
            )
            if _overlap_key(values) in taken:
                continue
            taken.add(_overlap_key(values))
            rules[f"r{len(rules)}"] = product_rule(
                name, columns, values, draw(st.sampled_from(ids))
            )
    return {
        "version": "1",
        "licenses": licenses,
        "share_alike_compatible": pairs,
        "record_sets": record_sets,
        "rules": rules,
    }


def product_rule(
    record_set: str,
    columns: list[str],
    values: tuple[str | None, ...],
    license_id: object,
) -> dict[str, object]:
    """Write one rule in provsnap's registry format.

    Args:
        record_set: The rule's record set.
        columns: The record set's key columns.
        values: The expected value of each key column, `None` for null.
        license_id: The license that the rule assigns.

    Returns:
        The rule, with text in `match` and the null columns in `null`.
    """
    return {
        "record_set": record_set,
        "match": {
            column: value
            for column, value in zip(columns, values, strict=True)
            if value is not None
        },
        "null": [
            column
            for column, value in zip(columns, values, strict=True)
            if value is None
        ],
        "license": license_id,
        "statement_url": "https://example.org/terms",
        "checked_on": "2026-11-28",
    }


def licenses_of(document: Document) -> dict[str, dict[str, str]]:
    """Read the facts of each license of a registry document.

    Args:
        document: The registry document.

    Returns:
        Each license's facts.
    """
    return cast("dict[str, dict[str, str]]", document["licenses"])


def pairs_of(document: Document) -> list[list[str]]:
    """Read the compatible pairs of a registry document.

    Args:
        document: The registry document.

    Returns:
        Each pair of share-alike licenses that the registry declares compatible.
    """
    return cast("list[list[str]]", document["share_alike_compatible"])


def record_sets_of(document: Document) -> list[str]:
    """List the record sets of a registry document.

    Args:
        document: The registry document.

    Returns:
        Their names, sorted.
    """
    return sorted(cast("dict[str, object]", document["record_sets"]))


def rules_of(document: Document) -> dict[str, dict[str, object]]:
    """Read the rules of a registry document.

    Args:
        document: The registry document.

    Returns:
        Each rule, by its ID.
    """
    return cast("dict[str, dict[str, object]]", document["rules"])


def match_of(rule: dict[str, object]) -> dict[str, object]:
    """Read the text that a rule expects in each of its key columns.

    Args:
        rule: The rule, in provsnap's format.

    Returns:
        Its `match` member.
    """
    return cast("dict[str, object]", rule["match"])


def key_columns(document: Document, record_set: str) -> list[str]:
    """List a record set's key columns.

    Args:
        document: The registry document.
        record_set: The record set's name.

    Returns:
        Its key columns.
    """
    record_sets = cast("dict[str, dict[str, list[str]]]", document["record_sets"])
    return list(record_sets[record_set]["columns"])


def oracle_rules(document: Document, record_set: str) -> list[OracleRule]:
    """Write a record set's rules in the form the verifier takes.

    Args:
        document: The registry document.
        record_set: The record set's name.

    Returns:
        Each rule as its ID, its key (a value or `None` for each key column
        that it gives), and its license.
    """
    found: list[OracleRule] = []
    for rule_id, rule in rules_of(document).items():
        if rule["record_set"] != record_set:
            continue
        key = match_of(rule) | dict.fromkeys(cast("list[str]", rule["null"]))
        found.append({"id": rule_id, "key": key, "license": rule["license"]})
    return found


@st.composite
def license_sets(draw: st.DrawFn, document: Document) -> list[str]:
    """Draw the license IDs of a lock's records, repeats included.

    Args:
        draw: Hypothesis's draw function.
        document: The registry, whose IDs most of them are.

    Returns:
        IDs of the registry, the same in another letter case (another ID,
        absent from the registry), reserved IDs in any case, and absent IDs.
    """
    described = sorted(licenses_of(document))
    universe = st.one_of(
        st.sampled_from(described),
        st.sampled_from(described)
        .map(_swapcase)
        .filter(lambda value: value not in described),
        st.sampled_from(
            (
                UNVERIFIED,
                CONFLICT,
                _fold(UNVERIFIED),
                CONFLICT.upper(),
                "LicenseRef-Provsnap-Unverified",
            )
        ),
        LICENSE_IDS,
    )
    return draw(st.lists(universe, max_size=10))


@given(st.data(), registries())
def test_verdicts_agree(data: st.DataObject, document: Document) -> None:
    """Both give a set of licenses one verdict under one registry."""
    license_ids = data.draw(license_sets(document))
    found = agree(
        lambda: compute_verdict(
            license_ids, load_registry(document), mode=Mode.REDISTRIBUTION
        ).model_dump(mode="json"),
        lambda: verdict(license_ids, licenses_of(document), pairs_of(document)),
        ACCEPTED,
    )
    event(f"verdict {cast('dict[str, str]', found.result)['verdict']}")


KEY_FAULTS = (
    "none",
    "none",
    "column absent",
    "column unknown",
    "not text",
    "not an object",
)
"""The faults of a record's keys; "none" twice, so half the keys are valid."""

STRAYS: tuple[object, ...] = (["CC0"], [], "CC0", "", None, 1, ("x",))
"""Keys that are not objects."""


@st.composite
def keys_of(
    draw: st.DrawFn,
    document: Document,
    record_set: str,
    *,
    faults: tuple[str, ...] = KEY_FAULTS,
    strays: tuple[object, ...] = STRAYS,
) -> tuple[list[dict[str, object]], str]:
    """Draw a record's keys, perhaps one malformed.

    Most keys are a rule's own key, with ASCII whitespace added around its
    text, so that they match; the rest are drawn from the same values.

    Args:
        draw: Hypothesis's draw function.
        document: The registry.
        record_set: The record set of the record.
        faults: The faults to draw one from, each one of `KEY_FAULTS`.
        strays: The keys that are not objects, for the fault of one.

    Returns:
        The keys, and `ACCEPTED` or the condition of the malformed key.
    """
    columns = key_columns(document, record_set)
    rules = oracle_rules(document, record_set)
    keys: list[dict[str, object]] = []
    for _ in range(draw(st.integers(0, 3))):
        key: dict[str, object]
        if rules and draw(st.booleans()):
            key = dict(cast("dict[str, object]", draw(st.sampled_from(rules))["key"]))
            # ASCII whitespace keeps the key matching its rule; whitespace
            # that only Unicode defines makes it another value.
            space = ASCII_WHITESPACE + draw(st.sampled_from(("", UNICODE_SPACE)))
            pad = st.text(space, max_size=2)
            for column, value in key.items():
                if isinstance(value, str):
                    key[column] = draw(pad) + value + draw(pad)
        else:
            key = {
                column: draw(st.none() | st.sampled_from(KEY_TEXTS))
                for column in columns
            }
        keys.append(key)
    fault = draw(st.sampled_from(faults))
    if fault == "none" or (fault in {"column absent", "not text"} and not columns):
        return keys, ACCEPTED
    if fault == "not an object":
        # A key that is not an object holds none of the key columns, as a
        # carrier line that is not an object does.
        stray = draw(st.sampled_from(strays))
        keys.insert(draw(st.integers(0, len(keys))), untyped(stray))
        return keys, "record.column_mismatch"
    bad: dict[str, object] = {
        column: draw(st.sampled_from(KEY_TEXTS)) for column in columns
    }
    if fault == "column absent":
        del bad[draw(st.sampled_from(columns))]
        code = "record.column_mismatch"
    elif fault == "column unknown":
        bad["_license"] = "x"
        code = "record.column_mismatch"
    else:
        bad[draw(st.sampled_from(columns))] = draw(
            st.sampled_from((1, 1.5, True, ["CC0"], b"CC0"))
        )
        code = "canonical.type_mismatch"
    keys.insert(draw(st.integers(0, len(keys))), bad)
    return keys, code


@given(st.data(), registries())
def test_license_assignments_agree(data: st.DataObject, document: Document) -> None:
    """Both give a record's keys one license, or reject a malformed key alike.

    A key that is not an object, such as a list or null, is
    `record.column_mismatch`, as a carrier line that is not an object is.
    """
    record_set = data.draw(st.sampled_from(record_sets_of(document)))
    keys, code = data.draw(keys_of(document, record_set))
    found = agree(
        lambda: assign_license(load_registry(document), record_set, keys).license,
        lambda: oracle_assign_license(
            key_columns(document, record_set), oracle_rules(document, record_set), keys
        ),
        code,
    )
    if found.code == ACCEPTED:
        kinds = {UNVERIFIED: "unverified", CONFLICT: "conflict"}
        event(kinds.get(str(found.result), "a rule's license"))


@given(st.data(), registries())
def test_keys_in_unicode_whitespace_agree(
    data: st.DataObject, document: Document
) -> None:
    """Both keep whitespace that only Unicode defines in a key's text.

    Each example takes a rule's own key and puts such whitespace before or
    after one of its texts, so that the key is another value: ASCII
    whitespace alone is trimmed.
    """
    rule_keys = [
        (record_set, cast("dict[str, object]", rule["key"]))
        for record_set in record_sets_of(document)
        for rule in oracle_rules(document, record_set)
    ]
    rule_keys = [
        (record_set, key)
        for record_set, key in rule_keys
        if any(isinstance(value, str) for value in key.values())
    ]
    assume(rule_keys)
    record_set, rule_key = data.draw(st.sampled_from(rule_keys))
    key = dict(rule_key)
    texts = sorted(column for column, value in key.items() if isinstance(value, str))
    column = data.draw(st.sampled_from(texts))
    space = data.draw(st.sampled_from(UNICODE_SPACE))
    text = cast("str", key[column])
    key[column] = data.draw(st.sampled_from((space + text, text + space)))
    keys = [key]
    agree(
        lambda: assign_license(load_registry(document), record_set, keys).license,
        lambda: oracle_assign_license(
            key_columns(document, record_set), oracle_rules(document, record_set), keys
        ),
        ACCEPTED,
    )


@given(st.data(), registries())
def test_keys_that_are_not_objects_agree(
    data: st.DataObject, document: Document
) -> None:
    """Both reject a key that is not an object, with rules or without.

    Each example has one such key: a list, a string, or null.
    """
    record_set = data.draw(st.sampled_from(record_sets_of(document)))
    keys, code = data.draw(
        keys_of(
            document,
            record_set,
            faults=("not an object",),
            strays=(["CC0"], "CC0", None),
        )
    )
    # `keys_of` types each key as a dict, though this one is not.
    every: list[object] = [*keys]
    stray = next(key for key in every if not isinstance(key, dict))
    event(f"a key that is {type(stray).__name__}")
    agree(
        lambda: assign_license(load_registry(document), record_set, keys).license,
        lambda: oracle_assign_license(
            key_columns(document, record_set), oracle_rules(document, record_set), keys
        ),
        code,
    )


def product_load(
    document: Document,
) -> dict[str, dict[tuple[str | None, ...], tuple[str, str]]]:
    """Load a registry through provsnap.

    Args:
        document: The registry document.

    Returns:
        For each record set, each rule's trimmed key mapped to its ID and its
        license.
    """
    registry = load_registry(document)
    found: dict[str, dict[tuple[str | None, ...], tuple[str, str]]] = {
        name: {} for name in registry.columns
    }
    for (record_set, key), rule in registry.rules.items():
        found[record_set][key] = (rule.id, rule.license)
    return found


def oracle_load(
    document: Document,
) -> dict[str, dict[tuple[str | None, ...], tuple[str, str]]]:
    """Load a registry through the verifier's registry rules.

    Args:
        document: The registry document.

    Returns:
        What `product_load` returns.
    """
    check_registry_license_ids(licenses_of(document))
    return {
        record_set: load_rules(
            key_columns(document, record_set), oracle_rules(document, record_set)
        )
        for record_set in record_sets_of(document)
    }


@st.composite
def faulty_registries(draw: st.DrawFn) -> tuple[Document, str]:
    """Draw a registry, perhaps with one fault that the lock specification names.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The document, and `ACCEPTED` or `registry.invalid`.
    """
    document = draw(registries())
    licenses = dict(licenses_of(document))
    rules = {name: dict(rule) for name, rule in rules_of(document).items()}
    fault = draw(
        st.sampled_from(
            (
                "none",
                "case",
                "overlap",
                "column absent",
                "column unknown",
                "not text",
                "not a license ID",
            )
        )
    )
    if fault == "none":
        return document, ACCEPTED
    if fault == "case":
        # Two IDs that are equal after ASCII lowercasing.
        lettered = sorted(
            license_id for license_id in licenses if _swapcase(license_id) != license_id
        )
        first = draw(st.sampled_from(lettered)) if lettered else "LicenseRef-twin"
        licenses.setdefault(first, draw(facts()))
        licenses[_swapcase(first)] = draw(facts())
        return document | {"licenses": licenses}, REGISTRY_INVALID
    record_set = draw(st.sampled_from(record_sets_of(document)))
    columns = key_columns(document, record_set)
    if fault == "overlap":
        # A second rule that can match a key of the first: the same
        # values with other ASCII whitespace, and null for blank text.
        theirs = [rule for rule in rules.values() if rule["record_set"] == record_set]
        if theirs:
            other = draw(st.sampled_from(theirs))
            values = tuple(_blur(draw, other, column) for column in columns)
        else:
            values = tuple(
                draw(st.none() | st.sampled_from(KEY_TEXTS)) for _ in columns
            )
            rules["r-first"] = product_rule(
                record_set, columns, values, draw(st.sampled_from(sorted(licenses)))
            )
            values = tuple(_blur(draw, rules["r-first"], column) for column in columns)
        rules["r-overlap"] = product_rule(
            record_set, columns, values, draw(st.sampled_from(sorted(licenses)))
        )
        return document | {"rules": rules}, REGISTRY_INVALID
    values = tuple(draw(st.sampled_from(KEY_TEXTS)) for _ in columns)
    rule = product_rule(
        record_set, columns, values, draw(st.sampled_from(sorted(licenses)))
    )
    match = dict(match_of(rule))
    if fault == "column absent":
        if not columns:
            return document, ACCEPTED
        del match[draw(st.sampled_from(columns))]
    elif fault == "column unknown":
        match["_license_rule"] = "x"
    elif fault == "not text":
        if not columns:
            return document, ACCEPTED
        match[draw(st.sampled_from(columns))] = draw(
            st.sampled_from((1, 1.5, True, ["CC0"]))
        )
    else:
        rule["license"] = draw(
            st.sampled_from(("CC BY", "", "MIT;GPL", "(MIT)", "-MIT"))
        )
    rules["r-malformed"] = rule | {"match": match}
    return document | {"rules": rules}, REGISTRY_INVALID


def _blur(draw: st.DrawFn, rule: dict[str, object], column: str) -> str | None:
    # A rule's value for a column, changed in a way the overlap test ignores:
    # other ASCII whitespace at its ends, or null for blank text and back.
    value = match_of(rule).get(column)
    trimmed = value.strip(ASCII_WHITESPACE) if isinstance(value, str) else None
    if trimmed is None or trimmed == "":
        return draw(st.sampled_from((None, "", " ", "\t\n")))
    pad = st.text(ASCII_WHITESPACE, max_size=2)
    return draw(pad) + trimmed + draw(pad)


@given(faulty_registries())
def test_registry_loading_agrees(case: tuple[Document, str]) -> None:
    """Both load a registry's rules alike, or reject it alike."""
    document, code = case
    agree(lambda: product_load(document), lambda: oracle_load(document), code)
