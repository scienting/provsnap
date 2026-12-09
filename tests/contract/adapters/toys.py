# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The toy adapters: one that keeps every rule, and one for each rule it can break.

`Toy` resolves the toy source's releases from its listing, plans the file of
items of the pinned release and the notes response, fetches them through its
context one at a time, and normalizes the records of the requested IDs. Every
other adapter here is `Toy` with one change. Most changes break one rule of
the adapter contract suite and no other, and the tests name, for each, the
exact violations that the suite must return. The rest keep every rule in a
form that the suite must accept, as their docstrings say.
"""

import dataclasses
import datetime as dt
import gzip
import json
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping
from contextlib import aclosing, suppress
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NamedTuple, Self, override

import pyarrow as pa
from contract.adapters.world import (
    ELSEWHERE,
    HOST,
    ITEMS_SCHEMA,
    NOTES_SCHEMA,
    NOTES_URL,
    RELEASES,
    RELEASES_URL,
    ToyDeclarations,
    index_url,
    items_url,
)
from exact_errors import untyped

from provsnap._core.canonical import MAX_INTEGER
from provsnap._core.errors import InternalError
from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.selection import Pin
from provsnap._ports import (
    AdapterContext,
    Method,
    Plan,
    PlannedRequest,
    Request,
    Resolution,
    ResponseClass,
    Retrieved,
)

type Row = dict[str, Any]


def _json(retrieved: Retrieved) -> Any:  # noqa: ANN401 - parsed JSON of any shape
    return json.loads(retrieved.body or b"")


def _requested(source: NormalizedSource, rows: Iterable[Row]) -> list[Row]:
    return [row for row in rows if source.ids is None or row["item"] in source.ids]


def _batch(schema: pa.Schema, prefix: str, rows: list[Row]) -> pa.RecordBatch:
    # One record for each row, its `_id` built from the item's ID.
    records = [
        {
            "_id": f"{prefix}:{row['item']}",
            "_public_on": (
                None if row["public"] is None else dt.date.fromisoformat(row["public"])
            ),
            "_public_precision": "unknown" if row["public"] is None else "day",
            **{name: row[name] for name in schema.names if not name.startswith("_")},
        }
        for row in rows
    ]
    return pa.RecordBatch.from_pylist(records, schema=schema)


class ToyMethods:
    """The four methods of the toy source's adapter, without its declarations."""

    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read the release listing."""
        del source
        listing = _json(await context.read_api(RELEASES_URL))
        return Resolution(
            releases=tuple(
                Release(release=one["release"], date=one["date"]) for one in listing
            )
        )

    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Read the pinned release's index, and plan the requested record sets."""
        index = _json(await context.read_api(index_url(pin.release)))
        removed = _requested(source, ({"item": one} for one in index["removed"]))
        requests: list[PlannedRequest] = []
        if "items" in source.record_sets:
            requests.append(
                PlannedRequest(
                    url=items_url(pin.release),
                    response_class=ResponseClass.FILE,
                    normalized=True,
                    size=index["size"],
                    artifact="items.jsonl.gz",
                )
            )
        if "notes" in source.record_sets:
            requests.append(
                PlannedRequest(
                    url=NOTES_URL, response_class=ResponseClass.API, normalized=True
                )
            )
        return Plan(
            requests=tuple(requests),
            missing={row["item"]: "removed" for row in removed},
        )

    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Send the plan's requests one at a time, in order."""
        retrieved: list[Retrieved] = []
        for request in plan.requests:
            if request.response_class is ResponseClass.API:
                retrieved.append(await context.read_api(request))
            else:
                retrieved.append(await context.download(request))
        return tuple(retrieved)

    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield the records of the requested IDs, one batch an artifact."""
        if retrieved.body is None:
            chunks = [chunk async for chunk in context.read_blob(retrieved.raw_sha256)]
            lines = gzip.decompress(b"".join(chunks)).decode().splitlines()
            rows = _requested(source, (json.loads(line) for line in lines))
            yield "toy.items", self.items(_batch(ITEMS_SCHEMA, "toy.item", rows))
        else:
            rows = _requested(source, _json(retrieved))
            yield "toy.notes", _batch(NOTES_SCHEMA, "toy.note", rows)

    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Give the batch of items to yield, which a broken toy changes."""
        return batch


