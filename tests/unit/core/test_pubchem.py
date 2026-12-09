# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for what a `pubchem` selection reads, selects, and accounts for.

Covers the `pubchem` rules of "Options of the Built-in Sources" and the
accounting by part of "`select`" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0058.
"""

from typing import Any

import pytest
from exact_errors import raises_exactly, untyped

from provsnap._core.dates import Excluded, Outcome
from provsnap._core.errors import (
    DuplicateRecordIdError,
    InternalError,
    InvalidSelectionError,
    Origin,
    UpstreamError,
    exit_code,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.model import freeze_object
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    SourceRow,
    Upstream,
    account_pubchem,
    annotation_dsn,
    dsns_of_names,
    entry_headings,
    entry_selects,
    headings_read,
    select_annotations,
    served,
    source_of_name,
    variant,
)
from provsnap._core.selection import (
    CompoundsPart,
    HeadingEntry,
    PubchemSelect,
    WholeHeadings,
)
from provsnap._core.values import canonical_value, convert_source_value


def _entry(
    heading: str,
    sources: tuple[str, ...] | None = None,
    labels: tuple[str, ...] | None = None,
) -> HeadingEntry:
    # `sources` is a list of DSNs to include.
    return HeadingEntry(
        heading=heading,
        heading_type="Compound",
        sources=SourceFilter(exclude=None, include=sources),
        labels=labels,
    )


def _heading(heading: str, heading_type: str = "Compound") -> Heading:
    return Heading(heading=heading, heading_type=heading_type)


LISTED = [
    _heading("Function", "Gene"),
    _heading("LogP"),
    _heading("Solubility"),
    _heading("Solubility (Complete)"),
    _heading("Toxicity Summary"),
]
"""PubChem's list of headings, for these tests."""

KNOWN = frozenset((h.heading, h.heading_type) for h in LISTED)

TABLE = [
    SourceRow(dsn="DrugBank", name="DrugBank"),
    SourceRow(dsn="11933", name="HSDB"),
    SourceRow(dsn="811", name="HMDB"),
    SourceRow(dsn="101", name="Screening Center"),
    SourceRow(dsn="102", name="Screening Center"),
    SourceRow(dsn="Tox21", name="Tox21 Program"),
    SourceRow(dsn="824", name="Tox21"),
    SourceRow(dsn="9999", name=""),
]
"""PubChem's source table, for these tests: DSNs and display names."""

DSNS = dsns_of_names(TABLE)

UPSTREAM = Upstream(headings=tuple(LISTED), sources=tuple(TABLE))
"""What PubChem lists, for these tests."""


def _annotation(
    anid: int,
    heading: str,
    cids: tuple[str, ...],
    **members: object,
) -> Annotation:
    stated: dict[str, object] = {
        "anid": anid,
        "heading": heading,
        "cids": cids,
        "source_name": "DrugBank",
        "license": "CC0-1.0",
        "heading_type": "Compound",
        "hashed": {"text": "as served"},
        "license_keys": [{"dsn": "DrugBank", "license_url": None}],
    }
    stated.update(members)
    return Annotation.model_validate(stated)


def test_a_plain_heading_has_a_complete_variant() -> None:
    """One space and `(Complete)`; a variant has none of its own."""
    assert variant("Solubility") == "Solubility (Complete)"
    assert variant("Solubility (Complete)") is None
    assert variant("Solubility(Complete)") == "Solubility(Complete) (Complete)"


def test_an_entry_reads_its_variant_exactly_when_the_list_holds_it() -> None:
    """The list decides; a variant named directly is read alone."""
    assert entry_headings(_entry("Solubility"), KNOWN) == {
        ("Solubility", "Compound"),
        ("Solubility (Complete)", "Compound"),
    }
    assert entry_headings(_entry("LogP"), KNOWN) == {("LogP", "Compound")}
    assert entry_headings(_entry("Solubility (Complete)"), KNOWN) == {
        ("Solubility (Complete)", "Compound")
    }
    # A heading that the list does not hold is read by no entry.
    assert entry_headings(_entry("Solubility"), set()) == frozenset()
    assert entry_headings(_entry("Unlisted"), KNOWN) == frozenset()


