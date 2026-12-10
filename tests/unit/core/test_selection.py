# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for sources, pins, and selections.

Covers "Sources and Pins", "`select`", "The Window", and
"Options of the Built-in Sources" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0024, ADR 0025, and ADR 0058.
"""

import copy
from typing import Any

import pytest
from exact_errors import raises_exactly
from pydantic import TypeAdapter, ValidationError

from provsnap._core.dates import Outcome
from provsnap._core.errors import InternalError
from provsnap._core.model import validation_message
from provsnap._core.selection import (
    BIOACTIVITY_RECORD_SETS,
    PART_NAMES,
    ChemblSource,
    CompoundsPart,
    HeadingEntry,
    Missing,
    OtherSource,
    Pin,
    PubchemSource,
    RcsbSource,
    Source,
    account_selection,
    feeding_problem,
    pubchem_feeds,
)

SOURCE: TypeAdapter[Any] = TypeAdapter(Source)

COLUMN = {"name": "k", "type": "int", "nullable": False, "hashed": True, "role": None}

BASES: dict[str, dict[str, Any]] = {
    "rcsb": {
        "id": "rcsb",
        "pin": {"kind": "as_of", "as_of": "2026-11-25", "release": "2026_47"},
        "select": {
            "ids": ["pdb_00001abc", "pdb_00002def"],
            "missing": [{"id": "pdb_00002def", "reason": "outside_window"}],
            "record_sets": ["entries", "files"],
            "window": {
                "role": "date.public",
                "since": "2019-01-01",
                "before": "2021-10-01",
                "closed": True,
                "excluded": {"imprecise": 0, "undated": 1},
            },
            "options": {
                "files": ["mmcif"],
                "return_type": "entry",
                "results_content_type": ["experimental"],
                "sources": {"exclude": None, "include": None},
                "filters": None,
                "similarity": None,
                "query": None,
            },
        },
    },
    "pubchem": {
        "id": "pubchem",
        "pin": {"kind": "rolling", "as_of": None, "release": None},
        "select": {
            "ids": ["10", "2"],
            "missing": [{"id": "2", "reason": "not_found"}],
            "record_sets": [
                "annotation_compound_links",
                "annotations",
                "bioactivities",
                "compounds",
            ],
            "window": None,
            "options": {
                "assays": {
                    "entries": [{"aid": "1000", "version": 1, "revision": 2}],
                    "sources": {"exclude": ["ChEMBL"], "include": None},
                    "missing": [{"id": "66438", "reason": "excluded_source"}],
                },
                "compounds": {
                    "all_headings": False,
                    "headings": [
                        {
                            "heading": "LogP",
                            "heading_type": "Compound",
                            "sources": {"exclude": None, "include": None},
                            "labels": None,
                        }
                    ],
                },
                "headings": {
                    "entries": [
                        {
                            "heading": "Melting Point",
                            "heading_type": "Compound",
                            "sources": {"exclude": None, "include": ["DrugBank"]},
                            "labels": ["CC0-1.0"],
                        }
                    ],
                    "linked_compounds": True,
                    "missing": [
                        {"id": "2", "reason": "not_found"},
                        {"id": "7", "reason": "removed"},
                    ],
                },
                "registry": {"version": "2026.11.0", "sha256": "sha256:" + "0" * 64},
            },
        },
    },
    "chembl": {
        "id": "chembl",
        "pin": {"kind": "release", "as_of": None, "release": "37"},
        "select": {
            "ids": None,
            "missing": [],
            "record_sets": ["a", "b"],
            "window": {
                "role": "date.public",
                "since": None,
                "before": "2021-10-01",
                "closed": None,
                "excluded": {"imprecise": 1, "undated": 1},
            },
            "options": {
                "queries": [
                    {
                        "name": name,
                        "sql": "SELECT 1",
                        "id_prefix": "chembl.x",
                        "key": ["k"],
                        "public_year": None,
                        "source_column": None,
                        "sources": {"exclude": None, "include": None},
                        "columns": [COLUMN],
                    }
                    for name in ("a", "b")
                ]
            },
        },
    },
    "uniprot": {
        "id": "uniprot",
        "pin": {"kind": "release", "as_of": None, "release": "2026_04"},
        "select": {
            "ids": ["P00533"],
            "missing": [],
            "record_sets": ["proteins"],
            "window": None,
            "options": {"fields": ["accession"], "reviewed_only": True},
        },
    },
}
"""A valid source of each model."""

MODELS = {
    "rcsb": RcsbSource,
    "pubchem": PubchemSource,
    "chembl": ChemblSource,
    "uniprot": OtherSource,
}


OPTIONS = ("select", "options")
"""The path of a selection's `options`."""