class Toy(ToyMethods, ToyDeclarations):
    """An adapter of the toy source that keeps every rule of the protocol."""


class LacksFetch(ToyDeclarations):
    """Declares the toy source, and has each method but `fetch`."""

    resolve = ToyMethods.resolve
    plan = ToyMethods.plan
    normalize = ToyMethods.normalize
    items = ToyMethods.items


class ResolvesToReleases(Toy):
    """Returns the tuple of releases from `resolve`, not a `Resolution`."""

    @override
    async def resolve(self, context: AdapterContext, source: NormalizedSource) -> Any:
        """Unwrap the resolution."""
        resolution = await super().resolve(context, source)
        return resolution.releases


class MisreadsListing(Toy):
    """Drops the first release of the listing that it reads."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Return the releases after the first."""
        resolution = await super().resolve(context, source)
        return Resolution(releases=(resolution.releases or ())[1:])


class ResolvesNoReleases(Toy):
    """Resolves as a rolling source, though upstream lists releases."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Return no releases."""
        await super().resolve(context, source)
        return Resolution(releases=None)


class ResolvesInOtherOrder(Toy):
    """Returns the listing's releases newest first, which keeps every rule."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Reverse the releases."""
        resolution = await super().resolve(context, source)
        return Resolution(releases=tuple(reversed(resolution.releases or ())))


def _resolve_at_once(
    self: Toy, context: AdapterContext, source: NormalizedSource
) -> Resolution:
    # A `resolve` that is a plain function, and so returns nothing to await.
    del self, context, source
    return Resolution(releases=RELEASES)


class ResolvesAtOnce(Toy):
    """Resolves in a plain function, whose `Resolution` cannot be awaited."""

    resolve = untyped(_resolve_at_once)


def _plan_at_once(
    self: Toy, context: AdapterContext, source: NormalizedSource, pin: Pin
) -> Plan:
    # A `plan` that is a plain function, and so returns nothing to await.
    del self, context, source, pin
    return Plan(requests=(), missing={})


class PlansAtOnce(Toy):
    """Plans in a plain function, whose `Plan` cannot be awaited."""

    plan = untyped(_plan_at_once)


def _fetch_at_once(
    self: Toy, context: AdapterContext, plan: Plan
) -> tuple[Retrieved, ...]:
    # A `fetch` that is a plain function, and so returns nothing to await.
    del self, context, plan
    return ()


class FetchesAtOnce(Toy):
    """Fetches in a plain function, whose tuple cannot be awaited."""

    fetch = untyped(_fetch_at_once)


class _OwnPlan(Plan):
    """A subclass of `Plan`, of the adapter's own."""

    __slots__ = ()


class PlansOwnClass(Toy):
    """Returns its plan as an instance of a subclass of `Plan`."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Copy the plan into the subclass."""
        plan = await super().plan(context, source, pin)
        return _OwnPlan(requests=plan.requests, missing=plan.missing)


class _OwnResolution(Resolution):
    """A subclass of `Resolution`, of the adapter's own."""

    __slots__ = ()


class ResolvesToOwnClass(Toy):
    """Returns its resolution as an instance of a subclass of `Resolution`."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Copy the resolution into the subclass."""
        resolution = await super().resolve(context, source)
        return _OwnResolution(releases=resolution.releases)


class PlansRequestsAlone(Toy):
    """Returns the plan's requests from `plan`, not a `Plan`."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Any:
        """Unwrap the plan."""
        plan = await super().plan(context, source, pin)
        return plan.requests


class PlansEveryRecordSet(Toy):
    """Plans and normalizes every record set, whatever the selection requests."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Plan as if the selection requested both record sets."""
        every = source.model_copy(update={"record_sets": ("items", "notes")})
        return await super().plan(context, every, pin)


