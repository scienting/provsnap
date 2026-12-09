# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Properties of a `pubchem` selection: its parts, its accounting, and its union.

Covers the `pubchem` rules of "Options of the Built-in Sources", the
accounting by part of "`select`", and the `pubchem` rules of
"Window, Record Sets, and Options" in the lock specification
(`docs/spec/lock-v1.md`), and ADR 0058:

- A selection that recipe normalization accepts, once upstream answers, is a
  selection that the reader accepts: one rule of feeding serves both.
- Every requested assay and every linked compound is accounted for once, in
  the list of its own part.
- What two parts select is the union of what each selects alone, and does
  not depend on the order in which upstream serves its annotations.
- What the parts select is what `entry_selects`, the rule for one entry and
  one annotation, gives each annotation.
- Copies of one annotation that agree select what the annotation served once
  selects: one record, with the links of every copy.
- A recipe and the lock it would give are accepted or rejected together: one
  rule of the parts, the window, and the feeding serves both.
"""

import datetime as dt
from typing import Any

from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from provsnap._core.errors import InvalidSelectionError
from provsnap._core.filters import SourceFilter
from provsnap._core.model import freeze_object, thaw_object
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    PubchemStatus,
    SourceRow,
    Upstream,
    account_pubchem,
    dsns_of_names,
    entry_selects,
    select_annotations,
)
from provsnap._core.recipe import (
    Listed,
    Recipe,
    RecipeSelect,
    RecipeSource,
    normalize_recipe,
    select_value,
)
from provsnap._core.selection import (
    PUBCHEM_RECORD_SETS,
    AssaysPart,
    CompoundsPart,
    HeadingEntry,
    PubchemSelect,
    WholeHeadings,
)

HEADINGS = [
    "LogP",
    "Solubility",
    "Solubility (Complete)",
    "Toxicity Summary",
    "\uff21 Data",
    "\U0001f600 Data",
]
DISPLAY_NAMES = {
    "DrugBank": "DrugBank",
    "11933": "HSDB",
    "811": "HMDB",
    "\uff3a": "\uff3a Lab",
    "\U0001f600": "\U0001f600 Lab",
    "Zeta": "Zeta",
    "NCGC": "NCATS",
}
"""PubChem's source table for these tests: each DSN, and its display name."""
TABLE = tuple(SourceRow(dsn=dsn, name=name) for dsn, name in DISPLAY_NAMES.items())
DSNS = dsns_of_names(TABLE)
SOURCES = [*DISPLAY_NAMES.values(), "Unlisted"]
"""The display names that an annotation may give, one of them of no source."""
LICENSES = ["CC-BY-4.0", "CC0-1.0", "CC-BY-NC-4.0"]
CIDS = ["10", "2244", "3672", "5090", "702"]
LISTED = [Heading(heading=heading, heading_type="Compound") for heading in HEADINGS]
UPSTREAM = Upstream(headings=tuple(LISTED), sources=TABLE)


@st.composite
def _select(draw: st.DrawFn) -> dict[str, Any]:
    select: dict[str, Any] = {}
    if draw(st.booleans()):
        select["headings"] = draw(
            st.lists(st.sampled_from(HEADINGS[:2]), min_size=1, unique=True)
        )
        linked = draw(st.none() | st.booleans())
        if linked is not None:
            select["linked_compounds"] = linked
    compounds: dict[str, Any] = {}
    if draw(st.booleans()):
        compounds["ids"] = draw(st.lists(st.sampled_from(CIDS), min_size=1))
        choice = draw(st.sampled_from(["none", "all", "listed"]))
        if choice == "all":
            compounds["all_headings"] = True
        elif choice == "listed":
            compounds["headings"] = ["LogP"]
    if compounds:
        select["compounds"] = compounds
    if draw(st.booleans()):
        select["assays"] = {"ids": draw(st.lists(st.sampled_from(CIDS), min_size=1))}
    if draw(st.booleans()):
        select["record_sets"] = draw(
            st.lists(st.sampled_from(PUBCHEM_RECORD_SETS), min_size=1, unique=True)
        )
    return select


def _normalized(select: dict[str, Any]) -> Any:  # noqa: ANN401 - a normalized source, or None
    stated = RecipeSource(id="pubchem", select=RecipeSelect.model_validate(select))
    try:
        recipe = normalize_recipe(
            Recipe(name="r", version="1", source=(stated,)),
            {},
            None,
            Listed(pubchem_sources=TABLE),
        )
    except InvalidSelectionError:
        return None
    (source,) = recipe.sources
    return source


