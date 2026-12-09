# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Provsnap and the independent verifier account for selections and query rows alike.

Covers "`select`" and "The Window" in the lock specification
(`docs/spec/lock-v1.md`): every requested ID is selected or missing, for the
reason upstream gives, and a window's `excluded` counts. It also covers
"Options of the Built-in Sources" in the lock specification: the `_id` of a
query row, from key columns in byte order of their names, and its public date,
from its year. A query's source filter on the `src_id` of its rows is covered
too: the rows that it keeps before the window judges them, a stored record that
it checks, and how a recipe's `src_id` values and source column normalize.

For a `pubchem` selection it covers the `pubchem` rules of "Options of the
Built-in Sources" in the lock specification that need what upstream served, as
ADR 0058 and ADR 0057 lay them out. Each part accounts for its IDs in a
`missing` list of its own, and the source filter of the assays drops an assay
before its version and revision are needed. Each heading entry is checked
against PubChem's list of headings, which adds complete variants. And the parts
select annotations, compound links, and linked compounds, through the DSN that
PubChem's source table gives each source, with the copies of one annotation
merged or rejected.

Both implementations are given what each takes: provsnap the outcome of each
returned unit, which its date functions compute, and the verifier the unit's
date and the window. A query row is a row of typed values whose key columns
and year column it holds, and the query's `id_prefix` is valid and its key
names no column twice, as a checked recipe guarantees. The options of a
`pubchem` selection are in the form of a lock, as a checked recipe gives them.
"""

import datetime as dt
import json
import string
from collections.abc import Callable
from typing import cast

import pytest
from hypothesis import event, given
from hypothesis import strategies as st
from property.differential import (
    ACCEPTED,
    AID_POOL,
    ANNOTATION_LABELS,
    BAD_PINS,
    CID_POOL,
    DAYS,
    DSNS,
    HEADING_TYPES,
    INTEGERS,
    LINKED_POOL,
    NO_DSN,
    OTHER_LICENSES,
    PINS,
    PUBCHEM_HEADINGS,
    PUBCHEM_STATUSES,
    SOURCE_NAMES,
    SOURCE_TABLE,
    SURROGATES,
    Answers,
    agree,
    assay_answers,
    compound_answers,
    date_string,
    day_of,
    heading_entries,
    public_dates,
    source_filters,
    utf8_sorted,
    window_outcomes,
)

from oracle.lockv1 import (
    PubChemRequest,
    UpstreamError,
    pubchem_headings_read,
    pubchem_selected,
    query_id,
    query_rows_selected,
    query_sources,
)
from oracle.lockv1 import account_pubchem as oracle_account_pubchem
from oracle.lockv1 import account_selection as oracle_account_selection
from oracle.lockv1 import check_query_record as oracle_check_query_record
from oracle.lockv1 import query_standard_values as oracle_query_standard_values
from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.dates import parse_window
from provsnap._core.errors import UpstreamError as ProductUpstreamError
from provsnap._core.filters import SourceFilter
from provsnap._core.pubchem import (
    Annotation,
    AssayAnswer,
    Heading,
    PubchemRequest,
    Upstream,
    account_pubchem,
    headings_read,
    select_annotations,
)
from provsnap._core.queries import (
    QueryRows,
    check_query_record,
    query_record_id,
    query_standard_values,
    select_rows,
)
from provsnap._core.recipe import RecipeSrcIdFilter
from provsnap._core.recipe import query_sources as product_query_sources
from provsnap._core.selection import (
    CompoundsPart,
    WholeHeadings,
    account_selection,
)
from provsnap._core.values import FIRST_DAY, LAST_DAY, parse_date_string

STATUSES = ("returned", "returned", "removed", "not_found", "after_pin", "omitted")
"""What upstream can answer for a requested ID."""


@st.composite
def windows(draw: st.DrawFn, near: list[int]) -> dict[str, str | None]:
    """Draw a valid window whose bounds lie near some days.

    Args:
        draw: Hypothesis's draw function.
        near: Days next to which the bounds fall, where outcomes change.

    Returns:
        `since` and `before`, at least one, `since` the earlier.
    """

    def bound() -> int:
        base = draw(st.sampled_from(near)) if near else draw(DAYS)
        return max(FIRST_DAY, min(LAST_DAY, base + draw(st.integers(-40, 40))))

    since = bound() if draw(st.booleans()) else None
    before = bound() if draw(st.booleans()) or since is None else None
    if since is not None and before is not None and since >= before:
        since, before = before, since
        if since == before:
            since = None
    return {
        "since": None if since is None else date_string(since),
        "before": None if before is None else date_string(before),
    }


@st.composite
def selections(
    draw: st.DrawFn,
) -> tuple[list[str], dict[str, dict[str, object]], dict[str, str | None] | None]:
    """Draw requested IDs, what upstream answered for each, and perhaps a window.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The IDs, repeats among them; each ID's answer, with the public date
        of a returned one; and the window, or `None`.
    """
    ids = draw(
        st.lists(
            st.from_regex(r"pdb_[0-9a-z]{8}|[1-9][0-9]{0,6}", fullmatch=True),
            min_size=1,
            max_size=8,
            unique=True,
        )
    )
    answers: dict[str, dict[str, object]] = {}
    for unit in ids:
        status = draw(st.sampled_from(STATUSES))
        answer: dict[str, object] = {"status": status}
        if status == "returned":
            public_on, precision = draw(public_dates())
            answer |= {"_public_on": public_on, "_public_precision": precision}
        answers[unit] = answer
    days = [
        day_of(dt.date.fromisoformat(str(a["_public_on"])))
        for a in answers.values()
        if a.get("_public_on") is not None
    ]
    window = draw(st.none() | windows(days))
    requested = ids + draw(st.lists(st.sampled_from(ids), max_size=3))
    return draw(st.permutations(requested)), answers, window


def product_accounting(
    ids: list[str],
    answers: dict[str, dict[str, object]],
    window: dict[str, str | None] | None,
) -> dict[str, object]:
    """Account for a selection through provsnap.

    Args:
        ids: The requested IDs.
        answers: What upstream answered for each.
        window: The window, or `None`.

    Returns:
        The selected IDs, the missing ones with their reasons, and the counts.
    """
    statuses = {unit: str(answer["status"]) for unit, answer in answers.items()}
    outcomes = window_outcomes(answers, window)
    return dict(account_selection(ids, statuses, outcomes).value())


@given(selections())
def test_selection_accounting_agrees(
    case: tuple[list[str], dict[str, dict[str, object]], dict[str, str | None] | None],
) -> None:
    """Both select, list as missing, and count the same IDs."""
    ids, answers, window = case
    found = agree(
        lambda: product_accounting(ids, answers, window),
        lambda: oracle_account_selection(ids, answers, window),
        ACCEPTED,
    )
    for entry in cast("dict[str, list[dict[str, str]]]", found.result)["missing"]:
        event(f"missing: {entry['reason']}")


KEY_NAMES = st.from_regex(r"[a-z][a-z0-9_]{0,7}", fullmatch=True)
ID_PREFIXES = st.sampled_from(
    ("chembl.activity", "chembl.assay", "x", "a1.b-c_d", "0x")
)
KEY_TEXT = st.text(
    st.characters(codec="utf-8")
    | st.sampled_from(string.ascii_letters + "-._~/:%@ \xe9\U0001f600"),
    min_size=1,
    max_size=6,
)
"""Text of a key column, with characters that the `_id` percent-encodes."""

YEARS = st.one_of(
    st.none(),
    st.integers(1, 9999),
    st.sampled_from((1, 9999, 2021, 1970)),
)


KEY_FAULTS: dict[str, tuple[st.SearchStrategy[object], str]] = {
    "empty": (st.just(""), "record.invalid_id"),
    "surrogate": (SURROGATES.map(lambda char: "a" + char), "canonical.invalid_unicode"),
    "out of domain": (
        st.sampled_from((2**53, -(2**53), 2**64)),
        "canonical.integer_out_of_domain",
    ),
    "too long": (st.just("x" * 256), "record.invalid_id"),
}
"""A bad value of a key column, which is a component of the `_id`, and its
condition."""

YEAR_FAULTS: dict[str, tuple[st.SearchStrategy[object], str]] = {
    "year at a bound": (st.sampled_from((1, 9999)), ACCEPTED),
    "year out of range": (
        st.sampled_from((0, -1, 10000, 2**31)),
        "canonical.date_out_of_range",
    ),
    "year not an integer": (
        st.sampled_from(("2021", 2021.0, True)),
        "canonical.type_mismatch",
    ),
}
"""A value of the year column at a bound of its range, which both accept, or a
bad one, with its condition."""

type QueryRow = tuple[str, list[str], str | None, dict[str, object], str]
"""A query's `id_prefix`, key, and year column; a row; and its outcome."""


