# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the fixture adapter, `provsnap.sources.fixture`.

The adapter runs against a fake context that serves the shipped data from
memory, as the engine's server would: its declarations, `resolve`, `plan`,
the default `fetch`, and `normalize`, with the records that each release and
selection give. The adapter opens no file, so neither do these tests, apart
from reading the shipped data through the package.
"""

import datetime as dt
import gzip
import json
from collections.abc import Awaitable, Sequence
from typing import override

import pyarrow as pa
import pytest
from exact_errors import raises_exactly
from unit.sources.fake_context import FakeContext, shipped_answers

from provsnap._core.adapters import check_declarations
from provsnap._core.errors import (
    ColumnMismatchError,
    DataError,
    InternalError,
    InvalidRecordValueError,
    Origin,
    exit_code,
)
from provsnap._core.model import freeze_object
from provsnap._core.recipe import resolve_pin
from provsnap.sources import (
    BaseAdapter,
    Ceilings,
    ColumnRole,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    Release,
    Resolution,
    ResponseClass,
    Retrieved,
    SourceAdapter,
)
from provsnap.sources.fixture import FixtureAdapter
from provsnap.sources.fixture.adapter import (
    BATCH_ROWS,
    ITEMS,
    ITEMS_SCHEMA,
    LISTING_URL,
    MAX_BYTES,
    MAX_REQUESTS,
    NOTES,
    NOTES_SCHEMA,
    NOTES_URL,
    ORIGIN,
    index_url,
    items_name,
    items_url,
)

BOTH = ("items", "notes")
REQUESTED = ("a000", "a001", "a003", "z999")
SCHEMAS = {ITEMS: ITEMS_SCHEMA, NOTES: NOTES_SCHEMA}

ITEMS_2026_1 = [
    {
        "_id": "fixture.item:a001",
        "_public_on": dt.date(2025, 6, 14),
        "_public_precision": "day",
        "fixture_id": "a001",
        "name": "alpha",
        "mass": 18.015,
        "tags": ["liquid", "polar"],
        "revision": 1,
        "comment": None,
    },
    {
        "_id": "fixture.item:a002",
        "_public_on": dt.date(2025, 7, 1),
        "_public_precision": "month",
        "fixture_id": "a002",
        "name": "beta",
        "mass": None,
        "tags": [],
        "revision": 1,
        "comment": "mass not measured",
    },
    {
        "_id": "fixture.item:a003",
        "_public_on": dt.date(2024, 1, 1),
        "_public_precision": "year",
        "fixture_id": "a003",
        "name": "gamma",
        "mass": 44.009,
        "tags": ["gas"],
        "revision": 2,
        "comment": None,
    },
    {
        "_id": "fixture.item:a004",
        "_public_on": None,
        "_public_precision": "unknown",
        "fixture_id": "a004",
        "name": "delta",
        "mass": 1.008,
        "tags": ["gas", "light"],
        "revision": 1,
        "comment": None,
    },
]

ITEMS_2026_2 = [
    {**ITEMS_2026_1[0], "mass": 18.0153, "revision": 2},
    ITEMS_2026_1[1],
    ITEMS_2026_1[3],
    {
        "_id": "fixture.item:a005",
        "_public_on": dt.date(2026, 8, 20),
        "_public_precision": "day",
        "fixture_id": "a005",
        "name": "epsilon",
        "mass": 31.998,
        "tags": ["gas"],
        "revision": 1,
        "comment": None,
    },
]


def _note(token: str, day: dt.date, precision: str, text: str) -> dict[str, object]:
    return {
        "_id": f"fixture.note:{token}",
        "_public_on": day,
        "_public_precision": precision,
        "fixture_id": token,
        "text": text,
    }


NOTE_ROWS = [
    _note("a001", dt.date(2026, 1, 10), "day", "A plain note."),
    _note(
        "a002",
        dt.date(2026, 2, 1),
        "month",
        "An escape: \x1b[31mred\x1b[0m, then plain.",
    ),
    _note(
        "a004",
        dt.date(2026, 3, 5),
        "day",
        "A carriage return\rand a bell\x07 in one note.",
    ),
    _note(
        "a005",
        dt.date(2026, 8, 21),
        "day",
        "Bidirectional: \u202eright to left\u202c and \u2066isolated\u2069.",
    ),
]


def _source(
    release: str = "2026.1",
    ids: Sequence[str] | None = None,
    record_sets: Sequence[str] = BOTH,
) -> NormalizedSource:
    return NormalizedSource(
        id="fixture",
        as_of=None,
        release=release,
        ids=None if ids is None else tuple(sorted(ids)),
        record_sets=tuple(record_sets),
        window=None,
        options=freeze_object({}),
    )


def _pin(release: str) -> Pin:
    return Pin(kind="release", as_of=None, release=release)


async def _run(
    source: NormalizedSource, context: FakeContext | None = None
) -> tuple[Plan, dict[str, list[dict[str, object]]]]:
    # Plan, fetch, and normalize one source at its stated release, and gather
    # each record set's rows, checking that every batch has its declared
    # schema.
    context = FakeContext(shipped_answers()) if context is None else context
    adapter = FixtureAdapter()
    release = source.release
    assert release is not None
    plan = await adapter.plan(context, source, _pin(release))
    tables: dict[str, list[dict[str, object]]] = {}
    for retrieved in await adapter.fetch(context, plan):
        async for name, batch in adapter.normalize(context, source, retrieved):
            assert batch.schema == SCHEMAS[name]
            tables.setdefault(name, []).extend(batch.to_pylist())
    return plan, tables


async def _refused(
    call: Awaitable[object], error: type[DataError], message: str
) -> None:
    # The exact error and message, with the upstream origin: exit code 6.
    with pytest.raises(error) as caught:
        await call
    assert type(caught.value) is error
    assert str(caught.value) == message
    assert caught.value.origin is Origin.UPSTREAM
    assert exit_code(caught.value, Origin.UPSTREAM) == 6


def test_the_declarations_pass_the_core_checks() -> None:
    """The adapter is a `SourceAdapter`, and its declarations are valid."""
    adapter: SourceAdapter = FixtureAdapter()
    declarations = check_declarations(FixtureAdapter)
    assert declarations.id == adapter.id == "fixture"
    assert declarations.hosts == (ORIGIN,) == ("https://fixtures.provsnap.invalid",)
    assert isinstance(adapter, BaseAdapter)
    assert adapter.normalize_version == 1
    assert sorted(declarations.record_sets) == [ITEMS, NOTES]


def test_each_record_set_declares_its_tier_and_inputs() -> None:
    """Items are `exact` and `listed`; notes are `forward` and `observed`."""
    items = FixtureAdapter.record_sets[ITEMS]
    notes = FixtureAdapter.record_sets[NOTES]
    assert (items.tier, items.inputs) == ("exact", "listed")
    assert (notes.tier, notes.inputs) == ("forward", "observed")
    assert (items.id_prefix, notes.id_prefix) == ("fixture.item", "fixture.note")
    assert items.selected_by == notes.selected_by == "fixture_id"
    assert items.hashed == frozenset(ITEMS_SCHEMA.names) - {"comment"}
    assert notes.hashed == frozenset(NOTES_SCHEMA.names)


def test_the_public_date_is_an_exact_accession_and_mass_a_property() -> None:
    """`_public_on` is `first_public`, exact, of accession; `mass` is in `Da`."""
    public = ColumnRole(
        role="date.public", basis="first_public", bound="exact", accession=True
    )
    for name in (ITEMS, NOTES):
        assert FixtureAdapter.record_sets[name].roles["_public_on"] == public
        assert FixtureAdapter.record_sets[name].roles["_id"] == ColumnRole(role="key")
    assert FixtureAdapter.record_sets[ITEMS].roles["mass"] == ColumnRole(
        role="property", unit="Da", method="computed"
    )


def test_the_selection_and_the_ceilings() -> None:
    """IDs, an ID file, and record sets; four of a-z and 0-9; 100 requests, 64 MiB."""
    rule = FixtureAdapter.selection
    assert rule is not None
    assert rule.parts == {"ids", "ids_file", "record_sets"}
    assert rule.id_pattern == "^[a-z0-9]{4}$"
    assert rule.default_record_sets == {"items", "notes"}
    assert FixtureAdapter.ceilings == Ceilings(
        max_requests={ORIGIN: MAX_REQUESTS}, max_bytes=MAX_BYTES
    )
    assert (MAX_REQUESTS, MAX_BYTES) == (100, 64 * 1024 * 1024)


@pytest.mark.anyio
async def test_resolve_reads_the_release_listing() -> None:
    """Two releases with their dates, and the state marker, from one read."""
    context = FakeContext(shipped_answers())
    resolution = await FixtureAdapter().resolve(context, _source())
    assert resolution == Resolution(
        releases=(
            Release(release="2026.1", date="2026-03-02"),
            Release(release="2026.2", date="2026-09-01"),
        ),
        upstream_state="serial 2",
    )
    assert context.reads == [LISTING_URL]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("as_of", "release"),
    [("2026-03-02", "2026.1"), ("2026-08-31", "2026.1"), ("2026-09-01", "2026.2")],
)
async def test_an_as_of_date_pins_the_newest_release_on_or_before_it(
    as_of: str, release: str
) -> None:
    """The listing resolves an as-of date as the data's README says."""
    resolution = await FixtureAdapter().resolve(
        FakeContext(shipped_answers()), _source()
    )
    assert resolve_pin(as_of, None, resolution.releases) == {
        "kind": "as_of",
        "as_of": as_of,
        "release": release,
    }