def _source(name: str, *changes: tuple[tuple[str | int, ...], object]) -> Any:  # noqa: ANN401 - a JSON value
    value: Any = copy.deepcopy(BASES[name])
    for path, new in changes:
        target = value
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = new
    return value


def _message(value: object) -> str:
    with pytest.raises(ValidationError) as caught:
        SOURCE.validate_python(value)
    return validation_message(caught.value, "source")


@pytest.mark.parametrize("name", list(BASES))
def test_each_source_id_chooses_its_model(name: str) -> None:
    """The three built-in sources have models of their own; others share one."""
    assert type(SOURCE.validate_python(BASES[name])) is MODELS[name]


def test_a_built_model_is_chosen_by_its_own_id() -> None:
    """A model instance goes back through the union to the same model."""
    source = SOURCE.validate_python(BASES["rcsb"])
    assert SOURCE.validate_python(source) is source


def test_a_built_in_id_never_takes_the_other_model() -> None:
    """An `OtherSource` built directly cannot carry a built-in ID."""
    with pytest.raises(ValidationError) as caught:
        OtherSource.model_validate({**BASES["uniprot"], "id": "rcsb"})
    assert validation_message(caught.value, "source") == (
        "source: rcsb is a built-in source and has a model of its own"
    )


@pytest.mark.parametrize(
    ("kind", "as_of", "release", "message"),
    [
        ("as_of", "2026-11-25", "2026_47", None),
        ("release", None, "37", None),
        ("rolling", None, None, None),
        (
            "as_of",
            None,
            "2026_47",
            "as_of is a date exactly when the pin kind is as_of",
        ),
        (
            "release",
            "2026-11-25",
            "37",
            "as_of is a date exactly when the pin kind is as_of",
        ),
        (
            "rolling",
            "2026-11-25",
            None,
            "as_of is a date exactly when the pin kind is as_of",
        ),
        (
            "as_of",
            "2026-11-25",
            None,
            "release is null exactly when the pin kind is rolling",
        ),
        ("release", None, None, "release is null exactly when the pin kind is rolling"),
        ("rolling", None, "37", "release is null exactly when the pin kind is rolling"),
    ],
)
def test_a_pin_has_the_members_of_its_kind(
    kind: str, as_of: str | None, release: str | None, message: str | None
) -> None:
    """`as_of` for an as-of pin only; `release` for all but a rolling one."""
    value = {"kind": kind, "as_of": as_of, "release": release}
    if message is None:
        assert Pin.model_validate(value).kind == kind
    else:
        with pytest.raises(ValidationError) as caught:
            Pin.model_validate(value)
        assert validation_message(caught.value, "pin") == f"pin: {message}"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"kind": "latest"},
            "kind: Input should be 'as_of', 'release' or 'rolling'",
        ),
        (
            {"release": "2026/47"},
            "release: String should match pattern '^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$'",
        ),
        (
            {"as_of": "2026-11-31"},
            "as_of: 2026-11-31 names no day from 0001-01-01 to 9999-12-31",
        ),
    ],
)
def test_a_pin_has_its_values(changes: dict[str, object], message: str) -> None:
    """The kind is one of three, the release a release ID, the date a real day."""
    value = {"kind": "as_of", "as_of": "2026-11-25", "release": "2026_47", **changes}
    with pytest.raises(ValidationError) as caught:
        Pin.model_validate(value)
    assert validation_message(caught.value, "pin") == message


@pytest.mark.parametrize(
    ("name", "changes", "message"),
    [
        (
            "rcsb",
            [(("select", "missing"), [{"id": "pdb_00009zzz", "reason": "removed"}])],
            "select: missing: pdb_00009zzz is not in ids",
        ),
        (
            "pubchem",
            [(("select", "missing", 0, "reason"), "outside_window")],
            "select: missing: outside_window needs an ID list and a window",
        ),
        (
            "chembl",
            [(("select", "missing"), [{"id": "x", "reason": "outside_window"}])],
            "select: missing: outside_window needs an ID list and a window",
        ),
        (
            "rcsb",
            [(("select", "window", "excluded", "imprecise"), 1)],
            (
                "select: missing: the window excludes 2 imprecise or undated IDs,"
                " and 1 are listed as outside_window"
            ),
        ),
        (
            "uniprot",
            [(("select", "missing"), [{"id": "Q1", "reason": "removed"}])],
            "select: missing: Q1 is not in ids",
        ),
        (
            "rcsb",
            [(("select", "missing", 0, "reason"), "gone")],
            (
                "select.missing[0].reason: Input should be 'removed', 'not_found',"
                " 'after_pin' or 'outside_window'"
            ),
        ),
    ],
)
def test_the_accounting_holds(
    name: str, changes: list[tuple[tuple[str | int, ...], object]], message: str
) -> None:
    """Missing IDs were requested; outside_window needs IDs and a window."""
    assert _message(_source(name, *changes)) == message


