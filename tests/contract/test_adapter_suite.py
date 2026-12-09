# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The adapter contract suite of `provsnap.testing`, run on toy adapters.

Each toy of `contract.adapters.toys` breaks one rule of the suite, and the
suite must return that rule's violation and no other; `Toy`, which keeps
every rule, must have none. The fake context and the scenario are checked
here too, since the suite rests on them. Every test of a coroutine runs on
asyncio and on trio.
"""

import dataclasses
import gzip
import hashlib
from datetime import timedelta
from types import MappingProxyType
from typing import override

import pytest
from contract.adapters import toys
from contract.adapters.world import (
    ELSEWHERE,
    HOST,
    NOTES_URL,
    OMITTED,
    RELEASES,
    ToyDeclarations,
    answers,
    toy_scenario,
    toy_source,
)
from exact_errors import raises_exactly, untyped

import provsnap.testing
from provsnap._core.errors import (
    InternalError,
    InvalidPinError,
    InvalidSelectionError,
    InvalidSelectionIdError,
    PluginInvalidError,
    ProvsnapError,
    UpstreamError,
    UsageError,
)
from provsnap._core.recipe import NormalizedSource
from provsnap._ports import (
    AdapterContext,
    ContentEncoding,
    Method,
    Pin,
    Plan,
    PlannedRequest,
    Request,
    ResponseClass,
    SourceAdapter,
)
from provsnap.testing import FakeContext, Scenario, check_adapter
from provsnap.testing._context import CHUNK_SIZE, START

PUBLIC_NAMES = ["FakeContext", "Scenario", "check_adapter"]
"""The public names of `provsnap.testing`, committed (ADR 0011, ADR 0084)."""

REFUSED = "the fake context refuses a URL outside the adapter's declared hosts"

READ_API_REFUSED = (
    "undeclared_host: read_api was given a URL outside the adapter's declared hosts"
)


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def test_the_public_names_are_the_committed_list() -> None:
    """`provsnap.testing` exports the suite, the scenario, and the fake context."""
    assert provsnap.testing.__all__ == PUBLIC_NAMES
    assert all(hasattr(provsnap.testing, name) for name in PUBLIC_NAMES)


@pytest.mark.anyio
async def test_an_adapter_that_keeps_every_rule_has_no_violation() -> None:
    """The toy that keeps every rule passes the default scenario."""
    assert await check_adapter(toys.Toy, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_requested_id_that_the_answers_omit_is_listed_missing() -> None:
    """An ID that upstream does not have is accounted `not_found`, and passes.

    The answers have no record for `zzz`, and nothing reports it, so only the
    accounting's `not_found` lists it.
    """
    scenario = toy_scenario(
        source=toy_source(ids=("abc", "zzz")), omitted={"zzz": "not_found"}
    )
    assert await check_adapter(toys.Toy, scenario) == []


@pytest.mark.anyio
async def test_a_selection_of_every_id_has_no_violation() -> None:
    """With no ID list, the toy selects every record and reports `old` removed."""
    scenario = toy_scenario(source=toy_source(ids=None), omitted={})
    assert await check_adapter(toys.Toy, scenario) == []


@pytest.mark.anyio
async def test_a_selection_of_one_record_set_at_the_first_release_passes() -> None:
    """The toy plans and normalizes the requested record set only."""
    source = toy_source(ids=("abc", "old"), release="1", record_sets=("items",))
    scenario = toy_scenario(source=source, omitted={})
    assert await check_adapter(toys.Toy, scenario) == []


@pytest.mark.anyio
async def test_a_plan_beyond_every_ceiling_has_no_violation() -> None:
    """A plan over a ceiling breaks no rule, since a run may raise the ceiling."""
    assert await check_adapter(toys.PlansBeyondEveryCeiling, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_normalize_that_returns_an_asynchronous_iterator_passes() -> None:
    """`normalize` may give any asynchronous iterator, even one that is no generator."""
    adapter = toys.NormalizesThroughIterator
    assert await check_adapter(adapter, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_batch_behind_a_proxy_that_isinstance_accepts_has_no_violation() -> (
    None
):
    """A pair's batch is tested with `isinstance`, as the engine tests it."""
    assert await check_adapter(toys.YieldsProxyBatches, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_record_set_without_a_selection_column_answers_no_id() -> None:
    """Only a declared `selected_by` column answers a requested ID."""
    assert await check_adapter(toys.NotesAnswerNoId, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_listing_resolved_in_another_order_has_no_violation() -> None:
    """The releases that `resolve` gives are compared with the listing's as a set."""
    assert await check_adapter(toys.ResolvesInOtherOrder, toy_scenario()) == []


@pytest.mark.anyio
async def test_a_batch_whose_schema_carries_metadata_has_no_violation() -> None:
    """Schemas are compared without their metadata, as the engine compares them."""
    assert await check_adapter(toys.YieldsSchemaMetadata, toy_scenario()) == []


RESOLVE_RESULT = (
    "resolve_result: awaiting resolve gives something other than a Resolution"
)

OTHER_RELEASES = (
    "resolve_result: awaiting resolve gives releases other than the scenario's"
    " release listing"
)

FETCH_RESULT = (
    "fetch_result: awaiting fetch gives something other than a tuple of one"
    " retrieved artifact for each planned request, in plan order, each with its"
    " request"
)


def _at(index: int, record_set: str, batch: int = 0) -> str:
    return f"the batch {batch} of the retrieved artifact {index}, of {record_set},"


BROKEN: dict[str, tuple[type, list[str]]] = {
    "lacks-fetch": (
        toys.LacksFetch,
        ["missing_method: the adapter class lacks its method fetch"],
    ),
    "resolves-to-releases": (toys.ResolvesToReleases, [RESOLVE_RESULT]),
    "resolves-at-once": (
        toys.ResolvesAtOnce,
        ["resolve_result: resolve returns something that cannot be awaited"],
    ),
    "plans-at-once": (
        toys.PlansAtOnce,
        ["plan_result: plan returns something that cannot be awaited"],
    ),
    "fetches-at-once": (
        toys.FetchesAtOnce,
        ["fetch_result: fetch returns something that cannot be awaited"],
    ),
    "resolves-to-own-class": (toys.ResolvesToOwnClass, [RESOLVE_RESULT]),
    "misreads-listing": (toys.MisreadsListing, [OTHER_RELEASES]),
    "resolves-no-releases": (toys.ResolvesNoReleases, [OTHER_RELEASES]),
    "plans-own-class": (
        toys.PlansOwnClass,
        ["plan_result: awaiting plan gives something other than a Plan"],
    ),
    "plans-requests-alone": (
        toys.PlansRequestsAlone,
        ["plan_result: awaiting plan gives something other than a Plan"],
    ),
    "fetches-in-reverse": (toys.FetchesInReverse, [FETCH_RESULT]),
    "fetches-as-list": (toys.FetchesAsList, [FETCH_RESULT]),
    "fetches-one-more": (toys.FetchesOneMore, [FETCH_RESULT]),
    "fetches-all-but-last": (toys.FetchesAllButLast, [FETCH_RESULT]),
    "fetches-notes-by-url": (toys.FetchesNotesByUrl, [FETCH_RESULT]),
    "lacks-ceilings": (
        toys.LacksCeilings,
        ["declaration: the adapter class lacks its declaration ceilings"],
    ),
    "uppercase-host": (
        toys.DeclaresUppercaseHost,
        [
            (
                "declaration: the adapter toy declares its hosts as a tuple of"
                " distinct https://<host> or https://<host>:<port>"
            )
        ],
    ),
    "reads-undeclared-host": (toys.ReadsUndeclaredHost, [READ_API_REFUSED]),
    "ignores-refusal": (toys.IgnoresRefusal, [READ_API_REFUSED]),
    "sends-to-undeclared-host": (
        toys.SendsToUndeclaredHost,
        [
            (
                "undeclared_host: the transport was given a URL outside the adapter's"
                " declared hosts"
            )
        ],
    ),
    "plans-undeclared-host": (
        toys.PlansUndeclaredHost,
        [
            (
                "undeclared_host: download was given a URL outside the adapter's"
                " declared hosts"
            )
        ],
    ),
    "normalizes-from-undeclared-host": (
        toys.NormalizesFromUndeclaredHost,
        [READ_API_REFUSED],
    ),
    "plans-one-url-twice": (
        toys.PlansOneUrlTwice,
        ["duplicate_url: the plan of toy requests one URL twice: requests 1 and 2"],
    ),
    "yields-undeclared-record-set": (
        toys.YieldsUndeclaredRecordSet,
        [
            (
                "undeclared_record_set: the batch 1 of the retrieved artifact 1 names a"
                " record set that the adapter does not declare"
            )
        ],
    ),
    "yields-other-schema": (
        toys.YieldsOtherSchema,
        [
            (
                f"schema_mismatch: {_at(0, 'toy.items')} has a schema that is not the"
                " declared one"
            )
        ],
    ),
    "yields-table": (
        toys.YieldsTable,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                " retrieved artifact 1 is not a pair of a record-set name and a"
                " record batch"
            )
        ],
    ),
    "yields-lists": (
        toys.YieldsLists,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                " retrieved artifact 0 is not a pair of a record-set name and a"
                " record batch"
            ),
            (
                "normalize_result: the item 0 that normalize yields for the"
                " retrieved artifact 1 is not a pair of a record-set name and a"
                " record batch"
            ),
        ],
    ),
    "yields-triples": (
        toys.YieldsTriples,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                f" retrieved artifact {index} is not a pair of a record-set name"
                " and a record batch"
            )
            for index in (0, 1)
        ],
    ),
    "yields-bytes-names": (
        toys.YieldsBytesNames,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                f" retrieved artifact {index} is not a pair of a record-set name"
                " and a record batch"
            )
            for index in (0, 1)
        ],
    ),
    "yields-enum-names": (
        toys.YieldsEnumNames,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                f" retrieved artifact {index} is not a pair of a record-set name"
                " and a record batch"
            )
            for index in (0, 1)
        ],
    ),
    "yields-named-pairs": (
        toys.YieldsNamedPairs,
        [
            (
                "normalize_result: the item 0 that normalize yields for the"
                f" retrieved artifact {index} is not a pair of a record-set name"
                " and a record batch"
            )
            for index in (0, 1)
        ],
    ),
    "normalizes-to-list": (
        toys.NormalizesToList,
        [
            (
                f"normalize_result: normalize gives, for the retrieved artifact"
                f" {index}, something other than an asynchronous iterator"
            )
            for index in (0, 1)
        ],
    ),
    "normalizes-in-one-await": (
        toys.NormalizesInOneAwait,
        [
            (
                f"normalize_result: normalize gives, for the retrieved artifact"
                f" {index}, something other than an asynchronous iterator"
            )
            for index in (0, 1)
        ],
    ),
    "plans-every-record-set": (
        toys.PlansEveryRecordSet,
        [
            (
                "unrequested_record_set: the batch 0 of the retrieved artifact 1"
                " names a record set that the adapter declares and the selection"
                " does not request"
            )
        ],
    ),
    "yields-invalid-utf-8": (
        toys.YieldsInvalidUtf8,
        [
            (
                f"invalid_string: {_at(0, 'toy.items')} has a column name whose strings"
                " fail Arrow's full validation"
            )
        ],
    ),
    "yields-invalid-utf-8-id": (
        toys.YieldsInvalidUtf8Id,
        [
            (
                f"invalid_string: {_at(0, 'toy.items')} has a column _id whose strings"
                " fail Arrow's full validation"
            )
        ],
    ),
    "yields-invalid-utf-8-item": (
        toys.YieldsInvalidUtf8Item,
        [
            (
                f"invalid_string: {_at(0, 'toy.items')} has a column item whose strings"
                " fail Arrow's full validation"
            )
        ],
    ),
    "yields-broken-offsets": (
        toys.YieldsBrokenOffsets,
        [
            (
                f"invalid_column: {_at(0, 'toy.items')} has a column sizes that"
                " fails Arrow's full validation"
            )
        ],
    ),
    "yields-bogus-precision": (
        toys.YieldsBogusPrecision,
        [
            (
                f"record_value: {_at(0, 'toy.items')} holds a record whose values"
                " break the rule date.invalid, at 2 rows, the first row 0"
            )
        ],
    ),
    "yields-null-in-list": (
        toys.YieldsNullInList,
        [
            (
                f"record_value: {_at(0, 'toy.items')} holds a record whose values"
                " break the rule canonical.null_not_allowed, at row 0"
            )
        ],
    ),
    "yields-malformed-id": (
        toys.YieldsMalformedId,
        [
            (
                f"invalid_id: {_at(0, 'toy.items')} holds an _id that breaks the"
                " grammar of an _id or the prefix toy.item, at row 1"
            )
        ],
    ),
    "yields-foreign-prefix": (
        toys.YieldsForeignPrefix,
        [
            (
                f"invalid_id: {_at(0, 'toy.items')} holds an _id that breaks the"
                " grammar of an _id or the prefix toy.item, at 2 rows, the first row 0"
            )
        ],
    ),
    "yields-duplicate-id": (
        toys.YieldsDuplicateId,
        [
            (
                f"duplicate_id: {_at(0, 'toy.items', batch=1)} holds an _id that an"
                " earlier record of toy.items holds, at 2 rows, the first row 0"
            )
        ],
    ),
    "yields-reserved-column": (
        toys.YieldsReservedColumn,
        [
            (
                f"reserved_column: {_at(0, 'toy.items')} holds a column that starts"
                " with _ other than _id, _public_on, and _public_precision"
            )
        ],
    ),
    "drops-record": (
        toys.DropsRecord,
        [
            (
                "unaccounted_id: the requested ID def, whose record the scenario's"
                " answers hold, is in select.missing with the reason not_found"
            )
        ],
    ),
    "drops-removed-reason": (
        toys.DropsRemovedReason,
        [
            (
                "unaccounted_id: the requested ID old is in select.missing with the"
                " reason not_found, and the scenario gives removed"
            )
        ],
    ),
    "invents-record": (
        toys.InventsRecord,
        [
            (
                "unaccounted_id: the requested ID zzz, whose record the scenario's"
                " answers leave out, is not in select.missing"
            )
        ],
    ),
    "reports-unrequested-missing": (
        toys.ReportsUnrequestedMissing,
        [
            (
                "unaccounted_id: the plan of toy reports a missing ID that its"
                " selection does not request"
            )
        ],
    ),
    "returns-foreign-retrieved": (
        toys.ReturnsForeignRetrieved,
        [
            (
                "foreign_retrieved: fetch returns, at its index 1, a retrieved artifact"
                " that its context did not produce"
            )
        ],
    ),
}
"""Each toy that breaks one rule, with the violations that the suite returns."""