def test_a_run_is_a_recipe_or_a_rebuild() -> None:
    """Any other kind of run is a defect of the caller, never a rebuild."""
    whole = WholeHeadings(entries=(_entry("Unlisted"),), linked_compounds=False)
    with raises_exactly(InternalError, "a run is recipe or rebuild, not 'Rebuild'"):
        headings_read(whole, None, LISTED, untyped("Rebuild"))


def test_a_rebuild_reads_the_list_of_its_own_run() -> None:
    """No entry is rejected; a vanished heading reads nothing, and the rest follow."""
    whole = WholeHeadings(
        entries=(_entry("Solubility"), _entry("Unlisted")), linked_compounds=False
    )
    named = CompoundsPart(all_headings=True, headings=())
    read = headings_read(whole, named, LISTED, "rebuild")
    assert read.value() == {
        "headings": [
            {"heading": "Solubility", "heading_type": "Compound"},
            {"heading": "Solubility (Complete)", "heading_type": "Compound"},
        ],
        "compounds": [
            {"heading": h.heading, "heading_type": h.heading_type} for h in LISTED[1:]
        ],
    }
    with raises_exactly(
        InvalidSelectionError,
        "PubChem lists no heading 'Unlisted' of the heading type Compound",
    ):
        headings_read(whole, named, LISTED, "recipe")
    annotations = [
        _annotation(1, "Unlisted", ("1",)),
        _annotation(2, "Solubility", ("1",)),
    ]
    chosen = select_annotations(whole, None, None, annotations, UPSTREAM)
    assert chosen.annotations == (("Solubility", "Compound", 2),)


@pytest.mark.parametrize(
    ("entry", "annotation", "selects"),
    [
        (_entry("Solubility"), _annotation(1, "Solubility", ("1",)), True),
        (_entry("Solubility"), _annotation(1, "Solubility (Complete)", ("1",)), True),
        (_entry("Solubility"), _annotation(1, "solubility", ("1",)), False),
        (
            _entry("Solubility"),
            _annotation(1, "Solubility", ("1",), heading_type="Gene"),
            False,
        ),
        (_entry("LogP", sources=("811",)), _annotation(1, "LogP", ("1",)), False),
        (_entry("LogP", sources=("DrugBank",)), _annotation(1, "LogP", ("1",)), True),
        (_entry("LogP", labels=("CC-BY-4.0",)), _annotation(1, "LogP", ("1",)), False),
        (
            _entry("LogP", sources=("DrugBank",), labels=("CC0-1.0",)),
            _annotation(1, "LogP", ("1",)),
            True,
        ),
        (
            _entry("Solubility", sources=("811",)),
            _annotation(1, "Solubility (Complete)", ("1",)),
            False,
        ),
    ],
)
def test_an_entry_selects_by_heading_type_and_restrictions(
    entry: HeadingEntry,
    annotation: Annotation,
    selects: bool,  # noqa: FBT001 - a test parameter
) -> None:
    """Restrictions intersect, bind the variant, and compare bytes."""
    assert entry_selects(entry, annotation, KNOWN, DSNS) is selects


def test_the_headings_that_each_part_reads() -> None:
    """Variants where listed; every listed `Compound` heading for all headings."""
    whole = WholeHeadings(
        entries=(_entry("LogP"), _entry("Solubility")), linked_compounds=False
    )
    named = CompoundsPart(all_headings=True, headings=())
    read = headings_read(whole, named, LISTED)
    assert read.value() == {
        "headings": [
            {"heading": "LogP", "heading_type": "Compound"},
            {"heading": "Solubility", "heading_type": "Compound"},
            {"heading": "Solubility (Complete)", "heading_type": "Compound"},
        ],
        "compounds": [
            {"heading": h.heading, "heading_type": h.heading_type} for h in LISTED[1:]
        ],
    }
    listed = CompoundsPart(
        all_headings=False,
        headings=(_entry("Solubility"), _entry("Solubility (Complete)")),
    )
    assert headings_read(None, listed, LISTED).value() == {
        "headings": None,
        "compounds": [
            {"heading": "Solubility", "heading_type": "Compound"},
            {"heading": "Solubility (Complete)", "heading_type": "Compound"},
        ],
    }
    assert headings_read(None, None, LISTED).value() == {
        "headings": None,
        "compounds": None,
    }


