# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The fixture adapter, `FixtureAdapter`, with its declarations.

`provsnap.sources.fixture` describes the adapter, and the data's
`README.md` describes the data. The adapter reads nothing but what its
context answers: it never opens a file, and the engine serves the data from
the package at `ORIGIN`.
"""

from collections.abc import AsyncIterator, Mapping
from types import MappingProxyType
from typing import override

import pyarrow as pa

from provsnap._core.errors import InternalError
from provsnap.sources import (
    AdapterContext,
    BaseAdapter,
    Ceilings,
    ColumnRole,
    MissingReason,
    NormalizedSource,
    Pin,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    Release,
    Resolution,
    ResponseClass,
    Retrieved,
    SelectionRule,
)
from provsnap.sources.fixture.responses import (
    ID_PATTERN,
    Item,
    Note,
    read_index,
    read_items,
    read_listing,
    read_notes,
)

__all__ = [
    "BATCH_ROWS",
    "ITEMS",
    "ITEMS_SCHEMA",
    "ITEM_ID_PREFIX",
    "LISTING_URL",
    "MAX_BYTES",
    "MAX_REQUESTS",
    "NOTES",
    "NOTES_SCHEMA",
    "NOTES_URL",
    "NOTE_ID_PREFIX",
    "ORIGIN",
    "FixtureAdapter",
    "index_url",
    "items_name",
    "items_url",
]

ORIGIN = "https://fixtures.provsnap.invalid"
"""The fixture's one origin, under the reserved top-level name `.invalid`."""

LISTING_URL = f"{ORIGIN}/releases.json"
"""The URL of the release listing."""

NOTES_URL = f"{ORIGIN}/notes.json"
"""The URL of the notes, which hold the current state only."""

MAX_REQUESTS = 100
"""The most requests that a run may send the fixture's origin."""

MAX_BYTES = 64 * 1024 * 1024
"""The most bytes that a run's file downloads from the fixture may declare."""

BATCH_ROWS = 1024
"""The most records in one batch that `normalize` yields."""

ITEMS = "fixture.items"
"""The record set of the items of the pinned release, tier `exact`."""

NOTES = "fixture.notes"
"""The record set of the current notes, tier `forward`."""

ITEM_ID_PREFIX = "fixture.item"
"""The prefix of each `_id` of `fixture.items`, its name in the singular."""

NOTE_ID_PREFIX = "fixture.note"
"""The prefix of each `_id` of `fixture.notes`, its name in the singular."""

_PUBLIC_ON = ColumnRole(
    role="date.public", basis="first_public", bound="exact", accession=True
)
_RESERVED = (
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32()),
    pa.field("_public_precision", pa.string(), nullable=False),
)
_FIXTURE_ID = pa.field("fixture_id", pa.string(), nullable=False)

ITEMS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        _FIXTURE_ID,
        pa.field("name", pa.string(), nullable=False),
        pa.field("mass", pa.float64()),
        pa.field("tags", pa.list_(pa.string()), nullable=False),
        pa.field("revision", pa.int64(), nullable=False),
        pa.field("comment", pa.string()),
    ]
)
"""The Arrow schema of `fixture.items`, whose `comment` is not hashed."""

NOTES_SCHEMA = pa.schema(
    [*_RESERVED, _FIXTURE_ID, pa.field("text", pa.string(), nullable=False)]
)
"""The Arrow schema of `fixture.notes`."""

_ITEMS_DECLARATION = RecordSetDeclaration(
    schema=ITEMS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _PUBLIC_ON,
        "mass": ColumnRole(role="property", unit="Da", method="computed"),
    },
    hashed=frozenset(ITEMS_SCHEMA.names) - {"comment"},
    id_prefix=ITEM_ID_PREFIX,
    tier="exact",
    inputs="listed",
    selected_by="fixture_id",
)

_NOTES_DECLARATION = RecordSetDeclaration(
    schema=NOTES_SCHEMA,
    roles={"_id": ColumnRole(role="key"), "_public_on": _PUBLIC_ON},
    hashed=frozenset(NOTES_SCHEMA.names),
    id_prefix=NOTE_ID_PREFIX,
    tier="forward",
    inputs="observed",
    selected_by="fixture_id",
)


def index_url(release: str) -> str:
    """Return the URL of one release's index.

    Args:
        release: The release identifier.

    Returns:
        The URL.
    """
    return f"{ORIGIN}/index-{release}.json"


def items_name(release: str) -> str:
    """Return the filename of one release's items file, its artifact's name.

    Args:
        release: The release identifier.

    Returns:
        The filename, `items-<release>.jsonl.gz`.
    """
    return f"items-{release}.jsonl.gz"


def items_url(release: str) -> str:
    """Return the URL of one release's items file.

    Args:
        release: The release identifier.

    Returns:
        The URL.
    """
    return f"{ORIGIN}/{items_name(release)}"