ITEMS_ONLY = frozenset({"plans-every-record-set"})
"""The toys of `BROKEN` that run in a scenario whose selection requests the
items alone."""


@pytest.mark.anyio
@pytest.mark.parametrize("case", BROKEN)
async def test_an_adapter_that_breaks_one_rule_has_that_violation_alone(
    case: str,
) -> None:
    """The suite returns the broken rule's violation, and no other."""
    adapter, violations = BROKEN[case]
    source = toy_source(record_sets=("items",)) if case in ITEMS_ONLY else None
    scenario = toy_scenario(source=source)
    assert await check_adapter(untyped(adapter), scenario) == violations


def test_every_rule_of_the_suite_has_a_toy_that_breaks_it() -> None:
    """Each rule's name starts a violation of some toy."""
    rules = {
        violation.partition(":")[0]
        for _, violations in BROKEN.values()
        for violation in violations
    }
    assert rules == {
        "declaration",
        "missing_method",
        "resolve_result",
        "plan_result",
        "fetch_result",
        "normalize_result",
        "unrequested_record_set",
        "undeclared_host",
        "duplicate_url",
        "undeclared_record_set",
        "schema_mismatch",
        "invalid_string",
        "invalid_column",
        "invalid_id",
        "duplicate_id",
        "record_value",
        "reserved_column",
        "unaccounted_id",
        "foreign_retrieved",
    }