@pytest.mark.parametrize(
    "heading", ["Solubilty", "Function", "LogP (Complete)", "logp", "LogP "]
)
def test_a_heading_that_pubchem_does_not_list_stops_the_run(heading: str) -> None:
    """A misspelled heading never gives an empty selection in silence."""
    whole = WholeHeadings(entries=(_entry(heading),), linked_compounds=True)
    with raises_exactly(
        InvalidSelectionError,
        f"PubChem lists no heading {heading!r} of the heading type Compound",
    ):
        headings_read(whole, None, LISTED)
    named = CompoundsPart(all_headings=False, headings=(_entry(heading),))
    with raises_exactly(
        InvalidSelectionError,
        f"PubChem lists no heading {heading!r} of the heading type Compound",
    ):
        headings_read(None, named, LISTED)


ANNOTATIONS = [
    _annotation(11, "Solubility", ("2244",)),
    _annotation(12, "Solubility", ("2244", "5090"), source_name="HSDB"),
    _annotation(12, "Solubility (Complete)", ("2244", "5090"), source_name="HSDB"),
    _annotation(13, "LogP", ("702",)),
    _annotation(14, "Toxicity Summary", ("3672",)),
    _annotation(15, "Function", ("2244",), heading_type="Gene"),
    _annotation(16, "Unlisted", ("2244",)),
]


def test_the_whole_heading_part_takes_every_link_and_its_linked_compounds() -> None:
    """Every annotation of a heading, whatever it links, with every link."""
    whole = WholeHeadings(entries=(_entry("Solubility"),), linked_compounds=True)
    selected = select_annotations(whole, None, None, ANNOTATIONS, UPSTREAM)
    assert selected.annotations == (
        ("Solubility", "Compound", 11),
        ("Solubility", "Compound", 12),
        ("Solubility (Complete)", "Compound", 12),
    )
    assert selected.links[:3] == (
        ("Solubility", "Compound", 11, "2244"),
        ("Solubility", "Compound", 12, "2244"),
        ("Solubility", "Compound", 12, "5090"),
    )
    assert selected.linked_compounds == ("2244", "5090")
    off = WholeHeadings(entries=(_entry("Solubility"),), linked_compounds=False)
    assert (
        select_annotations(off, None, None, ANNOTATIONS, UPSTREAM).value()[
            "linked_compounds"
        ]
        is None
    )


def test_the_named_compound_part_takes_links_to_its_compounds_alone() -> None:
    """An annotation that only named compounds select links to them alone."""
    named = CompoundsPart(all_headings=False, headings=(_entry("Solubility"),))
    selected = select_annotations(None, named, ["5090"], ANNOTATIONS, UPSTREAM)
    assert selected.value() == {
        "annotations": [
            {"anid": 12, "heading": "Solubility", "heading_type": "Compound"},
            {
                "anid": 12,
                "heading": "Solubility (Complete)",
                "heading_type": "Compound",
            },
        ],
        "links": [
            {
                "anid": 12,
                "heading": "Solubility",
                "heading_type": "Compound",
                "cid": "5090",
            },
            {
                "anid": 12,
                "heading": "Solubility (Complete)",
                "heading_type": "Compound",
                "cid": "5090",
            },
        ],
        "linked_compounds": None,
    }


def test_all_headings_reads_every_listed_heading_of_the_type_compound() -> None:
    """Not a heading of another type, and not one that the list lacks."""
    named = CompoundsPart(all_headings=True, headings=())
    selected = select_annotations(None, named, ["2244", "3672"], ANNOTATIONS, UPSTREAM)
    assert [key[2] for key in selected.annotations] == [11, 12, 12, 14]
    assert select_annotations(None, named, [], ANNOTATIONS, UPSTREAM).annotations == ()
    assert select_annotations(None, named, None, ANNOTATIONS, UPSTREAM).links == ()


