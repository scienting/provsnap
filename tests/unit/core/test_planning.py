# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for a run's plans and the accounting of IDs, `provsnap._core.planning`.

The plans of a run are checked before any planned request is sent: against
each host's request ceiling and each plan's byte ceiling (ADR 0062), and for
a URL planned twice. The accounting puts every requested ID in `select.ids`
with a record that answers it or in `select.missing` with its reason ("`select`"
in the lock specification). A defect of a plugin is `plugin.invalid`, and the
same of a built-in adapter is an `InternalError` (ADR 0031). The tests open no
file.
"""

import dataclasses
from typing import override

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.adapters import (
    AdapterDeclarations,
    Ceilings,
    ColumnRole,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    ResponseClass,
    SelectionRule,
    check_declarations,
)
from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.dates import Excluded
from provsnap._core.errors import (
    InternalError,
    PlanOverCeilingError,
    PluginInvalidError,
    UsageError,
)
from provsnap._core.filters import SourceFilter
from provsnap._core.model import freeze_object
from provsnap._core.planning import (
    SourcePlan,
    account_requested,
    adapter_defect,
    check_plans,
    run_ceilings,
)
from provsnap._core.pubchem import (
    PubchemRequest,
    account_pubchem,
)
from provsnap._core.recipe import Bounds, NormalizedSource
from provsnap._core.selection import MissingReason, Pin

HOST = "https://fixtures.provsnap.invalid"
OTHER = "https://localhost:8443"
SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
    ]
)
ROLES = {
    "_id": ColumnRole(role="key"),
    "_public_on": ColumnRole(
        role="date.public", basis="first_public", bound="exact", accession=True
    ),
}


def declarations(
    source_id: str = "demo",
    hosts: tuple[str, ...] = (HOST,),
    *,
    ceiling: int = 3,
    max_bytes: int = 100,
) -> AdapterDeclarations:
    """Declare an adapter with one record set and the same ceiling for each host.

    Args:
        source_id: The adapter's source ID.
        hosts: Its hosts.
        ceiling: The request ceiling of each host.
        max_bytes: Its byte ceiling.

    Returns:
        The checked declarations.
    """
    attributes = {
        "id": source_id,
        "hosts": hosts,
        "normalize_version": 1,
        "record_sets": {
            f"{source_id}.items": RecordSetDeclaration(
                schema=SCHEMA,
                roles=ROLES,
                hashed=frozenset(SCHEMA.names),
                id_prefix=f"{source_id}.item",
                tier="exact",
                inputs="listed",
                selected_by="item",
            )
        },
        "selection": SelectionRule(
            parts=frozenset({"ids", "record_sets"}),
            id_pattern="^[a-z0-9]{4}$",
            default_record_sets=frozenset({"items"}),
        ),
        "ceilings": Ceilings(
            max_requests=dict.fromkeys(hosts, ceiling), max_bytes=max_bytes
        ),
    }
    return check_declarations(type("Demo", (), attributes))


def source(
    source_id: str = "demo",
    ids: tuple[str, ...] | None = ("a001", "b002", "c003"),
    window: Bounds | None = None,
) -> NormalizedSource:
    """Build a normalized source.

    Args:
        source_id: Its source ID.
        ids: Its requested IDs, sorted, or `None`.
        window: Its window, or `None`.

    Returns:
        The source.
    """
    return NormalizedSource(
        id=source_id,
        as_of=None,
        release=None,
        ids=ids,
        record_sets=("items",),
        window=window,
        options=freeze_object({}),
    )


def request(path: str, size: int | None = None, *, file: bool = True) -> PlannedRequest:
    """Build a planned request whose URL is the path on `HOST`.

    Args:
        path: The URL's path, after `/`.
        size: The declared size.
        file: Whether the response is a file download, or else an API one.

    Returns:
        The request.
    """
    kind = ResponseClass.FILE if file else ResponseClass.API
    return PlannedRequest(
        url=f"{HOST}/{path}", response_class=kind, normalized=True, size=size
    )


def planned(  # noqa: PLR0913 - the plan's parts, each a keyword with a default
    *paths: str,
    source_id: str = "demo",
    origin: str = HOST,
    declared: AdapterDeclarations | None = None,
    sizes: tuple[int | None, ...] = (),
    missing: dict[str, MissingReason] | None = None,
    selected: NormalizedSource | None = None,
) -> SourcePlan:
    """Build one source's plan of file requests, all to one origin.

    Args:
        *paths: The path of each request; the canonical URL is the origin and
            the path.
        source_id: The source ID.
        origin: The origin that the caller computed for every request.
        declared: The adapter's declarations; by default one for the source
            with `HOST`.
        sizes: The declared size of each request; none by default.
        missing: The plan's missing IDs.
        selected: The normalized source; by default one for the source ID.

    Returns:
        The source's plan.
    """
    sizes = sizes or (None,) * len(paths)
    requests = tuple(
        request(path, size) for path, size in zip(paths, sizes, strict=True)
    )
    return SourcePlan(
        source=selected or source(source_id),
        declarations=declared or declarations(source_id),
        plan=Plan(requests=requests, missing=missing or {}),
        origins=(origin,) * len(paths),
        urls=tuple(f"{origin}/{path}" for path in paths),
    )


def test_plans_within_their_ceilings_give_each_host_its_ceiling() -> None:
    """The result is each declared host's ceiling, the lower of two, for the client."""
    two = declarations("other", (OTHER, HOST), ceiling=5)
    ceilings = check_plans(
        [
            planned("a", "b", "c"),
            planned("d", source_id="other", origin=OTHER, declared=two),
        ]
    )
    assert dict(ceilings) == {HOST: 3, OTHER: 5}
    assert list(ceilings) == [HOST, OTHER]