@given(_select())
def test_a_selection_that_normalizes_is_one_that_the_reader_accepts(
    select: dict[str, Any],
) -> None:
    """Recipe and reader hold the parts and the record sets to one rule."""
    source = _normalized(select)
    if source is None:
        return
    options: Any = thaw_object(source.options)
    linked = None
    if options["headings"] is not None and options["headings"]["linked_compounds"]:
        linked = ("5090",)
    assays = None if options["assays"] is None else options["assays"]["requested"]
    accounting = account_pubchem(
        PubchemRequest(
            ids=source.ids,
            linked=linked,
            assays=assays,
            sources=SourceFilter(exclude=None, include=None),
        ),
        dict.fromkeys(CIDS, "returned"),
        None,
        {
            aid: AssayAnswer(status="returned", dsn="NCGC", version=1, revision=1)
            for aid in assays or ()
        },
    )
    value = select_value(
        source, missing=(), excluded=None, closed=None, parts=accounting
    )
    model = PubchemSelect.model_validate(value)
    assert model.record_sets == source.record_sets


STATUSES = st.sampled_from(["returned", "removed", "not_found", "omitted"])


@given(
    st.lists(st.sampled_from(CIDS), min_size=1),
    st.dictionaries(st.sampled_from(CIDS), STATUSES),
    st.dictionaries(st.sampled_from(CIDS), st.sampled_from(["ChEMBL", "NCGC", None])),
    st.sampled_from([None, "include", "exclude"]),
)
def test_every_requested_assay_is_read_or_missing_once(
    requested: list[str],
    statuses: dict[str, PubchemStatus],
    dsn_of: dict[str, str | None],
    kind: str | None,
) -> None:
    """`entries` and `missing` share no AID and together hold every request."""
    sources = SourceFilter(
        include=("NCGC",) if kind == "include" else None,
        exclude=("NCGC",) if kind == "exclude" else None,
    )
    answers = {
        aid: AssayAnswer(
            status=statuses.get(aid, "omitted"),
            dsn=dsn_of.get(aid, "Other"),
            version=1,
            revision=2,
        )
        for aid in requested
    }
    accounting = account_pubchem(
        PubchemRequest(ids=None, linked=None, assays=tuple(requested), sources=sources),
        {},
        None,
        answers,
    )
    assert accounting.assays is not None
    read = [entry.aid for entry in accounting.assays.entries]
    missing = {entry.id: entry.reason for entry in accounting.assays.missing}
    assert sorted([*read, *missing]) == sorted(set(requested))
    for aid in read:
        assert answers[aid].status == "returned"
        assert sources.passes(answers[aid].dsn)
    for aid, reason in missing.items():
        assert (reason == "excluded_source") == (answers[aid].status == "returned")
    AssaysPart(
        entries=accounting.assays.entries,
        sources=sources,
        missing=accounting.assays.missing,
    )


KEYS = [
    freeze_object({"dsn": dsn, "license_url": url})
    for dsn in ("DrugBank", "11933")
    for url in (None, "https://example.org/terms")
]
"""License keys of an annotation's record, for these tests."""

ANNOTATIONS = st.builds(
    Annotation,
    anid=st.integers(1, 6),
    heading=st.sampled_from([*HEADINGS, "solubility"]),
    heading_type=st.sampled_from(["Compound", "Gene"]),
    source_name=st.sampled_from(SOURCES),
    license=st.sampled_from(LICENSES),
    cids=st.lists(st.sampled_from(CIDS), unique=True, max_size=3).map(tuple),
    hashed=st.sampled_from(["as served", "log Kow = 1.19"]).map(
        lambda text: freeze_object({"text": text})
    ),
    license_keys=st.lists(st.sampled_from(KEYS), max_size=3, unique=True).map(tuple),
)