def test_a_heading_that_the_list_lacks_is_read_by_neither_part() -> None:
    """A heading that PubChem's list of the run lacks reads nothing.

    `all_headings` never reads it, and neither does a whole-heading entry that
    names it, whatever its source filter keeps. A run reads the heading list of
    its own run, so on a rebuild such a heading is drift ("Options of the
    Built-in Sources" in the lock specification).
    """
    whole = WholeHeadings(
        entries=(_entry("Dropped", sources=("811",)),), linked_compounds=False
    )
    named = CompoundsPart(all_headings=True, headings=())
    dropped = [_annotation(21, "Dropped", ("2244",))]
    selected = select_annotations(whole, named, ["2244"], dropped, UPSTREAM)
    assert selected.annotations == ()
    assert selected.links == ()
    hmdb = [_annotation(21, "Dropped", ("2244", "702"), source_name="HMDB")]
    selected = select_annotations(whole, named, ["2244"], hmdb, UPSTREAM)
    assert selected.annotations == ()
    assert selected.links == ()


def test_the_union_of_two_parts_holds_one_record_with_every_link() -> None:
    """The whole-heading part's links win; the record is not repeated."""
    whole = WholeHeadings(entries=(_entry("Solubility"),), linked_compounds=False)
    named = CompoundsPart(all_headings=True, headings=())
    twice = [*ANNOTATIONS, ANNOTATIONS[1]]
    selected = select_annotations(whole, named, ["2244", "702"], twice, UPSTREAM)
    assert selected.annotations.count(("Solubility", "Compound", 12)) == 1
    assert ("Solubility", "Compound", 12, "5090") in selected.links
    assert ("LogP", "Compound", 13, "702") in selected.links


NO_FILTER = SourceFilter(exclude=None, include=None)


def _request(**members: Any) -> PubchemRequest:  # noqa: ANN401 - any member
    stated: dict[str, Any] = {
        "ids": None,
        "linked": None,
        "assays": None,
        "sources": NO_FILTER,
    }
    stated.update(members)
    return PubchemRequest(**stated)


def test_each_part_accounts_for_its_own_ids() -> None:
    """One compound answer serves the named and the linked lists alike."""
    answers = {"1": "returned", "2": "removed", "3": "omitted", "4": "not_found"}
    accounting = account_pubchem(
        _request(ids=("1", "2"), linked=("4", "3", "2", "1", "1"), assays=("9",)),
        answers,
        None,
        {"9": AssayAnswer(status="returned", dsn="NCGC", version=2, revision=1)},
    )
    assert accounting.value() == {
        "select": {
            "selected": ["1"],
            "missing": [{"id": "2", "reason": "removed"}],
            "excluded": None,
        },
        "headings": {
            "selected": ["1"],
            "missing": [
                {"id": "2", "reason": "removed"},
                {"id": "3", "reason": "not_found"},
                {"id": "4", "reason": "not_found"},
            ],
        },
        "assays": {
            "entries": [{"aid": "9", "version": 2, "revision": 1}],
            "missing": [],
        },
    }


def test_a_window_tests_the_named_compounds() -> None:
    """Their outcomes give `outside_window` and the counts."""
    accounting = account_pubchem(
        _request(ids=("1", "2")),
        {"1": "returned", "2": "returned"},
        {"1": Outcome.PASS, "2": Outcome.UNDATED},
        {},
    )
    assert accounting.select is not None
    assert accounting.select.excluded == Excluded(imprecise=0, undated=1)
    assert accounting.value()["headings"] is None
    with raises_exactly(InternalError, "a window never stands beside linked compounds"):
        account_pubchem(_request(ids=("1",), linked=("1",)), {"1": "returned"}, {}, {})


