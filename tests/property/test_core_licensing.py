# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of the license verdict, and its oracle table.

The verdict, as "The Verdict" in the lock specification (`docs/spec/lock-v1.md`)
defines it, is a function of a set of licenses that is commutative, associative,
idempotent, and monotone: adding a license never makes it more permissive. It is
also the join of the verdicts of the pairs it holds, so a table of every pair
decides every set.

`ORACLE` is that table for a test registry of 14 licenses, written as the
expected verdict of each license alone and of each unordered pair. The verdict
of every one of the 16,384 subsets is checked against the join of the
table's entries. The license facts are test inputs, not statements about real
licenses. ADR 0030 holds the reasons for the verdict.
"""

import itertools
from collections.abc import Iterable, Sequence
from random import Random
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.licensing import (
    CONFLICT,
    UNVERIFIED,
    LicenseVerdict,
    Mode,
    Registry,
    compute_verdict,
    load_registry,
    redistribution_allowed,
)

# The order of restrictiveness of each member, written out here so that the
# table does not lean on the product's own ordering.
VERDICT_ORDER = ("ok", "ok-with-obligations", "blocked")
COMMERCIAL_USE_ORDER = ("allowed", "unknown", "forbidden")
SHARE_ALIKE_ORDER = ("not_required", "unknown", "required")

OK, OBL, BLOCK = VERDICT_ORDER
ALLOWED, UNKNOWN_USE, FORBIDDEN = COMMERCIAL_USE_ORDER
NOT_REQUIRED, UNKNOWN_SA, REQUIRED = SHARE_ALIKE_ORDER

CODES = {
    "UV": "unverified",
    "RF": "redistribution_forbidden",
    "RU": "redistribution_unknown",
    "SU": "share_alike_unknown",
    "SC": "share_alike_conflict",
    "SN": "share_alike_with_non_commercial",
    "CF": "commercial_use_forbidden",
    "CU": "commercial_use_unknown",
    "SR": "share_alike_required",
    "AR": "attribution_required",
    "AU": "attribution_unknown",
}
"""The short names of the reason codes in `ORACLE`."""

_A, _F, _U = "allowed", "forbidden", "unknown"
_R, _N = "required", "not_required"

TEST_FACTS = {
    # Each gives redistribution, commercial use, share-alike, and attribution.
    "pd": (_A, _A, _N, _N),
    "by": (_A, _A, _N, _R),
    "sa1": (_A, _A, _R, _R),
    "sa2": (_A, _A, _R, _R),
    "sa3": (_A, _A, _R, _R),
    "nc": (_A, _F, _N, _R),
    "ncsa": (_A, _F, _R, _R),
    "nored": (_F, _F, _N, _R),
    "redunk": (_U, _A, _N, _N),
    "cuunk": (_A, _U, _N, _U),
    "saunk": (_A, _A, _U, _N),
}
"""The facts of each license that the test registry describes."""

TEST_COMPATIBLE = (("sa1", "sa2"), ("sa2", "ncsa"))
"""The share-alike pairs that the test registry declares compatible."""

TEST_LICENSES = {
    **{name: f"LicenseRef-test-{name}" for name in TEST_FACTS},
    "absent": "LicenseRef-test-absent",
    "unverified": UNVERIFIED,
    "conflict": CONFLICT,
}
"""The 14 test licenses: 11 described, one absent, and the two reserved IDs."""

ORACLE: dict[tuple[str, ...], tuple[str, str, str, str]] = {
    ("pd",): (OK, ALLOWED, NOT_REQUIRED, ""),
    ("by",): (OBL, ALLOWED, NOT_REQUIRED, "AR"),
    ("sa1",): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("sa2",): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("sa3",): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("nc",): (OBL, FORBIDDEN, NOT_REQUIRED, "AR CF"),
    ("ncsa",): (OBL, FORBIDDEN, REQUIRED, "AR CF SR"),
    ("nored",): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RF"),
    ("redunk",): (BLOCK, ALLOWED, NOT_REQUIRED, "RU"),
    ("cuunk",): (OBL, UNKNOWN_USE, NOT_REQUIRED, "AU CU"),
    ("saunk",): (BLOCK, ALLOWED, UNKNOWN_SA, "SU"),
    ("absent",): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("unverified",): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("conflict",): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("pd", "by"): (OBL, ALLOWED, NOT_REQUIRED, "AR"),
    ("pd", "sa1"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("pd", "sa2"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("pd", "sa3"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("pd", "nc"): (OBL, FORBIDDEN, NOT_REQUIRED, "AR CF"),
    ("pd", "ncsa"): (OBL, FORBIDDEN, REQUIRED, "AR CF SR"),
    ("pd", "nored"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RF"),
    ("pd", "redunk"): (BLOCK, ALLOWED, NOT_REQUIRED, "RU"),
    ("pd", "cuunk"): (OBL, UNKNOWN_USE, NOT_REQUIRED, "AU CU"),
    ("pd", "saunk"): (BLOCK, ALLOWED, UNKNOWN_SA, "SU"),
    ("pd", "absent"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("pd", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("pd", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("by", "sa1"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("by", "sa2"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("by", "sa3"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("by", "nc"): (OBL, FORBIDDEN, NOT_REQUIRED, "AR CF"),
    ("by", "ncsa"): (OBL, FORBIDDEN, REQUIRED, "AR CF SR"),
    ("by", "nored"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RF"),
    ("by", "redunk"): (BLOCK, ALLOWED, NOT_REQUIRED, "AR RU"),
    ("by", "cuunk"): (OBL, UNKNOWN_USE, NOT_REQUIRED, "AR AU CU"),
    ("by", "saunk"): (BLOCK, ALLOWED, UNKNOWN_SA, "AR SU"),
    ("by", "absent"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AR UV"),
    ("by", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AR UV"),
    ("by", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AR UV"),
    ("sa1", "sa2"): (OBL, ALLOWED, REQUIRED, "AR SR"),
    ("sa1", "sa3"): (BLOCK, ALLOWED, REQUIRED, "AR SC SR"),
    ("sa1", "nc"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SN"),
    ("sa1", "ncsa"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SC SR SN"),
    ("sa1", "nored"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF RF SR SN"),
    ("sa1", "redunk"): (BLOCK, ALLOWED, REQUIRED, "AR RU SR"),
    ("sa1", "cuunk"): (OBL, UNKNOWN_USE, REQUIRED, "AR AU CU SR"),
    ("sa1", "saunk"): (BLOCK, ALLOWED, REQUIRED, "AR SR SU"),
    ("sa1", "absent"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa1", "unverified"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa1", "conflict"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa2", "sa3"): (BLOCK, ALLOWED, REQUIRED, "AR SC SR"),
    ("sa2", "nc"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SN"),
    ("sa2", "ncsa"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SN"),
    ("sa2", "nored"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF RF SR SN"),
    ("sa2", "redunk"): (BLOCK, ALLOWED, REQUIRED, "AR RU SR"),
    ("sa2", "cuunk"): (OBL, UNKNOWN_USE, REQUIRED, "AR AU CU SR"),
    ("sa2", "saunk"): (BLOCK, ALLOWED, REQUIRED, "AR SR SU"),
    ("sa2", "absent"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa2", "unverified"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa2", "conflict"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa3", "nc"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SN"),
    ("sa3", "ncsa"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SC SR SN"),
    ("sa3", "nored"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF RF SR SN"),
    ("sa3", "redunk"): (BLOCK, ALLOWED, REQUIRED, "AR RU SR"),
    ("sa3", "cuunk"): (OBL, UNKNOWN_USE, REQUIRED, "AR AU CU SR"),
    ("sa3", "saunk"): (BLOCK, ALLOWED, REQUIRED, "AR SR SU"),
    ("sa3", "absent"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa3", "unverified"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("sa3", "conflict"): (BLOCK, UNKNOWN_USE, REQUIRED, "AR SR UV"),
    ("nc", "ncsa"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SN"),
    ("nc", "nored"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RF"),
    ("nc", "redunk"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RU"),
    ("nc", "cuunk"): (OBL, FORBIDDEN, NOT_REQUIRED, "AR AU CF CU"),
    ("nc", "saunk"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF SU"),
    ("nc", "absent"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF UV"),
    ("nc", "unverified"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF UV"),
    ("nc", "conflict"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF UV"),
    ("ncsa", "nored"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF RF SR SN"),
    ("ncsa", "redunk"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF RU SR"),
    ("ncsa", "cuunk"): (OBL, FORBIDDEN, REQUIRED, "AR AU CF CU SR"),
    ("ncsa", "saunk"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR SU"),
    ("ncsa", "absent"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR UV"),
    ("ncsa", "unverified"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR UV"),
    ("ncsa", "conflict"): (BLOCK, FORBIDDEN, REQUIRED, "AR CF SR UV"),
    ("nored", "redunk"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR CF RF RU"),
    ("nored", "cuunk"): (BLOCK, FORBIDDEN, NOT_REQUIRED, "AR AU CF CU RF"),
    ("nored", "saunk"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF RF SU"),
    ("nored", "absent"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF RF UV"),
    ("nored", "unverified"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF RF UV"),
    ("nored", "conflict"): (BLOCK, FORBIDDEN, UNKNOWN_SA, "AR CF RF UV"),
    ("redunk", "cuunk"): (BLOCK, UNKNOWN_USE, NOT_REQUIRED, "AU CU RU"),
    ("redunk", "saunk"): (BLOCK, ALLOWED, UNKNOWN_SA, "RU SU"),
    ("redunk", "absent"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "RU UV"),
    ("redunk", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "RU UV"),
    ("redunk", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "RU UV"),
    ("cuunk", "saunk"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AU CU SU"),
    ("cuunk", "absent"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AU CU UV"),
    ("cuunk", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AU CU UV"),
    ("cuunk", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "AU CU UV"),
    ("saunk", "absent"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "SU UV"),
    ("saunk", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "SU UV"),
    ("saunk", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "SU UV"),
    ("absent", "unverified"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("absent", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
    ("unverified", "conflict"): (BLOCK, UNKNOWN_USE, UNKNOWN_SA, "UV"),
}
"""The expected verdict of each test license alone and of each unordered pair.