def test_more_outside_window_than_excluded_is_allowed() -> None:
    """An ID dated wholly outside the window is listed but not counted."""
    value = _source("rcsb", (("select", "window", "excluded", "undated"), 0))
    assert type(SOURCE.validate_python(value)) is RcsbSource


def test_with_no_id_list_missing_holds_discovered_ids() -> None:
    """A selection that discovers its units may list any of them as missing."""
    value = _source(
        "rcsb",
        (("select", "ids"), None),
        (("select", "missing"), [{"id": "pdb_00009zzz", "reason": "removed"}]),
        (("select", "window", "excluded"), {"imprecise": 3, "undated": 4}),
    )
    assert SOURCE.validate_python(value).select.ids is None


@pytest.mark.parametrize(
    ("name", "changes", "message"),
    [
        (
            "rcsb",
            [(("select", "ids"), ["pdb_00001abc", "1ABC"])],
            (
                "select.ids[1]: String should match pattern"
                " '^(pdb_[0-9a-z]{8}|(AF|MA)_[0-9A-Z_-]{4,64})$'"
            ),
        ),
        (
            "rcsb",
            [(("select", "missing", 0, "id"), "PDB_00002DEF")],
            (
                "select.missing[0].id: String should match pattern"
                " '^(pdb_[0-9a-z]{8}|(AF|MA)_[0-9A-Z_-]{4,64})$'"
            ),
        ),
        (
            "rcsb",
            [(("select", "record_sets"), ["chains", "entries"])],
            (
                "select.record_sets[0]: Input should be 'assemblies',"
                " 'binding_affinities', 'citations', 'entries', 'files',"
                " 'ligands', 'nonpolymer_instances', 'polymer_entities' or"
                " 'polymer_instances'"
            ),
        ),
        (
            "rcsb",
            [(("select", "options", "files"), ["pdb"])],
            (
                "select.options.files[0]: Input should be 'assembly_mmcif',"
                " 'bcif', 'ccd_cif', 'mmcif', 'sf_cif', 'validation_cif' or"
                " 'validation_xml'"
            ),
        ),
        (
            "rcsb",
            [(("select", "options", "files"), ["mmcif", "bcif"])],
            (
                "select.options.files: the array is not sorted in byte order, or"
                " has a repeat"
            ),
        ),
        (
            "rcsb",
            [(("select", "options", "files"), [])],
            ("select: options.files is not empty exactly when files is requested"),
        ),
        (
            "rcsb",
            [(("select", "record_sets"), ["entries"])],
            ("select: options.files is not empty exactly when files is requested"),
        ),
        (
            "rcsb",
            [
                (
                    ("select", "options"),
                    {
                        "files": ["mmcif"],
                        "return_type": "entry",
                        "results_content_type": ["experimental"],
                        "sources": {"exclude": None, "include": None},
                        "filters": None,
                        "similarity": None,
                        "query": None,
                        "kinds": [],
                    },
                )
            ],
            "select.options.kinds: Extra inputs are not permitted",
        ),
        (
            "rcsb",
            [(("select", "ids"), ["AF_AFP00533F1", "pdb_00002def"])],
            (
                "select: Computed Structure Model IDs require computational in"
                " options.results_content_type"
            ),
        ),
        (
            "rcsb",
            [(("select", "options", "filters"), {})],
            "select.options: filters must not be empty when stated",
        ),
        (
            "rcsb",
            [
                (("select", "options", "filters"), {"has_ligand": True}),
                (("select", "options", "query"), '{"type":"terminal"}'),
            ],
            "select.options: query is mutually exclusive with filters and similarity",
        ),
        (
            "rcsb",
            [
                (
                    ("select", "options", "similarity"),
                    [{"kind": "bogus", "value": "MKT"}],
                )
            ],
            (
                "select.options: each similarity clause must have kind in"
                " chemical, sequence, structure"
            ),
        ),
        (
            "rcsb",
            [
                (
                    ("select", "options", "similarity"),
                    [
                        {"kind": "sequence", "value": "MKT"},
                        {"kind": "chemical", "value": "CCO"},
                    ],
                )
            ],
            (
                "select.options: similarity clauses must be strictly sorted by"
                " canonical JSON with no duplicates"
            ),
        ),
        (
            "pubchem",
            [(("select", "ids"), [])],
            "select.ids: the array needs at least 1 element(s), and has 0",
        ),
        (
            "pubchem",
            [(("select", "ids"), ["010", "2"])],
            "select.ids[0]: String should match pattern '^[1-9][0-9]{0,15}$'",
        ),
        (
            "pubchem",
            [(("select", "ids"), ["10", "9007199254740992"])],
            "select.ids[1]: the compound ID 9007199254740992 is above 2^53 - 1",
        ),
        (
            "pubchem",
            [(("select", "missing", 0, "id"), "02")],
            ("select.missing[0].id: String should match pattern '^[1-9][0-9]{0,15}$'"),
        ),
        (
            "pubchem",
            [(("select", "record_sets"), ["compounds", "properties"])],
            (
                "select.record_sets[1]: Input should be 'annotation_compound_links',"
                " 'annotations', 'bioactivities', 'bioactivity_compound_links',"
                " 'bioactivity_summaries', 'bioactivity_target_links' or 'compounds'"
            ),
        ),
        (
            "chembl",
            [(("select", "ids"), ["x"])],
            "select.ids: Input should be None",
        ),
        (
            "chembl",
            [(("select", "record_sets"), ["a"])],
            "select: record_sets is not the list of the query names",
        ),
        (
            "chembl",
            [(("select", "record_sets"), ["a", "c"])],
            "select: record_sets is not the list of the query names",
        ),
        (
            "chembl",
            [(("select", "options", "queries", 0, "name"), "c")],
            (
                "select.options.queries: the array is not sorted by name, or has"
                " a repeat"
            ),
        ),
        (
            "chembl",
            [(("select", "record_sets"), [])],
            ("select.record_sets: the array needs at least 1 element(s), and has 0"),
        ),
        (
            "uniprot",
            [(("select", "options", "fields"), ["sequence", "accession"])],
            (
                "select.options: options.fields: the array is not sorted in byte"
                " order, or has a repeat"
            ),
        ),
        (
            "uniprot",
            [(("select", "ids"), ["P00533", "a b"])],
            ("select.ids[1]: String should match pattern '^[\\x21-\\x7e]{1,255}$'"),
        ),
        (
            "uniprot",
            [(("select", "record_sets"), ["Proteins"])],
            (
                "select.record_sets[0]: String should match pattern"
                " '^[a-z][a-z0-9_]{0,63}$'"
            ),
        ),
        (
            "uniprot",
            [(("id",), "UniProt")],
            "id: String should match pattern '^[a-z][a-z0-9_]{0,31}$'",
        ),
    ],
)
def test_each_source_has_its_own_rules(
    name: str, changes: list[tuple[tuple[str | int, ...], object]], message: str
) -> None:
    """ID forms, record sets, file kinds, headings, and queries."""
    assert _message(_source(name, *changes)) == message