def test_a_source_filter_drops_whole_assays() -> None:
    """A returned assay that does not pass is `excluded_source`."""
    answers = {
        "1": AssayAnswer(status="returned", dsn="ChEMBL", version=1, revision=None),
        "2": AssayAnswer(status="returned", dsn="NCGC", version=3, revision=2),
        "3": AssayAnswer(status="removed"),
        "4": AssayAnswer(status="omitted"),
    }
    accounting = account_pubchem(
        _request(
            assays=("4", "3", "2", "1"),
            sources=SourceFilter(exclude=("ChEMBL",), include=None),
        ),
        {},
        None,
        answers,
    )
    assert accounting.assays is not None
    assert [entry.aid for entry in accounting.assays.entries] == ["2"]
    assert [(m.id, m.reason) for m in accounting.assays.missing] == [
        ("1", "excluded_source"),
        ("3", "removed"),
        ("4", "not_found"),
    ]


@pytest.mark.parametrize(
    ("compounds", "assays", "message"),
    [
        ({}, {}, "7: None is not what upstream can answer here"),
        ({"7": "after_pin"}, {}, "7: 'after_pin' is not what upstream can answer here"),
        ({"7": "returned"}, {}, "8: upstream gave no answer about this assay"),
    ],
)
def test_every_linked_compound_and_assay_needs_an_answer(
    compounds: dict[str, str], assays: dict[str, AssayAnswer], message: str
) -> None:
    """A missing or impossible answer is a defect in the caller."""
    with raises_exactly(InternalError, message):
        account_pubchem(_request(linked=("7",), assays=("8",)), compounds, None, assays)


@pytest.mark.parametrize(
    ("version", "revision"),
    [(1, None), (None, 1), (1, 0), (0, 1), (2**53, 1), (1, 2**60)],
)
def test_an_assay_served_without_a_revision_cannot_be_pinned(
    version: int | None, revision: int | None
) -> None:
    """That is an upstream failure, and no lock is written."""
    answer = AssayAnswer(
        status="returned", dsn="NCGC", version=version, revision=revision
    )
    with raises_exactly(
        UpstreamError,
        "PubChem served the assay 8 without a version and a revision from 1 to"
        " 2^53 - 1, so it cannot be pinned",
    ):
        account_pubchem(_request(assays=("8",)), {}, None, {"8": answer})
    largest = answer.model_copy(update={"version": 2**53 - 1, "revision": 1})
    accounting = account_pubchem(_request(assays=("8",)), {}, None, {"8": largest})
    assert accounting.assays is not None
    assert accounting.assays.entries[0].version == 2**53 - 1


ANNOTATION: dict[str, Any] = {
    "anid": 1,
    "heading": "LogP",
    "heading_type": "Compound",
    "source_name": "DrugBank",
    "license": "CC0-1.0",
    "cids": ["42"],
    "hashed": {"text": "as served"},
    "license_keys": [{"dsn": "DrugBank", "license_url": None}],
}
"""An annotation as PubChem serves it, as it fits the model."""

MODELS: dict[str, type[Annotation | Heading | AssayAnswer]] = {
    "annotation": Annotation,
    "heading": Heading,
    "assay": AssayAnswer,
}
"""The models of values that PubChem serves, by what a message calls them."""