@pytest.mark.anyio
async def test_plan_requests_the_items_file_and_the_notes() -> None:
    """The items file with its declared sizes, then the notes, after one index read."""
    answers = shipped_answers()
    context = FakeContext(answers)
    plan = await FixtureAdapter().plan(context, _source(), _pin("2026.1"))
    packed = answers[items_url("2026.1")]
    assert plan.requests == (
        PlannedRequest(
            url=items_url("2026.1"),
            response_class=ResponseClass.FILE,
            normalized=True,
            size=len(packed),
            unpacked=len(gzip.decompress(packed)),
            artifact="items-2026.1.jsonl.gz",
        ),
        PlannedRequest(
            url=NOTES_URL, response_class=ResponseClass.API, normalized=True
        ),
    )
    assert plan.missing == {}
    assert context.reads == [index_url("2026.1")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("release", "missing"),
    [
        ("2026.1", {"a000": "removed"}),
        ("2026.2", {"a000": "removed", "a003": "removed"}),
    ],
)
async def test_plan_reports_each_requested_id_that_the_release_removed(
    release: str, missing: dict[str, str]
) -> None:
    """A removed ID is missing with `removed`; an absent one is left as `not_found`."""
    plan = await FixtureAdapter().plan(
        FakeContext(shipped_answers()), _source(release, REQUESTED), _pin(release)
    )
    assert plan.missing == missing


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("record_sets", "urls"),
    [(("items",), [items_url("2026.2")]), (("notes",), [NOTES_URL])],
)
async def test_plan_requests_only_the_selected_record_sets(
    record_sets: tuple[str, ...], urls: list[str]
) -> None:
    """A record set that the recipe does not select is not requested."""
    plan = await FixtureAdapter().plan(
        FakeContext(shipped_answers()),
        _source("2026.2", record_sets=record_sets),
        _pin("2026.2"),
    )
    assert [request.url for request in plan.requests] == urls