ENTRIES = st.builds(
    HeadingEntry,
    heading=st.sampled_from(HEADINGS),
    heading_type=st.just("Compound"),
    sources=st.builds(
        lambda kind, dsns: SourceFilter.model_validate(
            {"exclude": None, "include": None, kind: dsns}
        ),
        st.sampled_from(["include", "exclude"]),
        st.sets(st.sampled_from([*DISPLAY_NAMES, "0"]), min_size=1).map(sorted),
    )
    | st.just(SourceFilter(exclude=None, include=None)),
    labels=st.none()
    | st.sets(st.sampled_from(LICENSES), min_size=1).map(sorted).map(tuple),
)


def _key(annotation: Annotation) -> tuple[str, str, int]:
    return (annotation.heading, annotation.heading_type, annotation.anid)


def _part_entries(entries: list[HeadingEntry]) -> tuple[HeadingEntry, ...]:
    unique = {(entry.heading, entry.heading_type): entry for entry in entries}
    return tuple(unique[key] for key in sorted(unique))


@given(
    st.lists(ENTRIES, min_size=1, max_size=3),
    st.lists(ENTRIES, max_size=3),
    st.booleans(),
    st.lists(st.sampled_from(CIDS), unique=True),
    st.lists(ANNOTATIONS, max_size=12, unique_by=_key),
    st.randoms(use_true_random=False),
)
def test_two_parts_select_the_union_of_what_each_selects(  # noqa: PLR0913, PLR0917 - the drawn inputs
    whole_entries: list[HeadingEntry],
    named_entries: list[HeadingEntry],
    all_headings: bool,  # noqa: FBT001 - a drawn flag
    selected: list[str],
    annotations: list[Annotation],
    rng: Any,  # noqa: ANN401 - a Hypothesis random
) -> None:
    """One record per annotation, with the union of the links of both parts."""
    whole = WholeHeadings(entries=_part_entries(whole_entries), linked_compounds=True)
    named = CompoundsPart(
        all_headings=all_headings,
        headings=() if all_headings else _part_entries(named_entries),
    )
    both = select_annotations(whole, named, selected, annotations, UPSTREAM)
    alone = select_annotations(whole, None, None, annotations, UPSTREAM)
    other = select_annotations(None, named, selected, annotations, UPSTREAM)
    assert set(both.annotations) == set(alone.annotations) | set(other.annotations)
    assert set(both.links) == set(alone.links) | set(other.links)
    assert both.linked_compounds == alone.linked_compounds
    assert len(both.annotations) == len(set(both.annotations))
    shuffled = list(annotations)
    rng.shuffle(shuffled)
    assert select_annotations(whole, named, selected, shuffled, UPSTREAM) == both


@given(
    st.lists(ENTRIES, max_size=3),
    st.lists(ENTRIES, max_size=3),
    st.lists(st.sampled_from(CIDS), unique=True),
    st.lists(ANNOTATIONS, max_size=12, unique_by=_key),
)
def test_the_parts_select_what_each_entry_selects(
    whole_entries: list[HeadingEntry],
    named_entries: list[HeadingEntry],
    selected: list[str],
    annotations: list[Annotation],
) -> None:
    """The fast path of `select_annotations` keeps the rule of one entry."""
    known = frozenset((h.heading, h.heading_type) for h in LISTED)
    dsns = DSNS
    whole = None
    if whole_entries:
        whole = WholeHeadings(
            entries=_part_entries(whole_entries), linked_compounds=True
        )
    named = CompoundsPart(all_headings=False, headings=_part_entries(named_entries))
    chosen = select_annotations(whole, named, selected, annotations, UPSTREAM)
    whole_list = () if whole is None else whole.entries
    expected = {
        _key(annotation)
        for annotation in annotations
        if any(entry_selects(e, annotation, known, dsns) for e in whole_list)
        or (
            set(selected) & set(annotation.cids)
            and any(entry_selects(e, annotation, known, dsns) for e in named.headings)
        )
    }
    assert set(chosen.annotations) == expected