def test_a_heading_may_hold_any_character() -> None:
    """Headings are kept exactly as PubChem spells them, sorted by bytes."""
    names = ["Z", "a b", "\u00e9", "\U0001f600"]
    entries = [
        {
            "heading": name,
            "heading_type": "Compound",
            "sources": {"exclude": None, "include": None},
            "labels": None,
        }
        for name in names
    ]
    value = _source("pubchem", ((*OPTIONS, "compounds", "headings"), entries))
    compounds = SOURCE.validate_python(value).select.options.compounds
    assert [entry.heading for entry in compounds.headings] == names


@pytest.mark.parametrize("name", ["pubchem", "chembl", "uniprot"])
@pytest.mark.parametrize("closed", [True, False])
def test_closed_is_null_unless_the_pin_is_as_of(name: str, closed: bool) -> None:  # noqa: FBT001 - a test parameter
    """A release or a rolling pin has no closure of its own."""
    window = {
        "role": "date.public",
        "since": None,
        "before": "2021-10-01",
        "closed": closed,
        "excluded": {"imprecise": 0, "undated": 0},
    }
    value = _source(name, (("select", "window"), window))
    if name == "pubchem":
        value["select"]["missing"] = []
        value["select"]["options"]["headings"]["linked_compounds"] = False
        value["select"]["options"]["headings"]["missing"] = []
    assert _message(value) == (
        "source: select.window.closed is null unless the pin kind is as_of"
    )