@pytest.mark.parametrize(
    ("what", "value", "message"),
    [
        (
            "annotation",
            {
                "anid": 1,
                "heading": "LogP",
                "heading_type": "Compound",
                "source_name": "DrugBank",
                "license": "CC0-1.0",
                "cids": ["0042"],
                "hashed": {},
                "license_keys": [],
            },
            "annotation.cids[0]: String should match pattern '^[1-9][0-9]{0,15}$'",
        ),
        (
            "annotation",
            {
                "anid": 1,
                "heading": "LogP",
                "heading_type": "Compound",
                "source_name": "DrugBank",
                "license": "CC0-1.0",
                "cids": ["9007199254740992"],
                "hashed": {},
                "license_keys": [],
            },
            "annotation.cids[0]: the compound ID 9007199254740992 is above 2^53 - 1",
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": ["as served"]},
            "annotation.hashed: expected a JSON object, not list",
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": {"score": float("nan")}},
            "annotation.hashed: nan is not a finite float64",
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": {"unit": {"name": "1"}}},
            (
                "annotation.hashed: unit: a hashed value is null, a scalar, or a list"
                " of scalars with no null, as the mapping gives it"
            ),
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": {"taxa": [9606, None]}},
            (
                "annotation.hashed: taxa: a hashed value is null, a scalar, or a list"
                " of scalars with no null, as the mapping gives it"
            ),
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": {"taxa": [None]}},
            (
                "annotation.hashed: taxa: a hashed value is null, a scalar, or a list"
                " of scalars with no null, as the mapping gives it"
            ),
        ),
        (
            "annotation",
            {**ANNOTATION, "hashed": {"taxa": [[9606]]}},
            (
                "annotation.hashed: taxa: a hashed value is null, a scalar, or a list"
                " of scalars with no null, as the mapping gives it"
            ),
        ),
        (
            "annotation",
            {**ANNOTATION, "license_keys": [{"dsn": 7}]},
            (
                "annotation.license_keys[0]: dsn: a license key holds a string or"
                " null in each column"
            ),
        ),
        (
            "annotation",
            {**ANNOTATION, "license_keys": ["DrugBank"]},
            "annotation.license_keys[0]: expected a JSON object, not str",
        ),
        (
            "heading",
            {"heading": "", "heading_type": "Compound"},
            "heading.heading: String should have at least 1 character",
        ),
        (
            "assay",
            {"status": "returned", "dsn": "NCGC", "version": "2"},
            "assay.version: Input should be a valid integer",
        ),
        (
            "assay",
            {"status": "returned", "version": 1, "revision": 1, "row": 3},
            "assay.row: Extra inputs are not permitted",
        ),
    ],
)
def test_a_served_value_that_does_not_fit_is_an_upstream_failure(
    what: str, value: dict[str, Any], message: str
) -> None:
    """Exit code 6, never a raw validation error or a fault of the recipe."""
    model = MODELS[what]
    with raises_exactly(
        UpstreamError, f"PubChem served a value that provsnap cannot use: {message}"
    ):
        served(model, value, what)
    if what == "annotation":
        good = ANNOTATION
        annotation = served(Annotation, good, what)
        assert annotation.cids == ("42",)
        assert served(Annotation, annotation.model_dump(), what) == annotation


def test_copies_of_one_annotation_that_disagree_are_two_records() -> None:
    """They have one `_id`, and the fault lies upstream."""
    first = _annotation(7, "LogP", ("1",))
    other = _annotation(7, "LogP", ("2",), source_name="HMDB")
    whole = WholeHeadings(
        entries=(_entry("LogP", ("DrugBank",)),), linked_compounds=False
    )
    with raises_exactly(
        DuplicateRecordIdError, "two copies of the annotation 7 under 'LogP' disagree"
    ):
        select_annotations(whole, None, None, [first, other], UPSTREAM)
    with pytest.raises(DuplicateRecordIdError) as caught:
        select_annotations(whole, None, None, [first, other], UPSTREAM)
    assert exit_code(caught.value, Origin.UPSTREAM) == 6
    unread = [
        _annotation(7, "Unlisted", ("1",)),
        other.model_copy(update={"heading": "Unlisted"}),
    ]
    assert select_annotations(whole, None, None, unread, UPSTREAM).annotations == ()