FAULTS = ("none", *KEY_FAULTS, *YEAR_FAULTS)


@st.composite
def query_rows(draw: st.DrawFn, fault: str) -> QueryRow:
    """Draw a query's prefix, key, and year column, and a row, with one fault or none.

    Args:
        draw: Hypothesis's draw function.
        fault: `none`, or the name of a fault in `KEY_FAULTS` or
            `YEAR_FAULTS`.

    Returns:
        The `id_prefix`; the key columns in the recipe's order, which need
        not be byte order; the year column or `None`; the row's typed
        values; and the condition that the fault gives, or `ACCEPTED`.
    """
    key = draw(
        st.permutations(draw(st.lists(KEY_NAMES, min_size=1, max_size=3, unique=True)))
    )
    row: dict[str, object] = {name: draw(INTEGERS | KEY_TEXT) for name in key}
    year_column = None
    if fault in YEAR_FAULTS or draw(st.booleans()):
        year_column = draw(KEY_NAMES.filter(lambda name: name not in key))
        row[year_column] = draw(YEARS)
    prefix = draw(ID_PREFIXES)
    if fault == "none":
        return prefix, key, year_column, row, ACCEPTED
    values, code = (KEY_FAULTS | YEAR_FAULTS)[fault]
    column = year_column if fault in YEAR_FAULTS else draw(st.sampled_from(key))
    return prefix, key, year_column, row | {str(column): draw(values)}, code


# Each fault gets examples of its own, so that the gate reaches all of them.
@pytest.mark.parametrize("fault", FAULTS)
@given(data=st.data())
def test_query_standard_values_agree(fault: str, data: st.DataObject) -> None:
    """Both give a row one `_id`, public date, and precision."""
    prefix, key, year_column, row, code = data.draw(query_rows(fault))
    query = {"id_prefix": prefix, "key": key, "public_year": year_column}
    agree(
        lambda: query_standard_values(prefix, key, year_column, row),
        lambda: oracle_query_standard_values(query, row),
        code,
    )