@pytest.mark.anyio
@pytest.mark.parametrize("record_sets", [("items",), ("notes",), BOTH])
@pytest.mark.parametrize("ids", [None, REQUESTED])
async def test_every_plan_names_each_artifact_once_whatever_the_letter_case(
    record_sets: tuple[str, ...], ids: tuple[str, ...] | None
) -> None:
    """Of the plans of every listed release and selection, none holds two names.

    Two names that are equal, or that differ only in ASCII letter case, would
    collide in a store on a case-insensitive filesystem ("Artifacts" in the
    lock specification), so a plan refuses them.
    """
    context = FakeContext(shipped_answers())
    adapter = FixtureAdapter()
    resolution = await adapter.resolve(context, _source())
    assert resolution.releases is not None
    for listed in resolution.releases:
        plan = await adapter.plan(
            context, _source(listed.release, ids, record_sets), _pin(listed.release)
        )
        names = [
            request.artifact
            for request in plan.requests
            if request.artifact is not None
        ]
        assert len({name.encode().lower() for name in names}) == len(names)
        expected = [items_name(listed.release)] if "items" in record_sets else []
        assert names == expected


@pytest.mark.anyio
async def test_plan_refuses_a_pin_without_a_release() -> None:
    """The fixture lists releases, so the core never pins it as rolling."""
    with raises_exactly(
        InternalError, "the core resolved a pin of the fixture without a release"
    ):
        await FixtureAdapter().plan(
            FakeContext(shipped_answers()),
            _source(),
            Pin(kind="rolling", as_of=None, release=None),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("release", "items"), [("2026.1", ITEMS_2026_1), ("2026.2", ITEMS_2026_2)]
)
async def test_a_release_gives_its_items_and_the_current_notes(
    release: str, items: list[dict[str, object]]
) -> None:
    """Every item of the release, and every note, when the recipe names no ID."""
    _, tables = await _run(_source(release))
    assert tables == {ITEMS: items, NOTES: NOTE_ROWS}