@pytest.mark.parametrize(
    ("as_of", "before", "closed"),
    [
        ("2026-11-25", "2021-10-01", True),
        ("2026-11-25", "2026-11-26", True),
        ("2026-11-25", "2026-11-27", False),
        ("2026-11-25", None, False),
    ],
)
def test_an_as_of_pin_has_closed_by_the_rule_or_null(
    as_of: str,
    before: str | None,
    closed: bool,  # noqa: FBT001 - a test parameter
) -> None:
    """Null, or the boolean that `before` and `as_of` give, is accepted.

    The opposite boolean is refused.
    """
    value = _source(
        "rcsb",
        (("pin", "as_of"), as_of),
        (("select", "window", "before"), before),
        (("select", "window", "since"), "2019-01-01"),
        (("select", "window", "closed"), closed),
    )
    assert SOURCE.validate_python(value).select.window.closed is closed
    value["select"]["window"]["closed"] = None
    assert SOURCE.validate_python(value).select.window.closed is None
    value["select"]["window"]["closed"] = not closed
    assert _message(value) == (
        "source: select.window.closed is null, or true exactly when before is"
        " set and on or before the day after as_of"
    )


@pytest.mark.parametrize(
    ("since", "before", "message"),
    [
        (None, None, "a window needs at least one bound: since, before, or both"),
        (
            "2021-10-01",
            "2021-10-01",
            "a window's since, 2021-10-01, must be earlier than its before, 2021-10-01",
        ),
        (
            "2021-10-02",
            "2021-10-01",
            "a window's since, 2021-10-02, must be earlier than its before, 2021-10-01",
        ),
    ],
)
def test_a_window_has_a_bound_and_its_bounds_in_order(
    since: str | None, before: str | None, message: str
) -> None:
    """At least one bound, and `since` earlier than `before`."""
    value = _source(
        "rcsb",
        (("select", "window", "since"), since),
        (("select", "window", "before"), before),
    )
    assert _message(value) == f"select.window: {message}"


def test_a_window_gives_its_bounds() -> None:
    """The bounds as day counts, for the date rules."""
    window = SOURCE.validate_python(BASES["rcsb"]).select.window
    bounds = window.bounds()
    assert (bounds.since, bounds.before) == (17897, 18901)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"role": "date.deposited"}, "role: Input should be 'date.public'"),
        ({"closed": 1}, "closed: Input should be a valid boolean"),
        ({"excluded": {"imprecise": 0}}, "excluded.undated: Field required"),
        (
            {"since": "2019-1-1"},
            ("since: String should match pattern '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"),
        ),
    ],
)
def test_a_window_has_its_members(changes: dict[str, object], message: str) -> None:
    """The role, the bounds, `closed`, and the two counts."""
    value = _source("rcsb")
    value["select"]["window"].update(changes)
    assert _message(value) == f"select.window.{message}"


def test_every_requested_id_is_selected_or_missing() -> None:
    """Each answer of upstream gives its reason; omitted is not_found."""
    answers = {
        "a1": "returned",
        "a2": "removed",
        "a3": "not_found",
        "a4": "after_pin",
        "a5": "omitted",
    }
    accounting = account_selection(answers, answers, None)
    assert accounting.value() == {
        "selected": ["a1"],
        "missing": [
            {"id": "a2", "reason": "removed"},
            {"id": "a3", "reason": "not_found"},
            {"id": "a4", "reason": "after_pin"},
            {"id": "a5", "reason": "not_found"},
        ],
        "excluded": None,
    }


def test_a_returned_id_outside_the_window_is_missing() -> None:
    """Each outcome but pass is outside_window; two of them are counted."""
    answers = dict.fromkeys(("b", "a", "c", "d", "e"), "returned") | {"f": "removed"}
    outcomes = {
        "a": Outcome.PASS,
        "b": Outcome.IMPRECISE,
        "c": Outcome.UNDATED,
        "d": Outcome.OUTSIDE,
        "e": Outcome.IMPRECISE,
    }
    accounting = account_selection(
        ["f", "e", "d", "c", "b", "a", "a"], answers, outcomes
    )
    assert accounting.value() == {
        "selected": ["a"],
        "missing": [
            {"id": "b", "reason": "outside_window"},
            {"id": "c", "reason": "outside_window"},
            {"id": "d", "reason": "outside_window"},
            {"id": "e", "reason": "outside_window"},
            {"id": "f", "reason": "removed"},
        ],
        "excluded": {"imprecise": 2, "undated": 1},
    }


def test_the_ids_sort_in_byte_order() -> None:
    """`10` comes before `2`."""
    accounting = account_selection(
        ["2", "10"], {"2": "returned", "10": "returned"}, None
    )
    assert accounting.selected == ("10", "2")