def test_no_plan_gives_no_ceiling() -> None:
    """A run with no source plans nothing."""
    assert dict(check_plans([])) == {}


def test_requests_over_a_hosts_ceiling_are_refused() -> None:
    """The message names the host, its count, and its ceiling."""
    message = (
        f"the plans exceed their ceilings: {HOST} would get 4 requests, 4 planned"
        " and 0 sent while planning, over its ceiling of 3"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans([planned("a", "b", "c", "d")])


def test_a_hosts_requests_are_counted_across_the_run() -> None:
    """Two plans to one host count together, toward the lower ceiling."""
    loose = declarations("other", ceiling=10)
    plans = [planned("a", "b"), planned("c", "d", source_id="other", declared=loose)]
    message = (
        f"the plans exceed their ceilings: {HOST} would get 4 requests, 4 planned"
        " and 0 sent while planning, over its ceiling of 3"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans(plans)


def test_the_run_can_raise_or_lower_a_hosts_ceiling() -> None:
    """A ceiling that the run sets replaces the declared one, either way."""
    plans = [planned("a", "b", "c", "d")]
    assert dict(check_plans(plans, max_requests={HOST: 4})) == {HOST: 4}
    message = (
        f"the plans exceed their ceilings: {HOST} would get 1 request, 1 planned"
        " and 0 sent while planning, over its ceiling of 0"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans([planned("a")], max_requests={HOST: 0})


def test_a_run_gives_its_client_each_hosts_ceiling_before_it_plans() -> None:
    """The lower of two declared ceilings, or the run's, sorted by host."""
    two = declarations("other", (OTHER, HOST), ceiling=5)
    ceilings = run_ceilings([two, declarations()])
    assert dict(ceilings) == {HOST: 3, OTHER: 5}
    assert list(ceilings) == [HOST, OTHER]
    ceilings = run_ceilings([two, declarations()], max_requests={OTHER: 7, HOST: 4})
    assert dict(ceilings) == {HOST: 4, OTHER: 7}
    assert list(ceilings) == [HOST, OTHER]
    with pytest.raises(TypeError):
        untyped(ceilings)[HOST] = 1
    assert dict(run_ceilings([])) == {}


def test_a_ceiling_for_a_host_that_no_adapter_of_the_run_declares_is_refused() -> None:
    """The run's ceilings are checked before its client is built."""
    message = (
        f"a request ceiling is set for {OTHER!r}, which no adapter of the run declares"
    )
    with raises_exactly(UsageError, message):
        run_ceilings([declarations()], max_requests={OTHER: 1})
    message = f"a request ceiling is an integer from 0 to {MAX_INTEGER}"
    with raises_exactly(UsageError, message):
        run_ceilings([declarations()], max_requests=untyped({HOST: -1}))


def test_requests_sent_while_planning_count_toward_the_ceiling() -> None:
    """Planned requests that fit the ceiling alone are refused with those sent."""
    plans = [planned("a", "b", "c")]
    assert dict(check_plans(plans)) == {HOST: 3}
    assert dict(check_plans(plans, sent={HOST: 0})) == {HOST: 3}
    assert dict(check_plans([planned("a", "b")], sent={HOST: 1})) == {HOST: 3}
    message = (
        f"the plans exceed their ceilings: {HOST} would get 4 requests, 3 planned"
        " and 1 sent while planning, over its ceiling of 3"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans(plans, sent={HOST: 1})


def test_a_host_with_no_planned_request_counts_the_requests_sent_to_it() -> None:
    """Requests sent alone are within the ceiling, or named over it."""
    elsewhere = [planned("a", origin=OTHER)]
    assert dict(check_plans(elsewhere, sent={HOST: 3})) == {HOST: 3}
    message = (
        f"the plans exceed their ceilings: {HOST} would get 1 request, 0 planned"
        " and 1 sent while planning, over its ceiling of 0"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans(elsewhere, max_requests={HOST: 0}, sent={HOST: 1})


@pytest.mark.parametrize(
    "sent",
    [{OTHER: 1}, {HOST: -1}, {HOST: MAX_INTEGER + 1}, {HOST: True}, {HOST: 1.0}],
    ids=repr,
)
def test_requests_sent_are_a_count_for_each_host_of_the_run(
    sent: dict[str, object],
) -> None:
    """The client counts only the hosts of the run, each from 0 to 2^53 - 1."""
    message = "the requests sent while planning are a count for each host of the run"
    with raises_exactly(InternalError, message):
        check_plans([planned("a")], sent=untyped(sent))


def test_a_request_to_a_host_its_adapter_does_not_declare_is_not_counted() -> None:
    """The adapter's context refuses it before it is sent."""
    plan = planned("a", "b", "c", "d", origin=OTHER, sizes=(10**6,) * 4)
    assert dict(check_plans([plan], max_bytes=4 * 10**6)) == {HOST: 3}


def test_a_request_to_another_adapters_host_counts_toward_neither() -> None:
    """A host counts the requests of the adapters that declare it."""
    other = declarations("other", (OTHER,), ceiling=1)
    plans = [
        planned("a", "b", "c", "d", origin=OTHER),
        planned("e", source_id="other", origin=OTHER, declared=other),
    ]
    assert dict(check_plans(plans)) == {HOST: 3, OTHER: 1}


def test_a_plans_file_bytes_over_its_ceiling_are_refused() -> None:
    """Only the declared sizes of file requests count; an unknown size counts 0."""
    requests = (
        request("a", 60),
        request("b", None),
        request("c", 10**6, file=False),
        request("d", 41),
    )
    plan = SourcePlan(
        source=source(),
        declarations=declarations(ceiling=10),
        plan=Plan(requests=requests, missing={}),
        origins=(HOST,) * 4,
        urls=tuple(f"{HOST}/{path}" for path in "abcd"),
    )
    message = (
        "the plans exceed their ceilings: the plan of demo declares 101 bytes of"
        " files, over its ceiling of 100"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans([plan])
    assert dict(check_plans([plan], max_bytes=101)) == {HOST: 10}


def test_a_byte_ceiling_that_the_run_sets_applies_to_every_plan() -> None:
    """Each plan is held to the run's byte ceiling, in place of its own."""
    big = declarations("other", (OTHER,), max_bytes=10**6)
    plans = [
        planned("a", sizes=(50,)),
        planned("b", source_id="other", origin=OTHER, declared=big, sizes=(60,)),
    ]
    message = (
        "the plans exceed their ceilings: the plan of other declares 60 bytes of"
        " files, over its ceiling of 55"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans(plans, max_bytes=55)
    assert dict(check_plans(plans, max_bytes=60)) == {HOST: 3, OTHER: 3}


def test_every_ceiling_passed_is_named_hosts_first() -> None:
    """Hosts sorted, then plans by source ID."""
    other = declarations("other", (OTHER,), ceiling=1, max_bytes=1)
    plans = [
        planned(
            "x", "y", source_id="other", origin=OTHER, declared=other, sizes=(1, 1)
        ),
        planned("a", "b", "c", "d", sizes=(100, 1, 0, 0)),
    ]
    message = (
        f"the plans exceed their ceilings: {HOST} would get 4 requests, 4 planned"
        f" and 0 sent while planning, over its ceiling of 3; {OTHER} would get 2"
        " requests, 2 planned and 0 sent while planning, over its ceiling of 1;"
        " the plan of demo declares 101 bytes of files, over its ceiling of 100;"
        " the plan of other declares 2 bytes of files, over its ceiling of 1"
    )
    with raises_exactly(PlanOverCeilingError, message):
        check_plans(plans)


@pytest.mark.parametrize("ceiling", [-1, MAX_INTEGER + 1, True, 1.0, "3"], ids=repr)
def test_a_request_ceiling_that_is_not_a_count_is_refused(ceiling: object) -> None:
    """A ceiling is an integer from 0 to 2^53 - 1."""
    message = f"a request ceiling is an integer from 0 to {MAX_INTEGER}"
    with raises_exactly(UsageError, message):
        check_plans([planned("a")], max_requests=untyped({HOST: ceiling}))


def test_the_largest_ceiling_is_taken() -> None:
    """2^53 - 1 is a count."""
    ceilings = check_plans([planned("a")], max_requests={HOST: MAX_INTEGER})
    assert dict(ceilings) == {HOST: MAX_INTEGER}
    assert dict(check_plans([planned("a")], max_bytes=MAX_INTEGER)) == {HOST: 3}


def test_a_request_ceiling_for_an_undeclared_host_is_refused() -> None:
    """A ceiling the run sets names a host that an adapter of the run declares."""
    message = (
        f"a request ceiling is set for {OTHER!r}, which no adapter of the run declares"
    )
    with raises_exactly(UsageError, message):
        check_plans([planned("a")], max_requests={HOST: 5, OTHER: 5})


@pytest.mark.parametrize("ceiling", [-1, MAX_INTEGER + 1, False, "1"], ids=repr)
def test_a_byte_ceiling_that_is_not_a_count_is_refused(ceiling: object) -> None:
    """A byte ceiling is an integer from 0 to 2^53 - 1."""
    message = f"a byte ceiling is an integer from 0 to {MAX_INTEGER}"
    with raises_exactly(UsageError, message):
        check_plans([planned("a")], max_bytes=untyped(ceiling))


def test_a_plan_with_one_url_twice_is_refused() -> None:
    """Its message names the source and the two requests, never the URL."""
    message = "the plan of demo requests one URL twice: requests 0 and 2"
    with raises_exactly(PluginInvalidError, message):
        check_plans([planned("a", "b", "a")])


def test_a_built_in_adapters_url_twice_is_a_defect_in_provsnap() -> None:
    """The fixture adapter ships with provsnap."""
    message = "the plan of fixture requests one URL twice: requests 1 and 2"
    with raises_exactly(InternalError, message):
        check_plans([planned("a", "b", "b", source_id="fixture")])


def test_two_plans_with_one_url_are_refused() -> None:
    """Two adapters that declare one host may not both plan one URL."""
    message = (
        "the plans of demo and other request one URL: request 1 of demo and"
        " request 0 of other"
    )
    with raises_exactly(PluginInvalidError, message):
        check_plans([planned("b", source_id="other"), planned("a", "b")])


@pytest.mark.parametrize(
    ("first", "second"),
    [("fixture", "zeta"), ("demo", "fixture")],
    ids=["plugin-second", "plugin-first"],
)
def test_one_url_of_a_plugin_and_a_built_in_adapter_is_the_plugins_defect(
    first: str, second: str
) -> None:
    """Whichever of the two plans comes first, the plugin is at fault."""
    message = (
        f"the plans of {first} and {second} request one URL: request 0 of {first}"
        f" and request 0 of {second}"
    )
    with raises_exactly(PluginInvalidError, message):
        check_plans([planned("a", source_id=second), planned("a", source_id=first)])


def test_one_url_of_two_built_in_adapters_is_a_defect_in_provsnap() -> None:
    """Two of provsnap's own adapters that share a URL are provsnap's fault."""
    rcsb = dataclasses.replace(declarations("fixture"), id="rcsb")
    plans = [
        planned("a", source_id="rcsb", declared=rcsb),
        planned("a", source_id="fixture"),
    ]
    message = (
        "the plans of fixture and rcsb request one URL: request 0 of fixture and"
        " request 0 of rcsb"
    )
    with raises_exactly(InternalError, message):
        check_plans(plans)


@pytest.mark.parametrize(
    ("missing", "ids", "message"),
    [
        (
            {"d004": "removed"},
            ("a001",),
            (
                "the plan of fixture reports a missing ID that its selection does"
                " not request"
            ),
        ),
        (
            {"a b": "removed"},
            None,
            (
                "the plan of fixture reports a missing ID that is not 1 to 255"
                " printable ASCII characters with no space"
            ),
        ),
        (
            {"a001": "outside_window"},
            ("a001",),
            (
                "the plan of fixture reports an ID outside a window, and its"
                " selection has none"
            ),
        ),
    ],
    ids=["unrequested", "not-a-lock-id", "window"],
)
def test_a_built_in_adapters_missing_ids_are_a_defect_in_provsnap(
    missing: dict[str, MissingReason], ids: tuple[str, ...] | None, message: str
) -> None:
    """The fixture adapter's plan is provsnap's."""
    fixture = source("fixture", ids=ids)
    with raises_exactly(InternalError, message):
        check_plans(
            [planned("a", source_id="fixture", missing=missing, selected=fixture)]
        )


@pytest.mark.parametrize(
    ("sources", "error"),
    [
        (("demo",), PluginInvalidError),
        (("fixture",), InternalError),
        (("fixture", "rcsb"), InternalError),
        (("fixture", "demo"), PluginInvalidError),
        (("demo", "fixture"), PluginInvalidError),
    ],
)
def test_a_defect_is_a_plugins_when_any_adapter_is_a_plugin(
    sources: tuple[str, ...], error: type[Exception]
) -> None:
    """Only provsnap's own adapters together make a defect in provsnap."""
    defect = adapter_defect("what is wrong", *sources)
    assert type(defect) is error
    assert str(defect) == "what is wrong"


def test_the_urls_are_compared_as_the_caller_gives_them() -> None:
    """Two requests with one canonical URL are one URL."""
    plan = SourcePlan(
        source=source(),
        declarations=declarations(),
        plan=Plan(requests=(request("A"), request("a")), missing={}),
        origins=(HOST, HOST),
        urls=(f"{HOST}/a", f"{HOST}/a"),
    )
    message = "the plan of demo requests one URL twice: requests 0 and 1"
    with raises_exactly(PluginInvalidError, message):
        check_plans([plan])


def test_a_url_twice_is_refused_before_the_ceilings() -> None:
    """An adapter's defect is reported over a plan that is too large."""
    message = "the plan of demo requests one URL twice: requests 0 and 4"
    with raises_exactly(PluginInvalidError, message):
        check_plans([planned("a", "b", "c", "d", "a")])


def test_a_ceiling_set_wrongly_is_refused_before_a_defect() -> None:
    """The run's own settings are checked first."""
    message = f"a byte ceiling is an integer from 0 to {MAX_INTEGER}"
    with raises_exactly(UsageError, message):
        check_plans([planned("a", "a")], max_bytes=-1)


def test_one_source_planned_twice_is_misuse() -> None:
    """The engine gives one plan for each source."""
    with raises_exactly(InternalError, "a run's plans name each source once"):
        check_plans([planned("a"), planned("b")])


NOT_A_LOCK_ID = (
    "the plan of demo reports a missing ID that is not 1 to 255 printable ASCII"
    " characters with no space"
)
NO_WINDOW = (
    "the plan of demo reports an ID outside a window, and its selection has none"
)


@pytest.mark.parametrize(
    ("missing", "selected", "message"),
    [
        (
            {"d004": "removed"},
            None,
            "the plan of demo reports a missing ID that its selection does not request",
        ),
        ({"a b": "removed"}, source(ids=None), NOT_A_LOCK_ID),
        ({"a001": "outside_window"}, None, NO_WINDOW),
    ],
)
def test_a_plans_missing_ids_must_fit_its_selection(
    missing: dict[str, MissingReason], selected: NormalizedSource | None, message: str
) -> None:
    """A missing ID is requested, or is a lock's ID, and has a reason that fits."""
    with raises_exactly(PluginInvalidError, message):
        check_plans([planned("a", missing=missing, selected=selected)])


def test_a_plan_may_report_ids_missing_for_every_reason_but_the_window() -> None:
    """`removed`, `not_found`, and `after_pin` fit a selection with no window."""
    missing: dict[str, MissingReason] = {
        "a001": "removed",
        "b002": "not_found",
        "c003": "after_pin",
    }
    assert dict(check_plans([planned("a", missing=missing)])) == {HOST: 3}


def test_a_window_allows_outside_window() -> None:
    """A selection with a window can have IDs outside it."""
    windowed = source(window=Bounds(since="2020-01-01", before=None))
    missing: dict[str, MissingReason] = {"a001": "outside_window"}
    plans = [planned("a", missing=missing, selected=windowed)]
    assert dict(check_plans(plans)) == {HOST: 3}


@pytest.mark.parametrize(
    "changes",
    [
        {"source": None},
        {"declarations": None},
        {"plan": None},
        {"origins": (HOST, HOST)},
        {"urls": ()},
        {"origins": [HOST]},
        {"urls": (b"https://fixtures.provsnap.invalid/a",)},
    ],
    ids=["source", "declarations", "plan", "origins", "urls", "list", "bytes"],
)
def test_a_source_plans_parts_must_belong_together(changes: dict[str, object]) -> None:
    """The caller gives one origin and one URL for each request."""
    fields: dict[str, object] = {
        "source": source(),
        "declarations": declarations(),
        "plan": Plan(requests=(request("a"),), missing={}),
        "origins": (HOST,),
        "urls": (f"{HOST}/a",),
    }
    fields.update(changes)
    if changes.keys() & {"source", "declarations", "plan"}:
        message = "a source's plan holds its source, its declarations, and its plan"
    else:
        message = (
            "the plan of demo is given one origin and one URL for each of its requests"
        )
    with raises_exactly(InternalError, message):
        SourcePlan(**untyped(fields))


def test_a_source_plan_is_not_hashable() -> None:
    """It says so, rather than raising from a hash over its plan."""
    value = planned("a")
    assert type(value).__hash__ is None
    with pytest.raises(TypeError):
        hash(value)
    assert value == planned("a")


def test_a_source_plan_has_the_declarations_of_its_source() -> None:
    """The source and the adapter name one source."""
    message = "the plan of demo is given the declarations of other"
    with raises_exactly(InternalError, message):
        planned("a", declared=declarations("other"))


def test_requested_ids_are_returned_reported_or_not_found() -> None:
    """A found ID is selected; a reported one keeps its reason; others are not_found."""
    select = account_requested(
        source(ids=("a001", "b002", "c003", "d004")),
        {"b002": "removed", "d004": "after_pin"},
        [None, "a001", None, "a001"],
    )
    assert select == {
        "ids": ["a001", "b002", "c003", "d004"],
        "missing": [
            {"id": "b002", "reason": "removed"},
            {"id": "c003", "reason": "not_found"},
            {"id": "d004", "reason": "after_pin"},
        ],
        "record_sets": ["items"],
        "window": None,
        "options": {},
    }


def test_with_no_id_list_the_plans_missing_ids_are_listed_sorted() -> None:
    """A selection that discovers its IDs lists what its plan reported."""
    select = account_requested(
        source(ids=None),
        {"z": "removed", "m": "not_found"},
        ["q", "r"],
    )
    assert select["ids"] is None
    assert select["missing"] == [
        {"id": "m", "reason": "not_found"},
        {"id": "z", "reason": "removed"},
    ]


def test_every_requested_id_found_leaves_nothing_missing() -> None:
    """All three found: `missing` is empty."""
    select = account_requested(source(), {}, iter(["c003", "b002", "a001"]))
    assert select["missing"] == []


@pytest.mark.parametrize(
    ("missing", "found", "message"),
    [
        (
            {},
            ["a001", 2],
            "a record of demo answers a selection ID with a value that is not a string",
        ),
        (
            {"a001": "removed"},
            ["a001"],
            "a record of demo answers an ID that its plan reports missing",
        ),
        (
            {},
            ["a001", "demo.item:a001"],
            "a record of demo answers an ID that its selection does not request",
        ),
        (
            {"d004": "removed"},
            [],
            "the plan of demo reports a missing ID that its selection does not request",
        ),
        ({"a001": "outside_window"}, [], NO_WINDOW),
    ],
    ids=["not-a-string", "found-and-missing", "unrequested", "missing", "window"],
)
def test_records_that_contradict_the_selection_are_the_adapters_defect(
    missing: dict[str, MissingReason], found: list[object], message: str
) -> None:
    """A value of another type, such as a date or an integer, answers nothing."""
    with raises_exactly(PluginInvalidError, message):
        account_requested(source(), missing, found)


@pytest.mark.parametrize(
    ("missing", "found", "message"),
    [
        (
            {},
            [2],
            (
                "a record of fixture answers a selection ID with a value that is"
                " not a string"
            ),
        ),
        (
            {"a001": "removed"},
            ["a001"],
            "a record of fixture answers an ID that its plan reports missing",
        ),
        (
            {},
            ["d004"],
            "a record of fixture answers an ID that its selection does not request",
        ),
    ],
    ids=["not-a-string", "found-and-missing", "unrequested"],
)
def test_a_built_in_adapters_contradiction_is_a_defect_in_provsnap(
    missing: dict[str, MissingReason], found: list[object], message: str
) -> None:
    """The fixture adapter's records are provsnap's."""
    with raises_exactly(InternalError, message):
        account_requested(source("fixture"), missing, found)


def test_a_plans_missing_ids_are_each_looked_up_once() -> None:
    """The check does not compare a missing ID with every requested ID."""
    comparisons = [0]

    class Counted(str):
        __slots__ = ()
        __hash__ = str.__hash__

        @override
        def __eq__(self, other: object) -> bool:
            comparisons[0] += 1
            return str.__eq__(self, other)

    ids = tuple(f"a{index:03}" for index in range(1000))
    missing = {Counted(one): "removed" for one in ids}
    select = account_requested(source(ids=ids), untyped(missing), [])
    assert len(untyped(select["missing"])) == len(ids)
    assert comparisons[0] <= 4 * len(ids)


def test_with_no_id_list_a_found_id_is_not_also_missing() -> None:
    """A discovered ID with a record is not listed as missing."""
    message = "a record of demo answers an ID that its plan reports missing"
    with raises_exactly(PluginInvalidError, message):
        account_requested(source(ids=None), {"x": "removed"}, ["x"])


def test_with_no_id_list_a_non_string_value_is_a_defect() -> None:
    """The type of a value is checked whether or not IDs are requested."""
    message = (
        "a record of demo answers a selection ID with a value that is not a string"
    )
    with raises_exactly(PluginInvalidError, message):
        account_requested(source(ids=None), {}, [b"x"])


def test_a_source_with_a_window_requires_pin_and_accounts_window_fields() -> None:
    """A windowed source requires a Pin and records closed and excluded."""
    windowed = source(
        ids=("a001", "b002", "c003"),
        window=Bounds(since="2020-01-01", before="2025-01-01"),
    )
    with raises_exactly(
        InternalError,
        "the accounting of a windowed selection requires its resolved pin",
    ):
        account_requested(windowed, {}, [])

    with raises_exactly(
        InternalError, "a selection with no window has no excluded counts"
    ):
        account_requested(source(), {}, [], excluded=Excluded(imprecise=0, undated=0))

    pin = Pin(kind="as_of", as_of="2025-01-01", release="2025-01-01")
    with raises_exactly(
        InternalError, "window excluded counts must be an Excluded or None"
    ):
        account_requested(windowed, {}, [], pin=pin, excluded=untyped(1))

    select = account_requested(
        windowed,
        {"b002": "outside_window", "c003": "removed"},
        ["a001"],
        pin=pin,
        excluded=Excluded(imprecise=1, undated=2),
        accession=True,
    )
    assert select["window"] == {
        "role": "date.public",
        "since": "2020-01-01",
        "before": "2025-01-01",
        "closed": True,
        "excluded": {"imprecise": 1, "undated": 2},
    }
    assert select["missing"] == [
        {"id": "b002", "reason": "outside_window"},
        {"id": "c003", "reason": "removed"},
    ]

    discovered = source(
        ids=None, window=Bounds(since="2020-01-01", before="2025-01-01")
    )
    select_disc = account_requested(
        discovered,
        {"x001": "outside_window", "y002": "removed"},
        ["z003"],
        pin=pin,
        accession=False,
    )
    assert select_disc["window"] == {
        "role": "date.public",
        "since": "2020-01-01",
        "before": "2025-01-01",
        "closed": None,
        "excluded": {"imprecise": 0, "undated": 0},
    }
    assert select_disc["missing"] == [
        {"id": "x001", "reason": "outside_window"},
        {"id": "y002", "reason": "removed"},
    ]


def test_post_requests_with_distinct_bodies_to_one_url_are_distinct() -> None:
    """Two API POST requests to one URL with different bodies pass dedup."""
    req1 = PlannedRequest(
        url=f"{HOST}/graphql",
        response_class=ResponseClass.API,
        normalized=True,
        body=b'{"ids":["a"]}',
        content_type="application/json",
    )
    req2 = PlannedRequest(
        url=f"{HOST}/graphql",
        response_class=ResponseClass.API,
        normalized=True,
        body=b'{"ids":["b"]}',
        content_type="application/json",
    )
    distinct = SourcePlan(
        source=source(),
        declarations=declarations(),
        plan=Plan(requests=(req1, req2), missing={}),
        origins=(HOST, HOST),
        urls=(f"{HOST}/graphql", f"{HOST}/graphql"),
    )
    assert dict(check_plans([distinct])) == {HOST: 3}

    duplicate = SourcePlan(
        source=source(),
        declarations=declarations(),
        plan=Plan(requests=(req1, req1), missing={}),
        origins=(HOST, HOST),
        urls=(f"{HOST}/graphql", f"{HOST}/graphql"),
    )
    with raises_exactly(
        PluginInvalidError,
        "the plan of demo requests one URL twice: requests 0 and 1",
    ):
        check_plans([duplicate])


def test_plan_excluded_without_window_is_refused() -> None:
    """A plan may report window exclusions only when the selection has a window."""
    plan = Plan(requests=(), missing={}, excluded=Excluded(imprecise=0, undated=1))
    sp = SourcePlan(
        source=source(),
        declarations=declarations(),
        plan=plan,
        origins=(),
        urls=(),
    )
    with raises_exactly(
        PluginInvalidError,
        "the plan of demo reports window exclusions, and its selection has no window",
    ):
        check_plans([sp])


IDS = st.lists(st.from_regex(r"[a-z0-9]{4}", fullmatch=True), min_size=1, unique=True)


@given(IDS, st.data())
def test_every_requested_id_is_accounted_exactly_once(
    requested: list[str], data: st.DataObject
) -> None:
    """Each requested ID is selected or missing, never both and never neither."""
    ids = tuple(sorted(requested))
    reasons = st.sampled_from(["removed", "not_found", "after_pin"])
    missing = data.draw(st.dictionaries(st.sampled_from(ids), reasons))
    rest = [one for one in ids if one not in missing]
    found = data.draw(st.lists(st.sampled_from(rest))) if rest else []
    select = account_requested(source(ids=ids), untyped(missing), found)
    listed = select["missing"]
    assert isinstance(listed, list)
    missed = {
        entry["id"]: entry["reason"] for entry in listed if isinstance(entry, dict)
    }
    assert set(missed).isdisjoint(found)
    assert set(missed) | set(found) == set(ids)
    assert all(missed[one] == reason for one, reason in missing.items())
    assert all(missed[one] == "not_found" for one in set(rest) - set(found))
    assert select["ids"] == list(ids)


def test_replacing_a_plans_parts_is_checked_again() -> None:
    """A copy with other origins passes the same checks."""
    plan = planned("a")
    with raises_exactly(
        InternalError,
        "the plan of demo is given one origin and one URL for each of its requests",
    ):
        dataclasses.replace(plan, origins=())


def test_account_requested_delegates_pubchem_parts_to_select_value() -> None:
    """When `source.id == 'pubchem'` and `parts` is given, `select_value` builds it."""
    pubchem_source = NormalizedSource(
        id="pubchem",
        as_of=None,
        release=None,
        ids=("2244", "999999999"),
        record_sets=("compounds",),
        window=None,
        options=freeze_object(
            {
                "assays": None,
                "compounds": {"all_headings": False, "headings": []},
                "headings": None,
                "registry": None,
            }
        ),
    )
    parts = account_pubchem(
        PubchemRequest(
            ids=("2244", "999999999"),
            linked=None,
            assays=None,
            sources=SourceFilter(include=None, exclude=None),
        ),
        {"2244": "returned", "999999999": "not_found"},
        None,
        {},
    )
    select = account_requested(
        pubchem_source,
        {"999999999": "not_found"},
        ["2244"],
        parts=parts,
    )
    assert select["ids"] == ["2244", "999999999"]
    assert select["missing"] == [{"id": "999999999", "reason": "not_found"}]