@pytest.mark.anyio
async def test_an_answered_id_that_the_plan_reports_missing_is_reported_unread() -> (
    None
):
    """The plan's report shows the ID missing, though records went unread."""
    assert await check_adapter(toys.ReportsAnsweredIdMissing, toy_scenario()) == [
        (
            f"schema_mismatch: {_at(1, 'toy.notes')} has a schema that is not the"
            " declared one"
        ),
        (
            "unaccounted_id: the requested ID abc, whose record the scenario's"
            " answers hold, is in select.missing with the reason removed"
        ),
    ]


@pytest.mark.anyio
async def test_an_error_of_the_adapter_that_follows_no_refusal_propagates() -> None:
    """An adapter that fails on its scenario fails the caller's test as itself."""
    with raises_exactly(UpstreamError, "the scenario answers no request to that URL"):
        await check_adapter(toys.ReadsUnansweredUrl, toy_scenario())


@pytest.mark.anyio
async def test_the_suite_refuses_what_is_not_a_scenario() -> None:
    """`check_adapter` takes a `Scenario`."""
    with raises_exactly(UsageError, "check_adapter takes a Scenario"):
        await check_adapter(toys.Toy, untyped(object()))


@pytest.mark.anyio
async def test_the_suite_refuses_a_scenario_of_another_source() -> None:
    """A scenario is for the source that the adapter declares."""

    class Other(toys.Toy):
        id = "other"
        record_sets = MappingProxyType(
            {
                name.replace("toy.", "other.", 1): declaration
                for name, declaration in ToyDeclarations.record_sets.items()
            }
        )

    with raises_exactly(
        UsageError, "the scenario is for the source toy, and the adapter declares other"
    ):
        await check_adapter(Other, toy_scenario())