def test_an_empty_window_counts_nothing() -> None:
    """With a window and no ID passing it, the counts are still an object."""
    accounting = account_selection([], {}, {})
    assert accounting.value() == {
        "selected": [],
        "missing": [],
        "excluded": {"imprecise": 0, "undated": 0},
    }


@pytest.mark.parametrize(
    ("answers", "outcomes", "message"),
    [
        ({}, None, "x: None is not what upstream can answer"),
        ({"x": "gone"}, None, "x: 'gone' is not what upstream can answer"),
        ({"x": "returned"}, {}, "x: None is not an outcome of a window"),
        ({"x": "returned"}, {"x": "fits"}, "x: 'fits' is not an outcome of a window"),
        ({"x": "returned"}, {"x": "pass"}, "x: 'pass' is not an outcome of a window"),
    ],
)
def test_the_accounting_needs_every_answer(
    answers: dict[str, str], outcomes: dict[str, Any] | None, message: str
) -> None:
    """A missing answer or outcome is a defect in the caller."""
    with raises_exactly(InternalError, message):
        account_selection(["x"], answers, outcomes)


def test_a_missing_entry_is_a_model() -> None:
    """The accounting lists its missing IDs as models of their own."""
    accounting = account_selection(["x"], {"x": "removed"}, None)
    assert accounting.missing == (Missing(id="x", reason="removed"),)


@pytest.mark.parametrize("value", ["rcsb", ["rcsb"], 1])
def test_a_source_that_is_not_an_object_is_refused(value: object) -> None:
    """Anything but an object takes the general model, which refuses it."""
    assert _message(value) == (
        "source: Input should be a valid dictionary or instance of OtherSource"
    )


def test_the_largest_compound_id_is_allowed() -> None:
    """2^53 - 1 is a CID; 2^53 is not."""
    value = _source("pubchem", (("select", "ids"), ["10", "2", "9007199254740991"]))
    assert SOURCE.validate_python(value).select.ids[2] == "9007199254740991"


def test_every_outside_window_entry_counts() -> None:
    """Two listed entries cover two excluded units."""
    value = _source(
        "rcsb",
        (
            ("select", "missing"),
            [
                {"id": "pdb_00001abc", "reason": "outside_window"},
                {"id": "pdb_00002def", "reason": "outside_window"},
            ],
        ),
        (("select", "window", "excluded"), {"imprecise": 1, "undated": 1}),
    )
    assert len(SOURCE.validate_python(value).select.missing) == 2


ENTRY = {
    "heading": "LogP",
    "heading_type": "Compound",
    "sources": {"exclude": None, "include": None},
    "labels": None,
}
"""A heading entry with no restriction."""