class FetchesInReverse(Toy):
    """Returns the retrieved artifacts in the reverse of plan order."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Reverse them."""
        return tuple(reversed(await super().fetch(context, plan)))


class FetchesAsList(Toy):
    """Returns the retrieved artifacts as a list, not a tuple."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> Any:
        """Return a list."""
        return [*await super().fetch(context, plan)]


class FetchesOneMore(Toy):
    """Returns its last retrieved artifact twice, one more than the plan's."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Repeat the last."""
        fetched = await super().fetch(context, plan)
        return (*fetched, fetched[-1])


class FetchesAllButLast(Toy):
    """Returns its retrieved artifacts without the last, one fewer than the plan's."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Drop the last."""
        fetched = await super().fetch(context, plan)
        return fetched[:-1]


class FetchesNotesByUrl(Toy):
    """Reads the planned notes by their URL, so the artifact has no request."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Read each API response by its URL."""
        retrieved: list[Retrieved] = []
        for request in plan.requests:
            if request.response_class is ResponseClass.API:
                retrieved.append(await context.read_api(request.url))
            else:
                retrieved.append(await context.download(request))
        return tuple(retrieved)


class LacksCeilings(ToyMethods):
    """Declares five of the six declarations, and no ceilings."""

    id = ToyDeclarations.id
    hosts = ToyDeclarations.hosts
    normalize_version = ToyDeclarations.normalize_version
    record_sets = ToyDeclarations.record_sets
    selection = ToyDeclarations.selection


class DeclaresUppercaseHost(Toy):
    """Declares its host with an uppercase letter, which no origin's text has."""

    hosts = ("https://Toy.provsnap.invalid",)


class ReadsUndeclaredHost(Toy):
    """Reads an index on a host that it does not declare, while planning."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Read another host's index first."""
        await context.read_api(f"{ELSEWHERE}/index.json")
        return await super().plan(context, source, pin)


class SendsToUndeclaredHost(Toy):
    """Sends a request through the transport to a longer host than its own."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Ask the transport for a host whose name starts with the declared one."""
        request = Request(
            method=Method.GET,
            url=f"{HOST}.example/releases.json",
            response_class=ResponseClass.API,
        )
        async with context.transport.send(request):
            pass
        return await super().resolve(context, source)


class IgnoresRefusal(Toy):
    """Reads its own host on another port, and carries on past the refusal."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Try the other port, then read the listing."""
        with suppress(InternalError):
            await context.read_api(f"{HOST}:8443/releases.json")
        return await super().resolve(context, source)


class PlansUndeclaredHost(Toy):
    """Plans a file on a host that it does not declare, which `fetch` downloads."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Add a request for another host's file."""
        plan = await super().plan(context, source, pin)
        extra = PlannedRequest(
            url=f"{ELSEWHERE}/extra.bin",
            response_class=ResponseClass.FILE,
            normalized=False,
            size=1,
        )
        return Plan(requests=(*plan.requests, extra), missing=plan.missing)


class NormalizesFromUndeclaredHost(Toy):
    """Reads another host's notes while normalizing its own."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Read the other host first, for the notes."""
        if retrieved.body is not None:
            await context.read_api(f"{ELSEWHERE}/notes.json")
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for pair in pairs:
                yield pair


class PlansOneUrlTwice(Toy):
    """Plans the notes a second time, not normalized."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Add a second request for the notes."""
        plan = await super().plan(context, source, pin)
        again = PlannedRequest(
            url=NOTES_URL, response_class=ResponseClass.API, normalized=False
        )
        return Plan(requests=(*plan.requests, again), missing=plan.missing)


class PlansBeyondEveryCeiling(Toy):
    """Plans two files, each declared at the largest size, past every ceiling.

    A plan over a ceiling breaks no rule of the protocol, since a run's flags
    may raise the ceiling, so this adapter keeps every rule.
    """

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Declare the items at the largest size, and plan the first release's."""
        plan = await super().plan(context, source, pin)
        largest = [
            dataclasses.replace(request, size=MAX_INTEGER)
            for request in plan.requests
            if request.response_class is ResponseClass.FILE
        ]
        first = PlannedRequest(
            url=items_url("1"),
            response_class=ResponseClass.FILE,
            normalized=False,
            size=MAX_INTEGER,
        )
        others = [
            request
            for request in plan.requests
            if request.response_class is not ResponseClass.FILE
        ]
        return Plan(requests=(*largest, first, *others), missing=plan.missing)