@pytest.mark.anyio
async def test_the_suite_catches_duplicate_urls_across_spellings() -> None:
    """Two planned URLs with one canonical form fail `duplicate_url`."""

    class DuplicateCanonicalUrl(toys.Toy):
        @override
        async def plan(
            self,
            context: AdapterContext,
            source: NormalizedSource,
            pin: Pin,
        ) -> Plan:
            plan = await super().plan(context, source, pin)
            first = PlannedRequest(
                url="https://TOY.provsnap.invalid:443/notes.json",
                response_class=ResponseClass.API,
                normalized=True,
            )
            second = PlannedRequest(
                url=f"{HOST}/dir/../notes.json",
                response_class=ResponseClass.API,
                normalized=True,
            )
            return dataclasses.replace(plan, requests=(first, second))

    violations = await check_adapter(DuplicateCanonicalUrl, toy_scenario())
    assert any(violation.startswith("duplicate_url:") for violation in violations), (
        violations
    )


def _source(**changes: object) -> NormalizedSource:
    return toy_source().model_copy(update=changes)


SCENARIO_REFUSALS: dict[str, tuple[dict[str, object], str]] = {
    "source": (
        {"source": object()},
        "a scenario's source is a NormalizedSource",
    ),
    "releases": (
        {"releases": list(RELEASES)},
        "a scenario's releases are None or a tuple of Release",
    ),
    "release": (
        {"releases": (*RELEASES, "3")},
        "a scenario's releases are None or a tuple of Release",
    ),
    "answers": (
        {"answers": [(NOTES_URL, b"[]")]},
        "a scenario's answers map each URL, a string, to its bytes",
    ),
    "answer": (
        {"answers": {NOTES_URL: "[]"}},
        "a scenario's answers map each URL, a string, to its bytes",
    ),
    "omitted-set": (
        {"omitted": {"zzz"}},
        (
            "a scenario's omitted IDs map IDs that its source requests to the"
            " reason removed, not_found, or after_pin"
        ),
    ),
    "omitted-unrequested": (
        {"omitted": {"ghi": "not_found"}},
        (
            "a scenario's omitted IDs map IDs that its source requests to the"
            " reason removed, not_found, or after_pin"
        ),
    ),
    "omitted-no-ids": (
        {"source": toy_source(ids=None)},
        (
            "a scenario's omitted IDs map IDs that its source requests to the"
            " reason removed, not_found, or after_pin"
        ),
    ),
    "omitted-reason": (
        {"omitted": {"zzz": "outside_window"}},
        (
            "a scenario's omitted IDs map IDs that its source requests to the"
            " reason removed, not_found, or after_pin"
        ),
    ),
}
"""Each field given wrongly, with the whole message of its refusal."""