Each entry is the verdict, `commercial_use`, `share_alike`, and the reason
codes, by the short names of `CODES`.
"""

type Expected = tuple[str, str, str, frozenset[str]]


def _registry_document(
    facts: dict[str, tuple[str, str, str, str]], compatible: Iterable[Sequence[str]]
) -> dict[str, Any]:
    names = ("redistribution", "commercial_use", "share_alike", "attribution")
    return {
        "version": "1",
        "licenses": {
            license_id: dict(zip(names, states, strict=True))
            for license_id, states in facts.items()
        },
        "share_alike_compatible": [list(pair) for pair in compatible],
        "record_sets": {},
        "rules": {},
    }


TEST_REGISTRY = load_registry(
    _registry_document(
        {TEST_LICENSES[name]: states for name, states in TEST_FACTS.items()},
        [[TEST_LICENSES[a], TEST_LICENSES[b]] for a, b in TEST_COMPATIBLE],
    )
)


def _verdict(license_ids: Iterable[str], registry: Registry) -> LicenseVerdict:
    return compute_verdict(license_ids, registry, mode=Mode.REDISTRIBUTION)


def _outcome(verdict: LicenseVerdict) -> Expected:
    return (
        str(verdict.verdict),
        str(verdict.commercial_use),
        str(verdict.share_alike),
        frozenset(str(code) for code in verdict.reason_codes),
    )


def _entry(names: tuple[str, ...]) -> Expected:
    verdict, commercial_use, share_alike, codes = ORACLE[names]
    return (
        verdict,
        commercial_use,
        share_alike,
        frozenset(CODES[c] for c in codes.split()),
    )


def _join(entries: Iterable[Expected]) -> Expected:
    # The most restrictive member of each kind, and the union of the codes.
    # The empty join is the verdict of the empty set.
    verdicts, uses, shares = [OK], [ALLOWED], [NOT_REQUIRED]
    union: set[str] = set()
    for verdict, commercial_use, share_alike, codes in entries:
        verdicts.append(verdict)
        uses.append(commercial_use)
        shares.append(share_alike)
        union |= codes
    return (
        max(verdicts, key=VERDICT_ORDER.index),
        max(uses, key=COMMERCIAL_USE_ORDER.index),
        max(shares, key=SHARE_ALIKE_ORDER.index),
        frozenset(union),
    )


def _expected(names: tuple[str, ...]) -> Expected:
    # A set's verdict is the join of the table's entries for its pairs, or
    # its one entry when it holds one license.
    if len(names) == 1:
        return _entry(names)
    return _join(_entry(pair) for pair in itertools.combinations(names, 2))


def test_the_oracle_lists_every_license_and_every_pair() -> None:
    """14 licenses, at most the 16 for which every subset is checked."""
    names = list(TEST_LICENSES)
    assert len(names) == 14
    expected = [(name,) for name in names] + list(itertools.combinations(names, 2))
    assert list(ORACLE) == expected
    assert set(TEST_REGISTRY.licenses) == {TEST_LICENSES[name] for name in TEST_FACTS}


def test_every_entry_of_the_oracle_holds() -> None:
    """The verdict of each license alone and of each pair, in both orders."""
    for names in ORACLE:
        ids = [TEST_LICENSES[name] for name in names]
        assert _outcome(_verdict(ids, TEST_REGISTRY)) == _entry(names), names
        assert _outcome(_verdict(reversed(ids), TEST_REGISTRY)) == _entry(names), names


def test_the_oracle_decides_every_subset() -> None:
    """All 16,384 subsets of the test licenses agree with the table's join."""
    names = list(TEST_LICENSES)
    checked = 0
    for size in range(len(names) + 1):
        for subset in itertools.combinations(names, size):
            ids = [TEST_LICENSES[name] for name in subset]
            assert _outcome(_verdict(ids, TEST_REGISTRY)) == _expected(subset), subset
            checked += 1
    assert checked == 2 ** len(names)