@pytest.mark.parametrize(
    "members",
    [
        {"hashed": {"text": "log Kow = 1.91"}},
        {"hashed": {"text": "as served", "unit": None}},
        {"hashed": {"value": 1}, "license": "CC0-1.0"},
        {"license_keys": [{"dsn": "DrugBank", "license_url": "https://x.org"}]},
        {"license_keys": [{"dsn": "DrugBank ", "license_url": None}]},
        {"license_keys": [{"dsn": "DrugBank"}]},
        {"license_keys": []},
        {"source_name": "HMDB"},
    ],
)
def test_copies_that_disagree_in_one_value_or_key_are_two_records(
    members: dict[str, object],
) -> None:
    """Every hashed value and every license key counts, compared as it stands."""
    first = _annotation(12, "LogP", ("1",), hashed={"value": True})
    if "hashed" not in members:
        members = {"hashed": {"value": True}, **members}
    other = _annotation(12, "LogP", ("2",), **members)
    named = CompoundsPart(all_headings=True, headings=())
    with raises_exactly(
        DuplicateRecordIdError, "two copies of the annotation 12 under 'LogP' disagree"
    ):
        select_annotations(None, named, ["1", "2"], [first, other], UPSTREAM)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"score": 1}, {"score": 1.0}),
        ({"score": 0.0}, {"score": -0.0}),
        ({"score": [1, 2.0]}, {"score": [1.0, 2]}),
        ({"a": "x", "b": None}, {"b": None, "a": "x"}),
    ],
)
def test_hashed_values_with_one_canonical_json_agree(
    first: dict[str, object], second: dict[str, object]
) -> None:
    """Every JSON number is a binary64 value, so `1` and `1.0` are one value."""
    named = CompoundsPart(all_headings=True, headings=())
    copies = [
        _annotation(12, "LogP", ("1",), hashed=first),
        _annotation(12, "LogP", ("2",), hashed=second),
    ]
    selected = select_annotations(None, named, ["1", "2"], copies, UPSTREAM)
    assert selected.annotations == (("LogP", "Compound", 12),)
    assert len(selected.links) == 2


def test_hashed_values_are_compared_as_the_mapping_gives_them() -> None:
    """Source text of a `float64` column is mapped first, so `1.20` is `1.2`."""
    source = convert_source_value("float64", "1.20")
    mapped = canonical_value("float64", source, nullable=True)
    assert mapped == 1.2
    named = CompoundsPart(all_headings=True, headings=())
    copies = [
        _annotation(12, "LogP", ("1",), hashed={"value": mapped}),
        _annotation(12, "LogP", ("2",), hashed={"value": 1.2}),
    ]
    selected = select_annotations(None, named, ["1", "2"], copies, UPSTREAM)
    assert selected.annotations == (("LogP", "Compound", 12),)
    # As upstream spells it, the text is no value of the column, and the
    # copies would disagree.
    unmapped = copies[0].model_copy(update={"hashed": freeze_object({"value": "1.20"})})
    with raises_exactly(
        DuplicateRecordIdError, "two copies of the annotation 12 under 'LogP' disagree"
    ):
        select_annotations(None, named, ["1", "2"], [unmapped, copies[1]], UPSTREAM)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"score": True}, {"score": 1}),
        ({"score": 1}, {"score": "1"}),
        ({"score": None}, {}),
        ({"score": [1, 2]}, {"score": [2, 1]}),
    ],
)
def test_hashed_values_whose_canonical_json_differs_disagree(
    first: dict[str, object], second: dict[str, object]
) -> None:
    """A boolean is no number, and a missing member is not a null one."""
    named = CompoundsPart(all_headings=True, headings=())
    copies = [
        _annotation(12, "LogP", ("1",), hashed=first),
        _annotation(12, "LogP", ("2",), hashed=second),
    ]
    with raises_exactly(
        DuplicateRecordIdError, "two copies of the annotation 12 under 'LogP' disagree"
    ):
        select_annotations(None, named, ["1", "2"], copies, UPSTREAM)


def test_copies_that_agree_need_not_agree_in_their_license() -> None:
    """The keys are compared, in any order, and not what a registry derives."""
    keys = [
        {"dsn": "11933", "license_url": None},
        {"dsn": "11933", "license_url": "https://example.org/terms"},
    ]
    first = _annotation(12, "LogP", ("1",), license_keys=keys)
    second = _annotation(
        12, "LogP", ("2",), license_keys=[*reversed(keys), keys[0]], license="CC-BY-4.0"
    )
    named = CompoundsPart(all_headings=True, headings=())
    selected = select_annotations(None, named, ["1", "2"], [first, second], UPSTREAM)
    assert selected.links == (
        ("LogP", "Compound", 12, "1"),
        ("LogP", "Compound", 12, "2"),
    )