@pytest.mark.parametrize(
    ("changes", "message"), SCENARIO_REFUSALS.values(), ids=SCENARIO_REFUSALS
)
def test_a_scenario_refuses_a_field_given_wrongly(
    changes: dict[str, object], message: str
) -> None:
    """A scenario's fields have their types, and its omitted IDs are requested."""
    fields: dict[str, object] = {
        "source": toy_source(),
        "releases": RELEASES,
        "answers": answers(),
        "omitted": OMITTED,
        **changes,
    }
    with raises_exactly(UsageError, message):
        Scenario(**untyped(fields))


def test_a_scenario_resolves_its_pin_from_the_release_listing() -> None:
    """The pin is the stated release's, and a release not listed is refused."""
    assert toy_scenario().pin.model_dump() == {
        "kind": "release",
        "as_of": None,
        "release": "2",
    }
    with raises_exactly(
        InvalidPinError, "the release '9' is not one that upstream lists"
    ):
        toy_scenario(source=_source(release="9"))


def test_a_scenario_keeps_its_answers_and_shows_no_byte_of_them() -> None:
    """The answers are copied read-only, and the representation shows counts."""
    given = answers()
    scenario = toy_scenario()
    given.clear()
    assert scenario.answers == answers()
    with pytest.raises(TypeError):
        untyped(scenario.answers)[NOTES_URL] = b""
    assert repr(scenario) == "Scenario(toy, releases 2, answers 6, omitted 2)"
    rolling = toy_source().model_copy(update={"release": None})
    assert repr(Scenario(source=rolling, releases=None, answers={})) == (
        "Scenario(toy, releases no releases, answers 0, omitted 0)"
    )


RECIPE_HEAD = """
name = "toy"
version = "1"

[[source]]
id = "toy"
release = "2"

[source.select]
"""
"""A recipe of the toy source, up to the selection's own keys."""