WINDOW = {
    "role": "date.public",
    "since": "2020-01-01",
    "before": None,
    "closed": None,
    "excluded": {"imprecise": 0, "undated": 0},
}
"""A window on a `pubchem` selection."""


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            [((*OPTIONS, "assays", "entries", 0, "version"), 0)],
            (
                "select.options.assays.entries[0].version: Input should be greater"
                " than or equal to 1"
            ),
        ),
        (
            [((*OPTIONS, "assays", "entries", 0, "revision"), 0)],
            (
                "select.options.assays.entries[0].revision: Input should be greater"
                " than or equal to 1"
            ),
        ),
        (
            [((*OPTIONS, "assays", "entries", 0, "aid"), "01000")],
            (
                "select.options.assays.entries[0].aid: String should match pattern"
                " '^[1-9][0-9]{0,15}$'"
            ),
        ),
        (
            [((*OPTIONS, "assays", "entries", 0, "aid"), "9007199254740992")],
            (
                "select.options.assays.entries[0].aid: the assay ID 9007199254740992"
                " is above 2^53 - 1"
            ),
        ),
        (
            [((*OPTIONS, "assays", "missing", 0, "id"), "1000")],
            "select.options.assays: the assay 1000 is in entries and in missing",
        ),
        (
            [
                ((*OPTIONS, "assays", "missing"), []),
                ((*OPTIONS, "assays", "entries"), []),
            ],
            "select.options.assays: entries and missing are not both empty",
        ),
        (
            [((*OPTIONS, "assays", "sources", "exclude"), None)],
            ("select.options.assays: missing: excluded_source needs a source filter"),
        ),
        (
            [((*OPTIONS, "assays", "sources", "include"), ["NCGC"])],
            (
                "select.options.assays.sources: at most one of exclude and"
                " include is not null"
            ),
        ),
        (
            [((*OPTIONS, "assays", "sources", "exclude"), [])],
            (
                "select.options.assays.sources.exclude: the array needs at least"
                " 1 element(s), and has 0"
            ),
        ),
        (
            [((*OPTIONS, "assays", "sources", "exclude"), [""])],
            (
                "select.options.assays.sources.exclude[0]: String should have at"
                " least 1 character"
            ),
        ),
        (
            [((*OPTIONS, "assays", "missing", 0, "reason"), "outside_window")],
            (
                "select.options.assays.missing[0].reason: Input should be 'removed',"
                " 'not_found' or 'excluded_source'"
            ),
        ),
        (
            [((*OPTIONS, "compounds", "all_headings"), True)],
            "select.options.compounds: headings is empty when all_headings is true",
        ),
        (
            [((*OPTIONS, "compounds", "headings"), [ENTRY, ENTRY])],
            (
                "select.options.compounds.headings: the array is not sorted by"
                " heading, then heading_type, or has a repeat"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries"), [])],
            (
                "select.options.headings.entries: the array needs at least 1"
                " element(s), and has 0"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "heading_type"), "Gene")],
            (
                "select.options.headings.entries[0].heading_type: Input should be"
                " 'Compound'"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "heading"), "")],
            (
                "select.options.headings.entries[0].heading: String should have at"
                " least 1 character"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "sources", "include"), [])],
            (
                "select.options.headings.entries[0].sources.include: the array needs"
                " at least 1 element(s), and has 0"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "sources", "include"), ["b", "a"])],
            (
                "select.options.headings.entries[0].sources.include: the array is not"
                " sorted in byte order, or has a repeat"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "sources"), None)],
            (
                "select.options.headings.entries[0].sources: Input should be a valid"
                " dictionary or instance of SourceFilter"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "labels"), ["CC0 1.0"])],
            (
                "select.options.headings.entries[0].labels[0]: String should match"
                " pattern '^[A-Za-z0-9][A-Za-z0-9.+-]{0,127}$'"
            ),
        ),
        (
            [
                (
                    (*OPTIONS, "headings", "entries", 0, "labels"),
                    ["LicenseRef-Provsnap-Conflict"],
                )
            ],
            (
                "select.options.headings.entries[0].labels[0]:"
                " LicenseRef-Provsnap-Conflict is a reserved ID, in some letter"
                " case, and never a label"
            ),
        ),
        (
            [((*OPTIONS, "headings", "linked_compounds"), False)],
            (
                "select.options.headings: missing is empty when linked_compounds is"
                " false"
            ),
        ),
        (
            [((*OPTIONS, "headings", "missing", 0, "reason"), "after_pin")],
            (
                "select.options.headings.missing[0].reason: Input should be"
                " 'removed' or 'not_found'"
            ),
        ),
        (
            [((*OPTIONS, "headings", "missing", 0, "reason"), "removed")],
            (
                "select: options.headings.missing: the compound 2 has another reason"
                " in missing"
            ),
        ),
        (
            [((*OPTIONS, "headings", "missing", 0, "id"), "10")],
            (
                "select: options.headings.missing: the compound 10 is selected as a"
                " named compound"
            ),
        ),
        (
            [((*OPTIONS, "registry"), None)],
            (
                "select.options: registry is an object exactly when a heading entry"
                " has labels"
            ),
        ),
        (
            [((*OPTIONS, "headings", "entries", 0, "labels"), None)],
            (
                "select.options: registry is an object exactly when a heading entry"
                " has labels"
            ),
        ),
        (
            [((*OPTIONS, "registry", "version"), "2026/11")],
            (
                "select.options.registry.version: String should match pattern"
                " '^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$'"
            ),
        ),
        (
            [
                ((*OPTIONS, part), None)
                for part in ("assays", "compounds", "headings", "registry")
            ]
            + [(("select", "ids"), None), (("select", "missing"), [])],
            (
                "select.options: at least one of assays, compounds, and headings is"
                " an object"
            ),
        ),
        (
            [((*OPTIONS, "compounds"), None)],
            "select: options.compounds is an object exactly when ids is not null",
        ),
        (
            [(("select", "ids"), None), ((*OPTIONS, "compounds"), None)],
            "select: missing is empty when ids is null",
        ),
        (
            [(("select", "missing", 0, "reason"), "excluded_source")],
            (
                "select.missing[0].reason: Input should be 'removed', 'not_found',"
                " 'after_pin' or 'outside_window'"
            ),
        ),
        (
            [(("select", "window"), WINDOW)],
            (
                "select: a window tests the named compounds, so it needs ids and"
                " does not stand beside linked compounds"
            ),
        ),
        (
            [
                (
                    ("select", "record_sets"),
                    ["annotation_compound_links", "annotations", "bioactivities"],
                )
            ],
            "select: linked_compounds is true, and the record sets leave out compounds",
        ),
        (
            [
                (
                    ("select", "record_sets"),
                    ["annotation_compound_links", "annotations", "compounds"],
                )
            ],
            "select: the bioactivity part feeds none of the record sets",
        ),
        (
            [((*OPTIONS, "assays"), None)],
            "select: no part of the selection feeds the record set bioactivities",
        ),
        (
            [
                (("select", "record_sets"), ["bioactivities", "compounds"]),
                ((*OPTIONS, "headings"), None),
                ((*OPTIONS, "registry"), None),
            ],
            (
                "select: headings are asked of the named compounds, and the record"
                " sets hold no annotation record set"
            ),
        ),
    ],
)
def test_a_pubchem_selection_has_its_own_rules(
    changes: list[tuple[tuple[str | int, ...], object]], message: str
) -> None:
    """Each part, the registry, the window, the feeding, and two missing lists."""
    assert _message(_source("pubchem", *changes)) == message