class YieldsUndeclaredRecordSet(Toy):
    """Yields the notes a second time, under a record set it does not declare."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield each pair, and the notes again as `toy.extras`."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield name, batch
                if name == "toy.notes":
                    yield "toy.extras", batch


class YieldsOtherSchema(Toy):
    """Yields items whose `name` column cannot be null, against its declaration."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Declare the `name` column not nullable."""
        position = ITEMS_SCHEMA.get_field_index("name")
        schema = ITEMS_SCHEMA.set(
            position, pa.field("name", pa.string(), nullable=False)
        )
        return pa.RecordBatch.from_arrays(batch.columns, schema=schema)


class YieldsSchemaMetadata(Toy):
    """Yields items whose schema and `name` field carry metadata, as pandas writes.

    Metadata changes no record, so this adapter keeps every rule.
    """

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Add metadata to the schema and to one field."""
        position = ITEMS_SCHEMA.get_field_index("name")
        named = ITEMS_SCHEMA.field(position).with_metadata({"origin": "names"})
        schema = ITEMS_SCHEMA.set(position, named).with_metadata({"pandas": "{}"})
        return pa.RecordBatch.from_arrays(batch.columns, schema=schema)


class YieldsTable(Toy):
    """Yields its notes as an Arrow table, not a record batch."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Wrap the batch of notes in a table."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                if name == "toy.notes":
                    yield name, untyped(pa.Table.from_batches([batch]))
                else:
                    yield name, batch


class YieldsTriples(Toy):
    """Yields each record-set name and batch with the batch again, three items."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield triples."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield untyped((name, batch, batch))


class YieldsBytesNames(Toy):
    """Yields each record-set name as bytes, not a string."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Encode the names."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield untyped(name.encode()), batch


class _BatchProxy:
    """A record batch behind a proxy whose `__class__` reports `RecordBatch`."""

    def __init__(self, batch: pa.RecordBatch) -> None:
        """Wrap a batch."""
        self._batch = batch

    @property
    @override
    def __class__(self) -> Any:
        """Report the class of a record batch, as a transparent proxy does."""
        return pa.RecordBatch

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the batch."""
        return getattr(self._batch, name)


class YieldsProxyBatches(Toy):
    """Yields each batch through a proxy that `isinstance` takes for a batch.

    It keeps every rule: the engine, like the suite, tests a pair's batch with
    `isinstance`.
    """

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Wrap each batch."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield name, untyped(_BatchProxy(batch))


class YieldsLists(Toy):
    """Yields each record-set name and batch as a list, not a tuple."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield lists."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for pair in pairs:
                yield untyped([*pair])


class _RecordSetName(StrEnum):
    """The toy's record-set names, as members of a string enumeration."""

    ITEMS = "toy.items"
    NOTES = "toy.notes"


class YieldsEnumNames(Toy):
    """Yields each record-set name as a member of a `StrEnum`, not a `str`."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield members for names."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield _RecordSetName(name), batch


class _NamedPair(NamedTuple):
    """A pair of a record-set name and a record batch, as a named tuple."""

    name: str
    batch: pa.RecordBatch


class YieldsNamedPairs(Toy):
    """Yields each pair as a named tuple, not a tuple."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield named tuples."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield _NamedPair(name, batch)


def _normalize_to_list(
    self: Toy, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
) -> list[tuple[str, pa.RecordBatch]]:
    # A `normalize` that is a plain function, and returns a list.
    del self, context, source, retrieved
    return []


async def _normalize_in_one_await(
    self: Toy, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
) -> list[tuple[str, pa.RecordBatch]]:
    # A `normalize` that is a coroutine function, and returns a list.
    del self, context, source, retrieved
    return []