def test_a_recipe_s_source_is_normalized_as_a_run_normalizes_it() -> None:
    """IDs are sorted and kept once, and the default record sets written out."""
    source = Scenario.source_from_recipe(
        toys.Toy, f'{RECIPE_HEAD}ids = ["def", "abc", "abc"]'
    )
    assert (source.id, source.release, source.ids) == ("toy", "2", ("abc", "def"))
    assert source.record_sets == ("items", "notes")
    from_file = Scenario.source_from_recipe(
        toys.Toy, f'{RECIPE_HEAD}ids_file = "ids.txt"', files={"ids.txt": b"def\nabc\n"}
    )
    assert from_file == source


RECIPE_REFUSALS: dict[
    str, tuple[str, dict[str, bytes] | None, type[ProvsnapError], str]
] = {
    "pattern": (
        f'{RECIPE_HEAD}ids = ["ABC!"]',
        None,
        InvalidSelectionIdError,
        (
            "source[0].select.ids[0] is not an ID of the source toy: 1 to 255 printable"
            " ASCII characters with no space, matched whole by its adapter's pattern"
        ),
    ),
    "record-set": (
        f'{RECIPE_HEAD}record_sets = ["other"]',
        None,
        InvalidSelectionError,
        "'other' is not a record set of this source: items, notes",
    ),
    "other-source": (
        RECIPE_HEAD.replace('id = "toy"', 'id = "other"'),
        None,
        UsageError,
        "a scenario's recipe holds one source, toy",
    ),
    "two-sources": (
        f'{RECIPE_HEAD}\n[[source]]\nid = "toy"\nrelease = "1"\n',
        None,
        UsageError,
        "a scenario's recipe holds one source, toy",
    ),
    "file-absent": (
        f'{RECIPE_HEAD}ids_file = "ids.txt"',
        {"other.txt": b"abc\n"},
        UsageError,
        "the recipe names a file that the files given do not hold",
    ),
    "file-text": (
        f'{RECIPE_HEAD}ids_file = "ids.txt"',
        untyped({"ids.txt": "abc\n"}),
        UsageError,
        "a recipe's files map each path, a string, to its bytes",
    ),
    "files-pairs": (
        RECIPE_HEAD,
        untyped([("ids.txt", b"abc\n")]),
        UsageError,
        "a recipe's files map each path, a string, to its bytes",
    ),
    "bytes": (
        untyped(RECIPE_HEAD.encode()),
        None,
        UsageError,
        "a scenario's recipe is the text of a recipe",
    ),
}
"""Each recipe that the builder refuses, with the class and message."""


@pytest.mark.parametrize(
    ("recipe", "files", "error", "message"),
    RECIPE_REFUSALS.values(),
    ids=RECIPE_REFUSALS,
)
def test_a_recipe_that_a_run_would_refuse_builds_no_source(
    recipe: str,
    files: dict[str, bytes] | None,
    error: type[ProvsnapError],
    message: str,
) -> None:
    """The builder refuses what a run refuses, and a recipe for another source."""
    with raises_exactly(error, message):
        Scenario.source_from_recipe(toys.Toy, recipe, files=files)


def test_a_recipe_s_source_needs_the_adapter_s_declarations() -> None:
    """An adapter whose declarations break a rule normalizes no source."""
    with raises_exactly(
        PluginInvalidError, "the adapter class lacks its declaration ceilings"
    ):
        Scenario.source_from_recipe(untyped(toys.LacksCeilings), RECIPE_HEAD)


def _context(**answered: bytes) -> FakeContext:
    return FakeContext(
        hosts=ToyDeclarations.hosts,
        answers={f"{HOST}/{name}": body for name, body in answered.items()},
    )


def test_a_fake_context_accepts_empty_hosts() -> None:
    """A local or database adapter may build a fake context with no hosts."""
    ctx = FakeContext(hosts=(), answers={})
    assert ctx.violations == ()


@pytest.mark.parametrize(
    "hosts", [["https://Toy.invalid"], HOST], ids=["uppercase", "string"]
)
def test_a_fake_context_refuses_hosts_that_are_not_hosts(hosts: object) -> None:
    """A fake context refuses invalid host forms."""
    with raises_exactly(
        UsageError,
        "a fake context's hosts are each https://<host> or https://<host>:<port>",
    ):
        FakeContext(hosts=untyped(hosts), answers={})