@pytest.mark.parametrize(
    "changes",
    [
        [],
        [
            (("select", "ids"), None),
            (("select", "missing"), []),
            ((*OPTIONS, "compounds"), None),
        ],
        [
            (("select", "record_sets"), ["annotations", "bioactivities", "compounds"]),
            ((*OPTIONS, "headings", "linked_compounds"), False),
            ((*OPTIONS, "headings", "missing"), []),
        ],
        [
            ((*OPTIONS, "compounds", "all_headings"), True),
            ((*OPTIONS, "compounds", "headings"), []),
        ],
        [
            ((*OPTIONS, "assays", "sources"), {"exclude": None, "include": None}),
            ((*OPTIONS, "assays", "missing"), [{"id": "66438", "reason": "removed"}]),
        ],
        [((*OPTIONS, "assays", "entries"), [])],
        [
            (("select", "record_sets"), ["annotations", "compounds"]),
            ((*OPTIONS, "assays"), None),
            ((*OPTIONS, "compounds", "headings"), []),
        ],
    ],
)
def test_a_pubchem_selection_that_keeps_its_rules_holds(
    changes: list[tuple[tuple[str | int, ...], object]],
) -> None:
    """No named compound, linked compounds off, a filter of neither list."""
    value = _source("pubchem", *changes)
    assert type(SOURCE.validate_python(value)) is PubchemSource


def test_a_pubchem_window_needs_named_compounds() -> None:
    """With no named compound, a window has no unit to test."""
    value = _source(
        "pubchem",
        (("select", "ids"), None),
        (("select", "missing"), []),
        (("select", "window"), WINDOW),
        ((*OPTIONS, "compounds"), None),
        ((*OPTIONS, "headings", "linked_compounds"), False),
        ((*OPTIONS, "headings", "missing"), []),
    )
    assert _message(value) == (
        "select: a window tests the named compounds, so it needs ids and does not"
        " stand beside linked compounds"
    )
    value["select"]["ids"] = ["10"]
    value["select"]["options"]["compounds"] = {"all_headings": True, "headings": []}
    assert SOURCE.validate_python(value).select.window is not None


def test_what_each_part_feeds() -> None:
    """Linked compounds and the named compounds' headings add their record sets."""
    annotations = {"annotation_compound_links", "annotations"}
    assert pubchem_feeds(
        headings=True,
        linked_compounds=False,
        compounds=True,
        compound_annotations=False,
        assays=True,
    ) == {
        "headings": frozenset(annotations),
        "compounds": frozenset({"compounds"}),
        "assays": frozenset(BIOACTIVITY_RECORD_SETS),
    }
    assert pubchem_feeds(
        headings=True,
        linked_compounds=True,
        compounds=True,
        compound_annotations=True,
        assays=False,
    ) == {
        "headings": frozenset({*annotations, "compounds"}),
        "compounds": frozenset({*annotations, "compounds"}),
    }
    fed = {"compounds": frozenset({"compounds"})}
    assert (
        feeding_problem(
            ["compounds"], fed, compound_annotations=False, linked_compounds=False
        )
        is None
    )


def test_a_part_tells_whether_it_selects_annotations() -> None:
    """Named compounds select annotations by an entry or by `all_headings`."""
    assert not CompoundsPart(all_headings=False, headings=()).selects_annotations()
    assert CompoundsPart(all_headings=True, headings=()).selects_annotations()
    entry = HeadingEntry.model_validate(ENTRY)
    assert CompoundsPart(all_headings=False, headings=(entry,)).selects_annotations()
    assert PART_NAMES == {
        "assays": "bioactivity",
        "compounds": "named-compound",
        "headings": "whole-heading",
    }