POOL = [f"LicenseRef-test-p{index}" for index in range(6)]
OUTSIDE = ["LicenseRef-test-absent", UNVERIFIED, CONFLICT]
PERMISSIONS = st.sampled_from(["allowed", "unknown", "forbidden"])
OBLIGATIONS = st.sampled_from(["not_required", "unknown", "required"])
STATES = st.tuples(PERMISSIONS, PERMISSIONS, OBLIGATIONS, OBLIGATIONS)
LICENSE_LISTS = st.lists(st.sampled_from(POOL + OUTSIDE), max_size=10)


@st.composite
def registries(draw: st.DrawFn) -> Registry:
    """Draw a registry over part of `POOL`, with some compatible pairs.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The loaded registry.
    """
    described = draw(st.lists(st.sampled_from(POOL), unique=True))
    facts = {license_id: draw(STATES) for license_id in described}
    pairs = list(itertools.combinations(sorted(described), 2))
    chosen = draw(st.sets(st.sampled_from(pairs))) if pairs else set()
    return load_registry(_registry_document(facts, sorted(chosen)))


def _rank(verdict: LicenseVerdict) -> tuple[int, int, int]:
    return (
        VERDICT_ORDER.index(verdict.verdict),
        COMMERCIAL_USE_ORDER.index(verdict.commercial_use),
        SHARE_ALIKE_ORDER.index(verdict.share_alike),
    )