class NormalizesToList(Toy):
    """Returns a list from `normalize`, which is no asynchronous iterator."""

    normalize = untyped(_normalize_to_list)


class NormalizesInOneAwait(Toy):
    """Returns a list from a coroutine `normalize`, not an asynchronous iterator."""

    normalize = untyped(_normalize_in_one_await)


class _Pairs:
    """An asynchronous iterator that is no generator, over the items of another."""

    def __init__(self, pairs: AsyncIterator[tuple[str, pa.RecordBatch]]) -> None:
        self._pairs = pairs

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> tuple[str, pa.RecordBatch]:
        return await anext(self._pairs)


def _normalize_through_iterator(
    self: Toy, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
    # A `normalize` that is a plain function, and returns an asynchronous
    # iterator of the toy's own pairs.
    return _Pairs(ToyMethods.normalize(self, context, source, retrieved))


class NormalizesThroughIterator(Toy):
    """Returns an asynchronous iterator that is no generator, which keeps the rules."""

    normalize = untyped(_normalize_through_iterator)


class YieldsInvalidUtf8(Toy):
    """Yields items whose names are two bytes that are not UTF-8."""

    column = "name"
    """The string column whose every value the adapter breaks."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Put the invalid bytes in every value of the column."""
        rows = batch.num_rows
        offsets = pa.array(range(0, 2 * rows + 1, 2), type=pa.int32())
        broken = pa.Array.from_buffers(
            pa.string(),
            rows,
            [None, offsets.buffers()[1], pa.py_buffer(b"\xff\xfe" * rows)],
        )
        columns = [*batch.columns]
        columns[ITEMS_SCHEMA.get_field_index(self.column)] = broken
        return pa.RecordBatch.from_arrays(columns, schema=ITEMS_SCHEMA)


class YieldsInvalidUtf8Id(YieldsInvalidUtf8):
    """Yields items whose `_id` values are not UTF-8, which no grammar reads."""

    column = "_id"


class YieldsInvalidUtf8Item(YieldsInvalidUtf8):
    """Yields items whose selection IDs are not UTF-8, so that none answers."""

    column = "item"


class YieldsBrokenOffsets(Toy):
    """Yields items whose `sizes` lists have offsets that go backward."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Replace the sizes with a list array whose second offset goes back."""
        rows = batch.num_rows
        offsets = pa.array([0, *range(rows, 0, -1)], pa.int32())
        values = pa.array(range(rows), pa.int64())
        broken = pa.Array.from_buffers(
            pa.list_(pa.int64()), rows, [None, offsets.buffers()[1]], children=[values]
        )
        columns = [*batch.columns]
        columns[ITEMS_SCHEMA.get_field_index("sizes")] = broken
        return pa.RecordBatch.from_arrays(columns, schema=ITEMS_SCHEMA)


class YieldsBogusPrecision(Toy):
    """Yields items whose `_public_precision` is `bogus`, which is no precision."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Replace every precision."""
        bogus = pa.array(["bogus"] * batch.num_rows, pa.string())
        columns = [*batch.columns]
        columns[ITEMS_SCHEMA.get_field_index("_public_precision")] = bogus
        return pa.RecordBatch.from_arrays(columns, schema=ITEMS_SCHEMA)


class YieldsNullInList(Toy):
    """Yields an item whose `sizes` list holds a null, which no list may."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Put a null in the first item's sizes."""
        sizes = batch.column("sizes").to_pylist()
        sizes[0] = [*sizes[0], None]
        columns = [*batch.columns]
        columns[ITEMS_SCHEMA.get_field_index("sizes")] = pa.array(
            sizes, pa.list_(pa.int64())
        )
        return pa.RecordBatch.from_arrays(columns, schema=ITEMS_SCHEMA)


def _with_ids(batch: pa.RecordBatch, ids: Mapping[int, str]) -> pa.RecordBatch:
    # The batch with the `_id` of each row in `ids` replaced.
    values = batch.column("_id").to_pylist()
    for row, value in ids.items():
        values[row] = value
    columns = [*batch.columns]
    columns[ITEMS_SCHEMA.get_field_index("_id")] = pa.array(values, pa.string())
    return pa.RecordBatch.from_arrays(columns, schema=ITEMS_SCHEMA)


class YieldsMalformedId(Toy):
    """Yields an item whose `_id` holds a space, which the grammar refuses."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Put a space in the second item's `_id`."""
        return _with_ids(batch, {1: "toy.item:d e f"})


class YieldsForeignPrefix(Toy):
    """Yields items whose `_id` values have another prefix than the declared one."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Give every item the prefix `toy.thing`."""
        values = batch.column("item").to_pylist()
        return _with_ids(
            batch, {row: f"toy.thing:{value}" for row, value in enumerate(values)}
        )


class YieldsDuplicateId(Toy):
    """Yields the batch of items twice, so its `_id` values repeat."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield each batch of items twice."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield name, batch
                if name == "toy.items":
                    yield name, batch


class YieldsReservedColumn(Toy):
    """Yields items with a `_license` column, which only the engine writes."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Add the license column."""
        licenses = pa.array(["CC0-1.0"] * batch.num_rows, pa.string())
        return batch.append_column("_license", licenses)


class DropsRecord(Toy):
    """Leaves out the record of `def`, which the file of items holds."""

    dropped = "def"
    """The ID whose item it leaves out."""

    @override
    def items(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Keep the other items."""
        items = batch.column("item").to_pylist()
        return batch.filter(pa.array([item != self.dropped for item in items]))


class DropsRemovedReason(Toy):
    """Reports no ID missing, though the index lists `old` as removed."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Drop the missing IDs."""
        plan = await super().plan(context, source, pin)
        return Plan(requests=plan.requests, missing={})


class ReportsAnsweredIdMissing(DropsRecord):
    """Reports `abc` removed and leaves out its item, and yields notes without `note`.

    Two rules break. The notes' schema is not the declared one, so the suite
    reads no note, though one answers `abc`; and the plan reports `abc`
    missing, whose record the answers hold.
    """

    dropped = "abc"

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Add `abc` to the missing IDs."""
        plan = await super().plan(context, source, pin)
        return Plan(requests=plan.requests, missing={**plan.missing, "abc": "removed"})

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Drop the column `note` of the notes."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                if name == "toy.notes":
                    yield name, batch.drop_columns(["note"])
                else:
                    yield name, batch


class NotesAnswerNoId(Toy):
    """Declares the notes with no `selected_by` column, so that no note answers an ID.

    Each requested ID that a note answers, an item answers too, so this
    adapter keeps every rule.
    """

    record_sets = MappingProxyType(
        {
            **ToyDeclarations.record_sets,
            "toy.notes": dataclasses.replace(
                ToyDeclarations.record_sets["toy.notes"], selected_by=None
            ),
        }
    )


class InventsRecord(Toy):
    """Yields a note for `zzz`, which upstream does not have."""

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncGenerator[tuple[str, pa.RecordBatch]]:
        """Yield each pair, and a made-up note after the notes."""
        async with aclosing(super().normalize(context, source, retrieved)) as pairs:
            async for name, batch in pairs:
                yield name, batch
                if name == "toy.notes":
                    row = {"item": "zzz", "note": "made up", "public": None}
                    yield name, _batch(NOTES_SCHEMA, "toy.note", [row])


class ReportsUnrequestedMissing(Toy):
    """Reports as missing an ID that the selection does not request."""

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Add `nop` to the missing IDs."""
        plan = await super().plan(context, source, pin)
        return Plan(requests=plan.requests, missing={**plan.missing, "nop": "removed"})


class ReturnsForeignRetrieved(Toy):
    """Returns, for the notes, a copy of what its context made."""

    @override
    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Replace the last artifact with an equal copy."""
        retrieved = await super().fetch(context, plan)
        return (*retrieved[:-1], dataclasses.replace(retrieved[-1]))


class ReadsUnansweredUrl(Toy):
    """Reads, while resolving, a URL of its host that upstream does not answer."""

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read a listing that does not exist."""
        del source
        await context.read_api(f"{HOST}/missing.json")
        return Resolution(releases=None)