@pytest.mark.parametrize(
    "given", [[(NOTES_URL, b"")], {NOTES_URL: "text"}, {1: b""}], ids=str
)
def test_a_fake_context_refuses_answers_that_are_not_bytes_by_url(
    given: object,
) -> None:
    """A fake context's answers map strings to bytes."""
    with raises_exactly(
        UsageError, "a fake context's answers map each URL, a string, to its bytes"
    ):
        FakeContext(hosts=(HOST,), answers=untyped(given))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        f"{HOST}/a b",
        f"{HOST}/a\\b",
        f"{HOST}/a%2",
        f"{HOST}:8443/a.json",
        f"{HOST}.example/a.json",
        f"{HOST}@{ELSEWHERE.removeprefix('https://')}/a.json",
        "http://toy.provsnap.invalid/a.json",
        f"{ELSEWHERE}/a.json",
    ],
    ids=[
        "space",
        "backslash",
        "bad-escape",
        "port",
        "longer-host",
        "userinfo",
        "http",
        "elsewhere",
    ],
)
async def test_a_fake_context_refuses_a_url_that_breaks_url_rules_or_origin(
    url: str,
) -> None:
    """A URL passes only when it parses by `_core.urls` to a declared origin."""
    context = FakeContext(hosts=(HOST,), answers={url: b"{}"})
    with raises_exactly(InternalError, REFUSED):
        await context.read_api(url)
    assert context.violations == (READ_API_REFUSED,)


@pytest.mark.anyio
async def test_a_fake_context_matches_and_redacts_canonical_urls() -> None:
    """Uppercase hosts, port 443, trailing-slash omission, and dot segments match."""
    context = FakeContext(
        hosts=(HOST,),
        answers={
            f"{HOST}/": b"root",
            f"{HOST}/a.json": b"body",
        },
    )
    root = await context.read_api(HOST)
    assert root.body == b"root"
    assert root.shown_url == f"{HOST}/"
    canonical = await context.read_api("https://TOY.provsnap.invalid:443/x/../a.json")
    assert canonical.body == b"body"
    assert canonical.shown_url == f"{HOST}/a.json"
    assert context.violations == ()


@pytest.mark.anyio
async def test_a_fake_context_reads_an_api_response_and_stores_it() -> None:
    """`read_api` hands back the body, stored as a blob, and remembers it."""
    request = PlannedRequest(
        url=f"{HOST}/a.json?key=secret#part",
        response_class=ResponseClass.API,
        normalized=True,
    )
    context = FakeContext(hosts=(HOST,), answers={request.url: b'{"a": 1}'})
    retrieved = await context.read_api(request)
    assert retrieved.request is request
    assert retrieved.shown_url == f"{HOST}/a.json?key=REDACTED"
    assert retrieved.body == b'{"a": 1}'
    assert retrieved.raw_sha256 == retrieved.content_sha256 == _digest(b'{"a": 1}')
    assert retrieved.size == 8
    assert retrieved.content_encoding is ContentEncoding.IDENTITY
    assert [chunk async for chunk in context.read_blob(retrieved.raw_sha256)] == [
        b'{"a": 1}'
    ]
    assert context.produced(retrieved)
    assert not context.produced(dataclasses.replace(retrieved))
    assert not context.produced(object())
    assert context.violations == ()


@pytest.mark.anyio
async def test_a_fake_context_reads_a_url_outside_the_plan() -> None:
    """`read_api` takes a URL, and its artifact has no request."""
    context = _context(**{"a.json": b"[]"})
    retrieved = await context.read_api(f"{HOST}/a.json")
    assert retrieved.request is None
    assert retrieved.body == b"[]"