@given(registries(), LICENSE_LISTS, st.randoms(use_true_random=False))
def test_the_verdict_ignores_order(
    registry: Registry, licenses: list[str], random: Random
) -> None:
    """Permutation invariance: a set has no order."""
    shuffled = list(licenses)
    random.shuffle(shuffled)
    assert _verdict(shuffled, registry) == _verdict(licenses, registry)


@given(registries(), LICENSE_LISTS)
def test_the_verdict_ignores_repeats(registry: Registry, licenses: list[str]) -> None:
    """Idempotence: a license that occurs twice counts once."""
    once = _verdict(licenses, registry)
    assert _verdict(licenses + licenses, registry) == once
    assert _verdict(set(licenses), registry) == once


@given(registries(), LICENSE_LISTS, LICENSE_LISTS, LICENSE_LISTS)
def test_the_verdict_of_a_union_does_not_depend_on_grouping(
    registry: Registry, first: list[str], second: list[str], third: list[str]
) -> None:
    """Commutativity and associativity of the union it is a function of."""
    left = _verdict([*first, *second, *third], registry)
    assert _verdict([*third, *first, *second], registry) == left
    assert _verdict({*first} | ({*second} | {*third}), registry) == left


@given(registries(), LICENSE_LISTS, LICENSE_LISTS)
def test_adding_a_license_never_makes_the_verdict_more_permissive(
    registry: Registry, licenses: list[str], added: list[str]
) -> None:
    """Monotonicity: every code stays, and no member moves toward permission."""
    before = _verdict(licenses, registry)
    after = _verdict(licenses + added, registry)
    assert set(before.reason_codes) <= set(after.reason_codes)
    assert all(b <= a for b, a in zip(_rank(before), _rank(after), strict=True))


@given(registries(), LICENSE_LISTS)
def test_the_verdict_is_the_join_of_its_pairs(
    registry: Registry, licenses: list[str]
) -> None:
    """What makes the oracle table complete: pairs decide every set."""
    distinct = sorted(set(licenses))
    if len(distinct) < 2:
        return
    pairs = [
        _outcome(_verdict(pair, registry))
        for pair in itertools.combinations(distinct, 2)
    ]
    assert _outcome(_verdict(distinct, registry)) == _join(pairs)


@given(registries(), LICENSE_LISTS)
def test_an_unknown_never_reads_as_permission(
    registry: Registry, licenses: list[str]
) -> None:
    """An unverified license blocks, and leaves no member at its permissive end."""
    verdict = _verdict(licenses, registry)
    verified = [registry.licenses.get(lic) for lic in licenses if lic not in OUTSIDE]
    if any(lic in OUTSIDE for lic in licenses) or None in verified:
        assert verdict.verdict == "blocked"
        assert verdict.commercial_use != "allowed"
        assert verdict.share_alike != "not_required"
    if verdict.verdict != "blocked":
        assert all(
            facts is not None
            and facts.redistribution == "allowed"
            and facts.share_alike != "unknown"
            for facts in verified
        )


@given(registries(), st.sampled_from(POOL + OUTSIDE))
def test_the_export_gate_opens_only_for_redistribution_allowed(
    registry: Registry, license_id: str
) -> None:
    """Never for unknown, never for a license outside the registry."""
    facts = registry.licenses.get(license_id)
    expected = (
        license_id not in OUTSIDE
        and facts is not None
        and facts.redistribution == "allowed"
    )
    assert redistribution_allowed(registry, license_id) is expected