@pytest.mark.parametrize("fault", ["none", *KEY_FAULTS])
@given(data=st.data())
def test_query_record_ids_agree(fault: str, data: st.DataObject) -> None:
    """Both join a row's key values into one `_id`, in their names' byte order."""
    prefix, key, _, row, code = data.draw(query_rows(fault))
    agree(
        lambda: query_record_id(prefix, {name: row[name] for name in key}),
        lambda: query_id(prefix, key, row),
        code,
    )


SRC_IDS = (0, 1, 9, 37, 38, MAX_INTEGER)
"""ChEMBL `src_id` values of a release, zero and the largest included."""

SOURCE_VALUES = st.one_of(
    st.none(),
    st.sampled_from(SRC_IDS),
    st.integers(-3, 2**60),
)
"""What a row holds in its source column: a `src_id` of the release, another
integer, or a null, which gives the row no value."""


@st.composite
def filtered_queries(
    draw: st.DrawFn,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Draw a query with or without a source filter, and rows that it returned.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The query's `id_prefix`, `key`, `public_year`, `source_column`, and
        `sources`, in the form of a lock; and its rows, each with its key
        columns, its year column, and its source column.
    """
    names = draw(st.lists(KEY_NAMES, min_size=2, max_size=4, unique=True))
    key = sorted(names[:-1], key=str.encode)
    year_column = names[-1] if draw(st.booleans()) else None
    source_column = draw(KEY_NAMES.filter(lambda name: name not in names))
    sources = draw(source_filters(tuple(str(src_id) for src_id in SRC_IDS)))
    filtered = sources != {"exclude": None, "include": None}
    query = {
        "id_prefix": draw(ID_PREFIXES),
        "key": key,
        "public_year": year_column,
        "source_column": source_column if filtered else None,
        "sources": sources,
    }
    rows = []
    for _ in range(draw(st.integers(0, 6))):
        row: dict[str, object] = {name: draw(INTEGERS | KEY_TEXT) for name in key}
        if year_column is not None:
            row[year_column] = draw(YEARS)
        row[source_column] = draw(SOURCE_VALUES)
        rows.append(row)
    return query, rows


@given(filtered_queries(), st.data())
def test_query_rows_agree(
    case: tuple[dict[str, object], list[dict[str, object]]], data: st.DataObject
) -> None:
    """Both select a query's rows by its source filter, then by its window."""
    query, rows = case
    window = data.draw(st.none() | windows([day_of(dt.date(2020, 1, 1))]))

    def product_rows() -> dict[str, object]:
        bounds = None
        if window is not None:
            bounds = parse_window(window["since"], window["before"])
        return dict(select_rows(QueryRows.model_validate(query), rows, bounds).value())

    found = agree(
        product_rows, lambda: query_rows_selected(query, rows, window), ACCEPTED
    )
    selected = cast("dict[str, list[str]]", found.result)["selected"]
    event(f"rows selected: {min(len(selected), 2)}{'+' * (len(selected) > 2)}")


@pytest.mark.parametrize("fault", ["none", "a source that the filter drops"])
@given(data=st.data())
def test_query_records_agree(fault: str, data: st.DataObject) -> None:
    """Both check a stored query record against its columns and its source filter."""
    query, _ = data.draw(filtered_queries())
    if fault != "none" and query["source_column"] is None:
        query["sources"] = {"exclude": ["37"], "include": None}
        query["source_column"] = "src_id"
    key = cast("list[str]", query["key"])
    row: dict[str, object] = {name: data.draw(INTEGERS | KEY_TEXT) for name in key}
    if query["public_year"] is not None:
        row[str(query["public_year"])] = data.draw(YEARS)
    sources = cast("dict[str, list[str] | None]", query["sources"])
    code = ACCEPTED
    if query["source_column"] is not None:
        passing = [value for value in SRC_IDS if _keeps(sources, value)]
        failing = [value for value in (*SRC_IDS, None) if not _keeps(sources, value)]
        chosen = failing if fault != "none" else passing or [None]
        row[str(query["source_column"])] = data.draw(st.sampled_from(chosen))
        if fault != "none":
            code = "record.invalid_value"
    standard = oracle_query_standard_values(query, row)
    record = row | standard
    typed = dict(record)
    if typed["_public_on"] is not None:
        typed["_public_on"] = parse_date_string(str(typed["_public_on"]))
    agree(
        lambda: check_query_record(QueryRows.model_validate(query), typed),
        lambda: oracle_check_query_record(query, record),
        code,
    )


def _keeps(sources: dict[str, list[str] | None], value: int | None) -> bool:
    # Whether a source filter keeps a row, for drawing rows on either side of
    # it: a value is in a list when its decimal form is, and a null is in none.
    text = None if value is None else str(value)
    include, exclude = sources["include"], sources["exclude"]
    return (include is None or text in include) and (
        exclude is None or text not in exclude
    )


QUERY_COLUMNS = (
    {"name": "activity_id", "type": "int", "nullable": False, "hashed": True},
    {"name": "src_id", "type": "int", "nullable": True, "hashed": True},
    {"name": "doc_src", "type": "int", "nullable": False, "hashed": False},
    {"name": "src_text", "type": "string", "nullable": True, "hashed": True},
    {"name": "year", "type": "int", "nullable": True, "hashed": True},
)
"""Declared columns of a query: one that can give the `src_id` of a row, and
others that cannot, being unhashed or of type `string`."""

RELEASE_SRC_IDS = ("0", "1", "9", "37", "38", str(MAX_INTEGER))
"""The `src_id` values that the source table of the pinned release holds."""

_SRC_ID_TOKENS: tuple[object, ...] = (
    37,
    "37",
    "037",
    "0000000000000000037",
    0,
    "0",
    "000",
    9,
    MAX_INTEGER,
    str(MAX_INTEGER),
)
"""Tokens of `src_id` values that the release holds, as integers and strings,
with and without leading zeros."""

QUERY_SOURCE_FAULTS: dict[str, tuple[str, object]] = {
    "a filter without its column": ("source_column", None),
    "a column without a filter": ("sources", None),
    "a column of type string": ("source_column", "src_text"),
    "an unhashed column": ("source_column", "doc_src"),
    "an undeclared column": ("source_column", "no_such_column"),
    "a token that is not digits": ("token", ("3a", "-1", "", " 37", "\u0663", -1)),
    "a src_id above 2**53 - 1": ("token", (str(MAX_INTEGER + 1), MAX_INTEGER + 1)),
    "a src_id the release lacks": ("token", (2, "2", "0002", 39)),
    "both lists": ("sources", {"include": [37], "exclude": [9]}),
    "an empty list": ("sources", {"include": []}),
    "no list": ("sources", {}),
}
"""Faults of the source filter of a ChEMBL query, each with the member that it
sets, or `token` for one value of the filter's list."""


@pytest.mark.parametrize("fault", ["none", "no filter", *QUERY_SOURCE_FAULTS])
@given(data=st.data())
def test_query_source_filters_agree(fault: str, data: st.DataObject) -> None:
    """Both normalize a query's source filter and column, or reject them alike."""
    kind = data.draw(st.sampled_from(("include", "exclude")))
    tokens = data.draw(st.lists(st.sampled_from(_SRC_ID_TOKENS), min_size=1))
    source_column: object = "src_id"
    sources: object = {kind: tokens}
    code = "recipe.invalid_selection"
    if fault == "none":
        code = ACCEPTED
    elif fault == "no filter":
        source_column, sources, code = None, None, ACCEPTED
    else:
        member, value = QUERY_SOURCE_FAULTS[fault]
        if member == "source_column":
            source_column = value
        elif member == "sources":
            sources = value
        else:
            bad = data.draw(st.sampled_from(cast("tuple[object, ...]", value)))
            sources = {kind: data.draw(st.permutations([*tokens, bad]))}
    columns = [dict(column) | {"role": None} for column in QUERY_COLUMNS]

    def product_sources() -> dict[str, object]:
        stated = None if sources is None else RecipeSrcIdFilter.model_validate(sources)
        return dict(
            product_query_sources(
                cast("str | None", source_column), stated, columns, RELEASE_SRC_IDS
            )
        )

    agree(
        product_sources,
        lambda: query_sources(
            cast("str | None", source_column), sources, columns, RELEASE_SRC_IDS
        ),
        code,
    )


type PubchemCase = tuple[dict[str, object], dict[str, Answers]]
"""What a `pubchem` selection asks of upstream, and what upstream answered."""


@st.composite
def pubchem_requests(draw: st.DrawFn) -> PubchemCase:
    """Draw what a `pubchem` selection asks of upstream, part by part.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The request: the named compounds, the window, the linked compounds,
        the assays, and the source filter of the assays, each `None` where
        the selection lacks it; and the answers of upstream, for compounds
        and assays apart. A window never stands beside linked compounds.
        Some assays have a version or a revision that no lock can hold.
    """
    compounds = draw(compound_answers())
    ids = draw(
        st.none()
        | st.lists(st.sampled_from(CID_POOL), min_size=1, max_size=4, unique=True)
    )
    linked = window = None
    if ids is None or draw(st.booleans()):
        linked = draw(st.none() | st.lists(st.sampled_from(LINKED_POOL), max_size=5))
    if ids is not None and linked is None and draw(st.booleans()):
        days = [
            day_of(dt.date.fromisoformat(str(answer["_public_on"])))
            for answer in compounds.values()
            if answer.get("_public_on") is not None
        ]
        window = draw(windows(days))
    assays = draw(
        st.none()
        | st.lists(st.sampled_from(AID_POOL), min_size=1, max_size=5, unique=True)
    )
    request: dict[str, object] = {
        "ids": ids,
        "window": window,
        "linked": linked,
        "assays": assays,
        "sources": draw(source_filters()),
    }
    assays_served = draw(assay_answers(pinnable=False))
    return request, {"compounds": compounds, "assays": assays_served}


def product_pubchem_accounting(
    request: dict[str, object], upstream: dict[str, Answers]
) -> dict[str, object]:
    """Account for the parts of a `pubchem` selection through provsnap.

    Args:
        request: What the selection asks.
        upstream: What upstream answered.

    Returns:
        The accounting of the named compounds, the linked compounds, and the
        assays; or, when an assay cannot be pinned, the upstream failure in
        the form of the vector file.
    """
    compounds = upstream["compounds"]
    window = cast("dict[str, str | None] | None", request["window"])
    accounting = account_pubchem(
        PubchemRequest.model_validate(
            {
                "ids": request["ids"],
                "linked": request["linked"],
                "assays": request["assays"],
                "sources": SourceFilter.model_validate(request["sources"]),
            }
        ),
        {unit: str(answer["status"]) for unit, answer in compounds.items()},
        window_outcomes(compounds, window),
        {aid: AssayAnswer.model_validate(a) for aid, a in upstream["assays"].items()},
    )
    return dict(accounting.value())


def oracle_pubchem_accounting(
    request: dict[str, object], upstream: dict[str, Answers]
) -> dict[str, object]:
    """Account for the parts of a `pubchem` selection through the verifier.

    Args:
        request: What the selection asks.
        upstream: What upstream answered.

    Returns:
        The accounting of the named compounds, the linked compounds, and the
        assays; or, when an assay cannot be pinned, the upstream failure in
        the form of the vector file.
    """
    return oracle_account_pubchem(
        PubChemRequest(
            cast("list[str] | None", request["ids"]),
            cast("dict[str, str | None] | None", request["window"]),
            cast("list[str] | None", request["linked"]),
            cast("list[str] | None", request["assays"]),
            cast("dict[str, list[str] | None]", request["sources"]),
        ),
        upstream,
    )


@given(pubchem_requests())
def test_pubchem_accounting_agrees(case: PubchemCase) -> None:
    """Both account for named compounds, linked compounds, and assays, each apart."""
    request, upstream = case
    found = agree(
        lambda: upstream_failure(
            ProductUpstreamError, lambda: product_pubchem_accounting(request, upstream)
        ),
        lambda: upstream_failure(
            UpstreamError, lambda: oracle_pubchem_accounting(request, upstream)
        ),
        ACCEPTED,
    )
    result = cast("dict[str, dict[str, list[dict[str, str]]] | None]", found.result)
    if result == UPSTREAM_FAILURE:
        event("an assay that cannot be pinned")
        return
    for part in ("select", "headings", "assays"):
        for entry in (result[part] or {"missing": []})["missing"]:
            event(f"{part}.missing: {entry['reason']}")


@st.composite
def filtered_assays(draw: st.DrawFn) -> PubchemCase:
    """Draw assays under a source filter, where only dropped assays lack a pin.

    Each returned assay has a DSN that the filter keeps, with a version and a
    revision that a lock can hold. Or it has a DSN that the filter drops, or
    none, with any version and revision. The filter comes before the pin,
    so no assay that it drops can end the run.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        The request, and the answers of upstream.
    """
    kind = draw(st.sampled_from(("exclude", "include")))
    listed = utf8_sorted(draw(st.lists(st.sampled_from(DSNS), min_size=1, max_size=2)))
    others = [dsn for dsn in DSNS if dsn not in listed]
    answers: Answers = {}
    for aid in AID_POOL:
        status = draw(st.sampled_from(PUBCHEM_STATUSES))
        answer: dict[str, object] = {"status": status}
        if status == "returned":
            kept = draw(st.booleans())
            dropping = listed if kind == "exclude" else [*others, *NO_DSN]
            keeping = [*others, *NO_DSN] if kind == "exclude" else listed
            pins = st.sampled_from(PINS if kept else (*PINS, *BAD_PINS))
            answer |= {
                "dsn": draw(st.sampled_from(keeping if kept else dropping)),
                "version": draw(pins),
                "revision": draw(pins),
            }
        answers[aid] = answer
    request: dict[str, object] = {
        "ids": None,
        "window": None,
        "linked": None,
        "assays": draw(st.permutations(AID_POOL)),
        "sources": {
            "exclude": listed if kind == "exclude" else None,
            "include": listed if kind == "include" else None,
        },
    }
    return request, {"compounds": {}, "assays": answers}


@given(filtered_assays())
def test_pubchem_filter_comes_before_the_pin(case: PubchemCase) -> None:
    """Both drop an assay by its source before they need its version and revision."""
    request, upstream = case
    found = agree(
        lambda: product_pubchem_accounting(request, upstream),
        lambda: oracle_pubchem_accounting(request, upstream),
        ACCEPTED,
    )
    assays = cast("dict[str, dict[str, list[dict[str, str]]]]", found.result)["assays"]
    for entry in assays["missing"]:
        event(f"assays.missing: {entry['reason']}")


UPSTREAM_FAILURE = {"outcome": "upstream_failure"}
"""The result of an accounting from which no lock can be made, as the vector
file writes it: an upstream failure, which is no error condition."""


def upstream_failure(
    failure: type[Exception], call: Callable[[], dict[str, object]]
) -> dict[str, object]:
    """Run one side's accounting, and give an upstream failure as a result.

    Args:
        failure: The exception by which that side reports an upstream
            failure.
        call: The accounting.

    Returns:
        The accounting, or `UPSTREAM_FAILURE`.
    """
    try:
        return call()
    except failure:
        return dict(UPSTREAM_FAILURE)


type PartOptions = dict[str, dict[str, object] | None]
"""The `headings` and `compounds` members of a `pubchem` selection's options,
in the form of a lock, without the whole-heading part's `missing` list."""


@st.composite
def part_options(draw: st.DrawFn, *, whole: bool = False) -> PartOptions:
    """Draw the whole-heading part and the named-compound part of a selection.

    Args:
        draw: Hypothesis's draw function.
        whole: Whether the selection must have whole headings.

    Returns:
        The two parts, at least one of them, in the form of a lock.
    """
    headings = None
    if whole or draw(st.booleans()):
        entries = draw(heading_entries(min_size=1))
        headings = {"entries": entries, "linked_compounds": draw(st.booleans())}
    compounds = None
    if headings is None or draw(st.booleans()):
        every = draw(st.booleans())
        compounds = {
            "all_headings": every,
            "headings": [] if every else draw(heading_entries()),
        }
    return {"headings": headings, "compounds": compounds}


def entries_of(options: PartOptions) -> list[dict[str, object]]:
    """List the heading entries of both parts.

    Args:
        options: The two parts.

    Returns:
        The entries of the whole-heading part, then those of the named-compound
        part.
    """
    headings, compounds = options["headings"] or {}, options["compounds"] or {}
    return [
        *cast("list[dict[str, object]]", headings.get("entries", [])),
        *cast("list[dict[str, object]]", compounds.get("headings", [])),
    ]


@st.composite
def listed_headings(
    draw: st.DrawFn, entries: list[dict[str, object]]
) -> list[dict[str, str]]:
    """Draw PubChem's list of headings, which holds the headings of some entries.

    Args:
        draw: Hypothesis's draw function.
        entries: Heading entries that the list must hold.

    Returns:
        The listed headings, each with its heading type, in random order: the
        headings of `entries` as `Compound`, the complete variants of some,
        and others of either type.
    """
    listed = {(str(entry["heading"]), "Compound") for entry in entries}
    # Sorted, because a set of string pairs iterates in hash order, which Python
    # seeds anew in each process, and the draw from `variants` would follow it.
    variants = [(f"{heading} (Complete)", "Compound") for heading, _ in sorted(listed)]
    if variants:
        listed |= set(draw(st.lists(st.sampled_from(variants))))
    pairs = st.tuples(st.sampled_from(PUBCHEM_HEADINGS), st.sampled_from(HEADING_TYPES))
    listed |= set(draw(st.lists(pairs, max_size=8)))
    return [
        {"heading": heading, "heading_type": heading_type}
        for heading, heading_type in draw(st.permutations(sorted(listed)))
    ]


def product_parts(
    options: PartOptions,
) -> tuple[WholeHeadings | None, CompoundsPart | None]:
    """Read the two parts in provsnap's models.

    Args:
        options: The two parts.

    Returns:
        The whole-heading part and the named-compound part, or `None` for each
        that the selection lacks.
    """
    headings, compounds = options["headings"], options["compounds"]
    return (
        None if headings is None else WholeHeadings.model_validate(headings),
        None if compounds is None else CompoundsPart.model_validate(compounds),
    )


# Each fault gets examples of its own, so that the gate reaches all of them.
@pytest.mark.parametrize("fault", ["none", "unknown heading"])
@given(data=st.data())
def test_pubchem_headings_read_agree(fault: str, data: st.DataObject) -> None:
    """Both read the same headings and variants, or reject an unlisted heading alike."""
    options = data.draw(part_options(whole=fault != "none"))
    entries = entries_of(options)
    listed = data.draw(listed_headings(entries))
    code = ACCEPTED
    if fault != "none":
        # The list lacks one entry's heading of the type Compound, and may hold
        # it under another type.
        lost = data.draw(st.sampled_from(entries))["heading"]
        listed = [
            item
            for item in listed
            if (item["heading"], item["heading_type"]) != (lost, "Compound")
        ]
        code = "recipe.invalid_selection"
    agree(
        lambda: headings_read(
            *product_parts(options), [Heading.model_validate(h) for h in listed]
        ).value(),
        lambda: pubchem_headings_read(options, listed),
        code,
    )


DISPLAY_NAMES = {row["dsn"]: row["name"] for row in SOURCE_TABLE}
"""The display name of each DSN of the source table."""


@st.composite
def annotations(
    draw: st.DrawFn, entries: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Draw the annotations that upstream holds, some of them more than once.

    Args:
        draw: Hypothesis's draw function.
        entries: The heading entries of a selection, whose headings and
            complete variants most annotations stand under, and whose sources
            most annotations name.

    Returns:
        Annotations of listed and unlisted headings of either type, each with
        the display name of its source, which may be in the source table or
        not, the license that the registry gives it, and the compounds that it
        links. Each also has the other hashed values of its record and its
        license keys. Annotation IDs repeat. Some annotations come again as copies
        that link other compounds, and some of those disagree in their
        source, a hashed value, or their license keys.
    """

    def near(member: str, others: tuple[str, ...]) -> st.SearchStrategy[str]:
        # A value that some entry names, as often as any other.
        named: list[str]
        if member == "heading":
            named = [str(entry["heading"]) for entry in entries]
            named += [heading + " (Complete)" for heading in named]
        elif member == "sources":
            named = [
                DISPLAY_NAMES[dsn]
                for entry in entries
                for found in cast(
                    "dict[str, list[str] | None]", entry["sources"]
                ).values()
                for dsn in found or []
            ]
        else:
            named = [
                value
                for entry in entries
                for value in cast("list[str] | None", entry[member]) or []
            ]
        return st.one_of(st.sampled_from(named or others), st.sampled_from(others))

    licenses = (*ANNOTATION_LABELS, *OTHER_LICENSES)
    held = draw(
        st.lists(
            st.fixed_dictionaries(
                {
                    "anid": st.integers(1, 6),
                    "heading": near("heading", PUBCHEM_HEADINGS),
                    "heading_type": st.sampled_from(("Compound", *HEADING_TYPES)),
                    "source_name": near("sources", SOURCE_NAMES),
                    "license": near("labels", licenses),
                    "cids": st.lists(st.sampled_from(LINKED_POOL), max_size=3),
                    "hashed": HASHED,
                    "license_keys": st.lists(LICENSE_KEYS, min_size=1, max_size=2),
                }
            ),
            min_size=1,
            max_size=10,
        )
    )
    copies = []
    for annotation in held:
        if draw(st.integers(0, 2)):
            continue
        copy = {**annotation, "cids": draw(st.lists(st.sampled_from(LINKED_POOL)))}
        change = draw(st.sampled_from(tuple(COPY_CHANGES)))
        COPY_CHANGES[change](draw, copy, licenses)
        copies.append(copy)
    return draw(st.permutations([*held, *copies]))


HASHED_VALUES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-2, 2),
    st.sampled_from((0.5, -2.5, 1e-07, 1.0, -2.0, "", "a", "a ", "\u00e9")),
    st.lists(st.integers(0, 2), max_size=2),
)
"""Hashed values of an annotation's record, among them floats equal to integers,
which copies compare by canonical JSON, so `1` and `1.0` are one value."""

HASHED = st.dictionaries(
    st.sampled_from(("_public_on", "heading", "payload", "score")),
    HASHED_VALUES,
    max_size=3,
)
"""The other hashed values of an annotation's record, by column."""

LICENSE_KEYS = st.fixed_dictionaries(
    {
        "license_note": st.sampled_from((None, "CC-BY-4.0", " CC-BY-4.0 ", "")),
        "source_name": st.sampled_from((None, *DSNS)),
    }
)
"""License keys of an annotation: a DSN or null for its source, and a note."""


def _reordered(draw: st.DrawFn, copy: dict[str, object], _: tuple[str, ...]) -> None:
    # The same keys in another order, members reversed, and one key twice.
    keys = [
        dict(reversed(cast("dict[str, object]", key).items()))
        for key in cast("list[object]", copy["license_keys"])
    ]
    keys += draw(st.lists(st.sampled_from(keys), max_size=1))
    copy["license_keys"] = draw(st.permutations(keys))
    copy["hashed"] = dict(reversed(cast("dict[str, object]", copy["hashed"]).items()))


def _other_license(
    draw: st.DrawFn, copy: dict[str, object], licenses: tuple[str, ...]
) -> None:
    # Another license from the same keys: the license is not compared.
    copy["license"] = draw(st.sampled_from(licenses))


def _other_source(draw: st.DrawFn, copy: dict[str, object], _: tuple[str, ...]) -> None:
    copy["source_name"] = draw(st.sampled_from(SOURCE_NAMES))


def _other_hashed(draw: st.DrawFn, copy: dict[str, object], _: tuple[str, ...]) -> None:
    # One hashed value changed, added, or dropped.
    hashed = dict(cast("dict[str, object]", copy["hashed"]))
    column = draw(st.sampled_from(("_public_on", "heading", "payload", "score")))
    if column in hashed and draw(st.booleans()):
        del hashed[column]
    else:
        hashed[column] = draw(HASHED_VALUES)
    copy["hashed"] = hashed


def _other_keys(draw: st.DrawFn, copy: dict[str, object], _: tuple[str, ...]) -> None:
    # One key changed, added, or dropped; a note that differs by a space too.
    keys: list[dict[str, object]] = [
        dict(key) for key in cast("list[dict[str, object]]", copy["license_keys"])
    ]
    if len(keys) > 1 and draw(st.booleans()):
        keys.pop()
    elif draw(st.booleans()):
        added: dict[str, object] = {**draw(LICENSE_KEYS)}
        keys.append(added)
    else:
        keys[0]["license_note"] = draw(
            st.sampled_from((None, "CC-BY-4.0", " CC-BY-4.0 "))
        )
    copy["license_keys"] = keys


type CopyChange = Callable[[st.DrawFn, dict[str, object], tuple[str, ...]], None]

COPY_CHANGES: dict[str, CopyChange] = {
    "the same": lambda *_: None,
    "keys in another order": _reordered,
    "another license": _other_license,
    "another source": _other_source,
    "another hashed value": _other_hashed,
    "other license keys": _other_keys,
}
"""How a copy of an annotation differs from it, besides the compounds it links.
The first three leave the copies agreeing, and the others may not."""


def _agreement(annotation: dict[str, object]) -> tuple[object, ...]:
    # What copies must agree in, for drawing the outcome to expect: the source,
    # the hashed values, and the set of license keys, each as sorted JSON.
    keys = cast("list[object]", annotation["license_keys"])
    return (
        annotation["source_name"],
        json.dumps(annotation["hashed"], sort_keys=True),
        frozenset(json.dumps(key, sort_keys=True) for key in keys),
    )


def copies_disagree(held: list[dict[str, object]]) -> bool:
    """Tell whether two copies of one annotation may disagree.

    Args:
        held: The annotations that upstream holds.

    Returns:
        Whether two with one annotation ID, heading, and heading type differ in
        their source name, a hashed value, or their license keys, which
        `record.duplicate_id` rejects when the parts read both.
    """
    seen: dict[tuple[object, ...], set[tuple[object, ...]]] = {}
    for annotation in held:
        key = (annotation["anid"], annotation["heading"], annotation["heading_type"])
        seen.setdefault(key, set()).add(_agreement(annotation))
    return any(len(values) > 1 for values in seen.values())


@given(st.data())
def test_pubchem_selections_agree(data: st.DataObject) -> None:
    """Both select the same annotations, links, and linked compounds, or reject alike.

    Copies of one annotation that disagree are `record.duplicate_id` when the
    parts read both, so either outcome may follow from such copies, and both
    sides must give the same one.
    """
    options = data.draw(part_options())
    entries = entries_of(options)
    listed = data.draw(listed_headings(entries))
    held = data.draw(annotations(entries))
    table = [dict(row) for row in SOURCE_TABLE]
    selected = None
    if options["compounds"] is not None:
        selected = data.draw(st.lists(st.sampled_from(CID_POOL), unique=True))
    disagree = copies_disagree(held)
    expected = ACCEPTED
    if disagree:
        expected = frozenset({ACCEPTED, "record.duplicate_id"})
    upstream = Upstream.model_validate({"headings": listed, "sources": table})
    found = agree(
        lambda: select_annotations(
            *product_parts(options),
            selected,
            [Annotation.model_validate(a) for a in held],
            upstream,
        ).value(),
        lambda: pubchem_selected(options, selected, held, listed, table),
        expected,
    )
    if found.code != ACCEPTED:
        event("copies that disagree, rejected")
        return
    chosen = cast("dict[str, list[object]]", found.result)["annotations"]
    event("annotations selected" if chosen else "no annotation selected")
    if disagree:
        event("copies that disagree, not both read")


@st.composite
def copies_of(
    draw: st.DrawFn, first: dict[str, object], change: str, licenses: tuple[str, ...]
) -> dict[str, object]:
    """Draw a copy of an annotation, changed in one way.

    Args:
        draw: Hypothesis's draw function.
        first: The annotation.
        change: A change of `COPY_CHANGES`.
        licenses: The licenses that a registry may give.

    Returns:
        The copy, which links the named compound `10`, another, or none.
    """
    copy: dict[str, object] = {
        **first,
        "cids": draw(st.sampled_from((["10"], ["2244"], []))),
    }
    COPY_CHANGES[change](draw, copy, licenses)
    return copy


# Each way that a copy can differ gets examples of its own, on both paths.
@pytest.mark.parametrize("path", ["whole heading", "named compound"])
@pytest.mark.parametrize("change", tuple(COPY_CHANGES))
@given(data=st.data())
def test_pubchem_copies_agree(path: str, change: str, data: st.DataObject) -> None:
    """Both merge two copies of one annotation that the parts read, or reject them.

    The whole-heading part reads every copy under its heading. The
    named-compound part reads a copy only when that copy links a selected
    named compound, so a copy that links none is not compared.
    """
    heading = data.draw(st.sampled_from(PUBCHEM_HEADINGS))
    listed = [{"heading": heading, "heading_type": "Compound"}]
    entry: dict[str, object] = {
        "heading": heading,
        "heading_type": "Compound",
        "sources": {"exclude": None, "include": None},
        "labels": None,
    }
    whole: dict[str, object] = {
        "entries": [entry],
        "linked_compounds": data.draw(st.booleans()),
    }
    named: dict[str, object] = {"all_headings": True, "headings": []}
    options: PartOptions = {
        "headings": whole if path == "whole heading" else None,
        "compounds": named if path == "named compound" else None,
    }
    selected = None if path == "whole heading" else ["10"]
    licenses = (*ANNOTATION_LABELS, *OTHER_LICENSES)
    first = data.draw(
        st.fixed_dictionaries(
            {
                "anid": st.just(1),
                "heading": st.just(heading),
                "heading_type": st.just("Compound"),
                "source_name": st.sampled_from(SOURCE_NAMES),
                "license": st.sampled_from(licenses),
                "cids": st.just(["10"]),
                "hashed": HASHED,
                "license_keys": st.lists(LICENSE_KEYS, min_size=1, max_size=2),
            }
        )
    )
    copy = data.draw(copies_of(first, change, licenses))
    held = data.draw(st.permutations([first, copy]))
    read = path == "whole heading" or "10" in cast("list[str]", copy["cids"])
    differ = _agreement(first) != _agreement(copy)
    expected = "record.duplicate_id" if read and differ else ACCEPTED
    table = [dict(row) for row in SOURCE_TABLE]
    upstream = Upstream.model_validate({"headings": listed, "sources": table})
    found = agree(
        lambda: select_annotations(
            *product_parts(options),
            selected,
            [Annotation.model_validate(a) for a in held],
            upstream,
        ).value(),
        lambda: pubchem_selected(options, selected, held, listed, table),
        expected,
    )
    event(f"{found.code}{'' if read else ', a copy not read'}")