@pytest.mark.anyio
async def test_a_fake_context_downloads_a_file_and_reads_it_back_in_chunks() -> None:
    """`download` stores the file, whose content is the data that it packs."""
    data = bytes(range(256)) * (CHUNK_SIZE // 128)
    packed = gzip.compress(data, mtime=0)
    context = _context(**{"f.gz": packed})
    request = PlannedRequest(
        url=f"{HOST}/f.gz",
        response_class=ResponseClass.FILE,
        normalized=False,
        size=len(packed),
        artifact="f.gz",
    )
    retrieved = await context.download(request)
    assert retrieved.body is None
    assert retrieved.raw_sha256 == _digest(packed)
    assert retrieved.content_sha256 == _digest(data)
    file_context = _context(**{"plain.bin": data})
    plain = await file_context.download(
        dataclasses.replace(request, url=f"{HOST}/plain.bin", artifact=None)
    )
    chunks = [chunk async for chunk in file_context.read_blob(plain.raw_sha256)]
    assert [len(chunk) for chunk in chunks] == [CHUNK_SIZE, CHUNK_SIZE]
    assert b"".join(chunks) == data


@pytest.mark.anyio
async def test_a_fake_context_reads_an_empty_blob_as_no_chunk() -> None:
    """An empty body is a blob of no chunk."""
    context = _context(empty=b"")
    retrieved = await context.read_api(f"{HOST}/empty")
    assert [chunk async for chunk in context.read_blob(retrieved.raw_sha256)] == []


@pytest.mark.anyio
async def test_a_fake_context_answers_an_unanswered_url_with_a_404() -> None:
    """A URL of a declared host that the answers lack is a file the host lacks."""
    context = _context()
    with raises_exactly(UpstreamError, "the scenario answers no request to that URL"):
        await context.read_api(f"{HOST}/none.json")
    request = PlannedRequest(
        url=f"{HOST}/none.gz", response_class=ResponseClass.FILE, normalized=False
    )
    caught: list[UpstreamError] = []
    with raises_exactly(UpstreamError, "the scenario answers no request to that URL"):
        try:
            await context.download(request)
        except UpstreamError as error:
            caught.append(error)
            raise
    assert [error.status for error in caught] == [404]
    assert context.violations == ()


@pytest.mark.anyio
async def test_a_fake_context_refuses_a_request_of_the_other_class() -> None:
    """`read_api` reads API responses and URLs, and `download` files."""
    context = _context(a=b"")
    file_request = PlannedRequest(
        url=f"{HOST}/a", response_class=ResponseClass.FILE, normalized=False
    )
    api_request = dataclasses.replace(file_request, response_class=ResponseClass.API)
    with raises_exactly(
        InternalError, "read_api reads a planned request whose response class is api"
    ):
        await context.read_api(file_request)
    with raises_exactly(InternalError, "read_api reads a planned request or a URL"):
        await context.read_api(untyped(b"https://toy.provsnap.invalid/a"))
    with raises_exactly(
        InternalError, "download takes a planned request whose response class is file"
    ):
        await context.download(api_request)
    with raises_exactly(
        InternalError, "download takes a planned request whose response class is file"
    ):
        await context.download(untyped(f"{HOST}/a"))


@pytest.mark.anyio
async def test_a_fake_context_reads_no_blob_that_it_did_not_store() -> None:
    """`read_blob` knows only the blobs that the context stored."""
    context = _context()
    with raises_exactly(
        InternalError, "the fake context holds no blob under that digest"
    ):
        [chunk async for chunk in context.read_blob(_digest(b""))]


@pytest.mark.anyio
async def test_a_fake_context_s_transport_answers_from_the_scenario() -> None:
    """The transport answers 200 with the bytes, or 404, as served."""
    context = _context(a=b"abc")
    request = Request(
        method=Method.GET, url=f"{HOST}/a", response_class=ResponseClass.API
    )
    async with context.transport.send(request) as response:
        assert response.status == 200
        assert response.headers.get("content-length") == "3"
        assert response.content_encoding is ContentEncoding.IDENTITY
        assert response.url == f"{HOST}/a"
        assert [chunk async for chunk in response.body] == [b"abc"]
    missing = dataclasses.replace(request, url=f"{HOST}/b")
    async with context.transport.send(missing) as response:
        assert response.status == 404
        assert [chunk async for chunk in response.body] == []
    elsewhere = dataclasses.replace(request, url=f"{ELSEWHERE}/a")
    with raises_exactly(InternalError, REFUSED):
        async with context.transport.send(elsewhere):
            pass
    assert context.violations == (
        (
            "undeclared_host: the transport was given a URL outside the adapter's"
            " declared hosts"
        ),
    )


@pytest.mark.anyio
async def test_a_fake_context_s_clock_moves_only_when_waited_on() -> None:
    """The clock starts at `START`, and a wait moves it forward, never back."""
    clock = _context().clock
    assert clock.monotonic() == 0.0
    assert clock.wall() == START
    await clock.wait_until(2.5)
    assert clock.monotonic() == 2.5
    assert clock.wall() == START + timedelta(seconds=2.5)
    await clock.wait_until(1.0)
    assert clock.monotonic() == 2.5


def test_the_toy_and_the_fake_context_satisfy_their_ports() -> None:
    """The type checker holds these assignments to the protocols."""
    adapter: type[SourceAdapter] = toys.Toy
    context: AdapterContext = _context()
    assert adapter is toys.Toy
    assert isinstance(context, FakeContext)