def test_copies_of_one_annotation_that_agree_are_one_with_every_link() -> None:
    """Each named compound's record serves the annotation with its own link."""
    first = _annotation(7, "LogP", ("1",))
    second = _annotation(7, "LogP", ("2",))
    named = CompoundsPart(all_headings=False, headings=(_entry("LogP"),))
    selected = select_annotations(None, named, ["1", "2"], [first, second], UPSTREAM)
    assert selected.annotations == (("LogP", "Compound", 7),)
    assert selected.links == (
        ("LogP", "Compound", 7, "1"),
        ("LogP", "Compound", 7, "2"),
    )
    # A copy that links no selected named compound is not read by that part.
    third = _annotation(7, "LogP", ("3",), license="CC-BY-4.0")
    selected = select_annotations(None, named, ["1"], [first, third], UPSTREAM)
    assert selected.links == (("LogP", "Compound", 7, "1"),)


def test_a_name_that_a_recipe_gives_resolves_to_one_dsn() -> None:
    """By the DSN or the display name, and never to two sources."""
    assert source_of_name("DrugBank", TABLE) == "DrugBank"
    assert source_of_name("HSDB", TABLE) == "11933"
    assert source_of_name("11933", TABLE) == "11933"
    with raises_exactly(
        InvalidSelectionError, "PubChem's source table holds no source 'drugbank'"
    ):
        source_of_name("drugbank", TABLE)
    for name in ("Screening Center", "Tox21"):
        with raises_exactly(
            InvalidSelectionError,
            f"PubChem's source table gives the name {name!r} to two sources",
        ):
            source_of_name(name, TABLE)


def test_an_empty_display_name_names_no_source() -> None:
    """Its row is found by its DSN alone, and an annotation with it has none."""
    assert source_of_name("9999", TABLE) == "9999"
    with raises_exactly(
        InvalidSelectionError, "PubChem's source table holds no source ''"
    ):
        source_of_name("", TABLE)
    assert "" not in DSNS
    assert annotation_dsn("", DSNS) is None


def test_an_annotation_whose_name_is_of_no_single_source_has_no_value() -> None:
    """It passes a filter that excludes, and fails one that includes."""
    assert annotation_dsn("HSDB", DSNS) == "11933"
    assert annotation_dsn("Screening Center", DSNS) is None
    assert annotation_dsn("Unlisted", DSNS) is None
    whole = WholeHeadings(
        entries=(
            HeadingEntry(
                heading="LogP",
                heading_type="Compound",
                sources=SourceFilter(exclude=("DrugBank",), include=None),
                labels=None,
            ),
            _entry("Solubility", ("11933",)),
        ),
        linked_compounds=False,
    )
    annotations = [
        _annotation(1, "LogP", ("1",), source_name="Unlisted"),
        _annotation(2, "LogP", ("1",), source_name="Screening Center"),
        _annotation(3, "LogP", ("1",)),
        _annotation(4, "Solubility", ("1",), source_name="Unlisted"),
        _annotation(5, "Solubility", ("1",), source_name="HSDB"),
    ]
    selected = select_annotations(whole, None, None, annotations, UPSTREAM)
    assert [key[2] for key in selected.annotations] == [1, 2, 5]


def test_the_accounting_fills_a_selection_that_the_reader_accepts() -> None:
    """No conversion stands between the accounting and the lock's model."""
    accounting = account_pubchem(
        _request(ids=("2244",), linked=("2244", "702")),
        {"2244": "not_found", "702": "returned"},
        None,
        {},
    )
    value = accounting.value()
    select: Any = value["select"]
    headings: Any = value["headings"]
    model = PubchemSelect.model_validate(
        {
            "ids": ["2244"],
            "missing": select["missing"],
            "record_sets": ["annotation_compound_links", "annotations", "compounds"],
            "window": None,
            "options": {
                "assays": None,
                "compounds": {"all_headings": False, "headings": []},
                "headings": {
                    "entries": [
                        {
                            "heading": "LogP",
                            "heading_type": "Compound",
                            "sources": {"exclude": None, "include": None},
                            "labels": None,
                        }
                    ],
                    "linked_compounds": True,
                    "missing": headings["missing"],
                },
                "registry": None,
            },
        }
    )
    assert model.options.headings is not None
    assert model.options.headings.missing[0].reason == "not_found"