@pytest.mark.anyio
async def test_the_tables_keep_control_and_bidirectional_characters() -> None:
    """U+001B, U+000D, U+0007, U+202E, and U+2066 reach the notes unchanged."""
    _, tables = await _run(_source("2026.2"))
    text = "".join(str(row["text"]) for row in tables[NOTES])
    for character in ("\x1b", "\r", "\x07", "\u202e", "\u2066"):
        assert character in text


@pytest.mark.anyio
async def test_a_selection_keeps_only_the_requested_ids() -> None:
    """A removed ID and an absent ID give no record; a present one does."""
    plan, tables = await _run(_source("2026.2", REQUESTED))
    assert tables == {ITEMS: [ITEMS_2026_2[0]], NOTES: [NOTE_ROWS[0]]}
    assert plan.missing == {"a000": "removed", "a003": "removed"}


@pytest.mark.anyio
async def test_a_selection_that_no_record_answers_yields_no_batch() -> None:
    """An ID that no file holds gives neither a record nor an empty batch."""
    _, tables = await _run(_source("2026.1", ["z999"]))
    assert tables == {}


@pytest.mark.anyio
async def test_a_large_release_is_yielded_in_batches() -> None:
    """At most `BATCH_ROWS` records a batch, in the file's order."""
    count = BATCH_ROWS + 476
    tokens = [f"{number:04d}" for number in range(count)]
    lines = "".join(
        json.dumps(
            {
                "comment": None,
                "first_public": "2026",
                "id": token,
                "mass": None,
                "name": token,
                "revision": 1,
                "tags": [],
            }
        )
        + "\n"
        for token in tokens
    ).encode()
    packed = gzip.compress(lines, mtime=0)
    index = {
        "ids": tokens,
        "items": {"size": len(packed), "unpacked": len(lines)},
        "removed": [],
    }
    context = FakeContext(
        {index_url("big"): json.dumps(index).encode(), items_url("big"): packed},
        chunk=4096,
    )
    source = _source("big", record_sets=["items"])
    adapter = FixtureAdapter()
    plan = await adapter.plan(context, source, _pin("big"))
    (retrieved,) = await adapter.fetch(context, plan)
    sizes: list[int] = []
    ids: list[object] = []
    async for name, batch in adapter.normalize(context, source, retrieved):
        assert name == ITEMS
        sizes.append(batch.num_rows)
        ids.extend(batch.column("fixture_id").to_pylist())
    assert sizes == [BATCH_ROWS, 476]
    assert ids == tokens


@pytest.mark.anyio
async def test_a_listing_with_a_renamed_member_ends_the_run_with_exit_code_6() -> None:
    """The renamed member is a typed error from upstream, never a null."""
    answers = shipped_answers()
    listing = json.loads(answers[LISTING_URL])
    listing["marker"] = listing.pop("state")
    answers[LISTING_URL] = json.dumps(listing).encode()
    await _refused(
        FixtureAdapter().resolve(FakeContext(answers), _source()),
        ColumnMismatchError,
        "the release listing has a member that its schema does not name",
    )