@given(
    st.lists(ENTRIES, min_size=1, max_size=3),
    st.lists(ENTRIES, max_size=3),
    st.booleans(),
    st.lists(st.sampled_from(CIDS), unique=True),
    st.lists(ANNOTATIONS, max_size=8, unique_by=_key),
    st.randoms(use_true_random=False),
)
def test_copies_that_agree_select_what_one_annotation_selects(  # noqa: PLR0913, PLR0917 - the drawn inputs
    whole_entries: list[HeadingEntry],
    named_entries: list[HeadingEntry],
    all_headings: bool,  # noqa: FBT001 - a drawn flag
    selected: list[str],
    annotations: list[Annotation],
    rng: Any,  # noqa: ANN401 - a Hypothesis random
) -> None:
    """Upstream may serve an annotation once, or once in each compound's record.

    The copies agree in every hashed value and in their license keys, which
    each may give in another order.
    """
    whole = WholeHeadings(entries=_part_entries(whole_entries), linked_compounds=True)
    named = CompoundsPart(
        all_headings=all_headings,
        headings=() if all_headings else _part_entries(named_entries),
    )
    copies: list[Annotation] = []
    for annotation in annotations:
        # Each copy holds the same license keys, in an order of its own.
        keys = annotation.license_keys
        split = [
            annotation.model_copy(
                update={
                    "cids": (cid,),
                    "license_keys": tuple(rng.sample(keys, len(keys))),
                }
            )
            for cid in annotation.cids
        ]
        if not split or rng.random() < 0.5:
            split.append(annotation)
        copies.extend(split)
    rng.shuffle(copies)
    once = select_annotations(whole, named, selected, annotations, UPSTREAM)
    assert select_annotations(whole, named, selected, copies, UPSTREAM) == once


WINDOW = {
    "role": "date.public",
    "since": "2020-01-01",
    "before": None,
    "closed": None,
    "excluded": {"imprecise": 0, "undated": 0},
}
NAMES = ["Zeta", "\uff3a Lab", "\U0001f600", "HSDB", "11933"]
"""Names of sources as a recipe gives them: DSNs and display names."""


@st.composite
def _stated(draw: st.DrawFn) -> dict[str, Any]:
    return {
        "headings": draw(st.booleans()),
        "linked": draw(st.booleans()),
        "ids": draw(st.booleans()),
        "annotated": draw(st.booleans()),
        "assays": draw(st.booleans()),
        "window": draw(st.booleans()),
        "record_sets": draw(
            st.lists(st.sampled_from(PUBCHEM_RECORD_SETS), min_size=1, unique=True)
        ),
        "names": draw(st.lists(st.sampled_from(NAMES), min_size=1)),
    }


def _recipe_of(stated: dict[str, Any]) -> dict[str, Any]:
    select: dict[str, Any] = {"record_sets": stated["record_sets"]}
    if stated["headings"]:
        select["headings"] = [
            {"heading": "LogP", "sources": {"include": stated["names"]}}
        ]
        select["linked_compounds"] = stated["linked"]
    if stated["ids"]:
        select["compounds"] = {"ids": ["2244"], "all_headings": stated["annotated"]}
    if stated["assays"]:
        select["assays"] = {"ids": ["1000"], "sources": {"exclude": stated["names"]}}
    if stated["window"]:
        select["public"] = {"since": dt.date(2020, 1, 1)}
    return select


def _lock_of(stated: dict[str, Any]) -> dict[str, Any]:
    dsn_of = {name: DSNS.get(name, name) for name in NAMES}
    dsns = sorted({dsn_of[name] for name in stated["names"]})
    entry = {
        "heading": "LogP",
        "heading_type": "Compound",
        "sources": {"exclude": None, "include": dsns},
        "labels": None,
    }
    options: dict[str, Any] = {"assays": None, "compounds": None, "headings": None}
    if stated["headings"]:
        options["headings"] = {
            "entries": [entry],
            "linked_compounds": stated["linked"],
            "missing": [],
        }
    if stated["ids"]:
        options["compounds"] = {"all_headings": stated["annotated"], "headings": []}
    if stated["assays"]:
        options["assays"] = {
            "entries": [{"aid": "1000", "version": 1, "revision": 1}],
            "sources": {"exclude": dsns, "include": None},
            "missing": [],
        }
    return {
        "ids": ["2244"] if stated["ids"] else None,
        "missing": [],
        "record_sets": sorted(stated["record_sets"]),
        "window": WINDOW if stated["window"] else None,
        "options": {**options, "registry": None},
    }


@given(_stated())
def test_a_recipe_and_its_lock_are_accepted_together(stated: dict[str, Any]) -> None:
    """The parts, the window, and the feeding hold a recipe and a lock alike."""
    accepted = _normalized(_recipe_of(stated)) is not None
    try:
        PubchemSelect.model_validate(_lock_of(stated))
    except ValidationError:
        assert not accepted
    else:
        assert accepted