class FixtureAdapter(BaseAdapter):
    """The adapter of the source `fixture`, over the data that provsnap ships.

    `resolve` reads the release listing. `plan` reads the pinned release's
    index, plans the release's items file for `fixture.items` and the
    notes for `fixture.notes`, and reports each requested ID that the index
    lists as removed. `normalize` turns the items file and the notes into
    record batches, each limited to the requested IDs when the recipe names
    any.
    """

    id = "fixture"
    hosts = (ORIGIN,)
    normalize_version = 1
    record_sets: Mapping[str, RecordSetDeclaration] = MappingProxyType(
        {ITEMS: _ITEMS_DECLARATION, NOTES: _NOTES_DECLARATION}
    )
    selection = SelectionRule(
        parts=frozenset({"ids", "ids_file", "record_sets"}),
        id_pattern=ID_PATTERN,
        default_record_sets=frozenset({"items", "notes"}),
    )
    ceilings = Ceilings(max_requests={ORIGIN: MAX_REQUESTS}, max_bytes=MAX_BYTES)

    @override
    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read the release listing.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized; the listing is the same
                for every selection.

        Returns:
            The listed releases, and the listing's state marker.
        """
        del source
        listing = read_listing(_body(await context.read_api(LISTING_URL)))
        return Resolution(
            releases=tuple(
                Release(release=listed.release, date=listed.date)
                for listed in listing.releases
            ),
            upstream_state=listing.state,
        )

    @override
    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Read the pinned release's index, and plan the selected record sets.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized.
            pin: The pin, which names a release, because the fixture lists
                releases.

        Returns:
            A request for the release's items file when `items` is
            selected, and one for the notes when `notes` is, in that order;
            and each requested ID that the index lists as removed, with the
            reason `removed`.

        Raises:
            InternalError: If the pin names no release.
        """
        release = pin.release
        if release is None:
            msg = "the core resolved a pin of the fixture without a release"
            raise InternalError(msg)
        index = read_index(_body(await context.read_api(index_url(release))))
        requests: list[PlannedRequest] = []
        if "items" in source.record_sets:
            requests.append(
                PlannedRequest(
                    url=items_url(release),
                    response_class=ResponseClass.FILE,
                    normalized=True,
                    size=index.items.size,
                    unpacked=index.items.unpacked,
                    artifact=items_name(release),
                )
            )
        if "notes" in source.record_sets:
            requests.append(
                PlannedRequest(
                    url=NOTES_URL, response_class=ResponseClass.API, normalized=True
                )
            )
        removed: MissingReason = "removed"
        missing = {
            token: removed for token in source.ids or () if token in index.removed
        }
        return Plan(requests=tuple(requests), missing=missing)

    @override
    async def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Turn the items file or the notes into record batches.

        The items file is read whole through `context.read_blob`, and only
        once that read has ended, so every record comes from bytes whose
        digest was checked. A record is yielded for each item or note whose
        ID the recipe requests, or for each one when it requests none.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized.
            retrieved: The items file or the notes, as `plan` requested them.

        Yields:
            `fixture.items` or `fixture.notes`, with batches of at most
            `BATCH_ROWS` records, in the order of the file or response; none
            when no record is selected.

        Raises:
            InternalError: If the artifact was not planned for normalizing.
        """
        request = retrieved.request
        if request is None or not request.normalized:
            msg = "the fixture normalizes only an artifact that it planned so"
            raise InternalError(msg)
        wanted = None if source.ids is None else frozenset(source.ids)
        if request.response_class is ResponseClass.FILE:
            chunks = [chunk async for chunk in context.read_blob(retrieved.raw_sha256)]
            name, schema = ITEMS, ITEMS_SCHEMA
            rows = [
                _item_row(item)
                for item in read_items(chunks, request.unpacked)
                if wanted is None or item.id in wanted
            ]
        else:
            name, schema = NOTES, NOTES_SCHEMA
            rows = [
                _note_row(note)
                for note in read_notes(_body(retrieved))
                if wanted is None or note.id in wanted
            ]
        for start in range(0, len(rows), BATCH_ROWS):
            batch = rows[start : start + BATCH_ROWS]
            yield name, pa.RecordBatch.from_pylist(batch, schema=schema)


def _body(retrieved: Retrieved) -> bytes:
    if retrieved.body is None:
        msg = "the context answered an API read without its body"
        raise InternalError(msg)
    return retrieved.body


def _item_row(item: Item) -> dict[str, object]:
    return {
        "_id": f"{ITEM_ID_PREFIX}:{item.id}",
        "_public_on": item.first_public.day,
        "_public_precision": item.first_public.precision.value,
        "fixture_id": item.id,
        "name": item.name,
        "mass": item.mass,
        "tags": list(item.tags),
        "revision": item.revision,
        "comment": item.comment,
    }


def _note_row(note: Note) -> dict[str, object]:
    return {
        "_id": f"{NOTE_ID_PREFIX}:{note.id}",
        "_public_on": note.first_public.day,
        "_public_precision": note.first_public.precision.value,
        "fixture_id": note.id,
        "text": note.text,
    }