@pytest.mark.anyio
async def test_an_item_without_a_member_ends_the_run_with_exit_code_6() -> None:
    """A missing member of an item is a typed error from upstream."""
    answers = shipped_answers()
    lines = gzip.decompress(answers[items_url("2026.1")]).decode().splitlines()
    item = json.loads(lines[1])
    del item["mass"]
    lines[1] = json.dumps(item)
    content = ("\n".join(lines) + "\n").encode()
    answers[items_url("2026.1")] = packed = gzip.compress(content, mtime=0)
    index = json.loads(answers[index_url("2026.1")])
    index["items"] = {"size": len(packed), "unpacked": len(content)}
    answers[index_url("2026.1")] = json.dumps(index).encode()
    await _refused(
        _run(_source(record_sets=["items"]), FakeContext(answers)),
        ColumnMismatchError,
        "line 2 of the items file lacks the member mass",
    )


@pytest.mark.anyio
async def test_an_items_file_larger_than_its_index_says_is_refused() -> None:
    """Decoded content past the declared size is an error from upstream."""
    answers = shipped_answers()
    index = json.loads(answers[index_url("2026.1")])
    index["items"]["unpacked"] -= 1
    answers[index_url("2026.1")] = json.dumps(index).encode()
    await _refused(
        _run(_source(record_sets=["items"]), FakeContext(answers)),
        InvalidRecordValueError,
        "the items file decodes to more bytes than its release index declares",
    )


class _UnplannedContext(FakeContext):
    """A context that loses a download's request, which none of provsnap's does."""

    @override
    async def download(self, request: PlannedRequest) -> Retrieved:
        retrieved = await super().download(request)
        return Retrieved(
            request=None,
            shown_url=retrieved.shown_url,
            raw_sha256=retrieved.raw_sha256,
            content_sha256=retrieved.content_sha256,
            size=retrieved.size,
            content_encoding=retrieved.content_encoding,
            body=self.blobs[retrieved.raw_sha256],
        )


class _FileContext(FakeContext):
    """A context that answers an API read as a file, which none of provsnap's does."""

    @override
    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        _ = (body, content_type)
        url = request.url if isinstance(request, PlannedRequest) else request
        return await self.download(
            PlannedRequest(url=url, response_class=ResponseClass.FILE, normalized=False)
        )


@pytest.mark.anyio
async def test_normalize_refuses_an_artifact_that_it_did_not_plan() -> None:
    """An artifact without its planned request is an internal error."""
    context = _UnplannedContext(shipped_answers())
    adapter = FixtureAdapter()
    source = _source(record_sets=["items"])
    plan = await adapter.plan(context, source, _pin("2026.1"))
    (retrieved,) = await adapter.fetch(context, plan)
    with raises_exactly(
        InternalError, "the fixture normalizes only an artifact that it planned so"
    ):
        async for pair in adapter.normalize(context, source, retrieved):
            del pair


@pytest.mark.anyio
async def test_normalize_refuses_a_request_planned_not_to_be_normalized() -> None:
    """Every request of the fixture is normalized, so another is an internal error."""
    context = FakeContext(shipped_answers())
    request = PlannedRequest(
        url=NOTES_URL, response_class=ResponseClass.API, normalized=False
    )
    retrieved = await context.read_api(request)
    with raises_exactly(
        InternalError, "the fixture normalizes only an artifact that it planned so"
    ):
        async for pair in FixtureAdapter().normalize(context, _source(), retrieved):
            del pair


@pytest.mark.anyio
async def test_an_api_read_without_a_body_is_an_internal_error() -> None:
    """A context of provsnap's answers an API read with its body."""
    with raises_exactly(
        InternalError, "the context answered an API read without its body"
    ):
        await FixtureAdapter().resolve(_FileContext(shipped_answers()), _source())


def test_the_record_batches_follow_the_declared_schemas() -> None:
    """Both schemas start with the three reserved columns, then `fixture_id`."""
    for schema in (ITEMS_SCHEMA, NOTES_SCHEMA):
        assert schema.names[:4] == [
            "_id",
            "_public_on",
            "_public_precision",
            "fixture_id",
        ]
        assert schema.field("_public_on").type == pa.date32()
        assert not schema.field("_id").nullable
