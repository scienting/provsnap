# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The toy source's declarations and upstream, held in memory, and its scenarios.

The toy source declares two record sets: `toy.items`, read from a pinned
file of each release, and `toy.notes`, read from an API response. It has two
releases, each with an index of the IDs it removed and
the size of its file of items, a gzip file of JSON lines; and one notes
response, current only. Release `2` holds the items `abc`, `def`, and `ghi`,
and lists `old` as removed. The default selection requests `abc`, `def`,
`old`, and `zzz`, of which upstream has no `zzz` and no longer serves `old`,
so the answers leave out those two records.
"""

import gzip
import json
from collections.abc import Mapping
from types import MappingProxyType

import pyarrow as pa
from exact_errors import untyped

from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.selection import MissingReason
from provsnap._ports import (
    Ceilings,
    ColumnRole,
    RecordSetDeclaration,
    SelectionRule,
)
from provsnap.testing import Scenario

HOST = "https://toy.provsnap.invalid"
"""The toy source's one declared host."""

ELSEWHERE = "https://elsewhere.provsnap.invalid"
"""A host that the toy source does not declare."""

RELEASES_URL = f"{HOST}/releases.json"
NOTES_URL = f"{HOST}/notes.json"

ITEMS_SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
        pa.field("name", pa.string()),
        pa.field("sizes", pa.list_(pa.int64())),
    ]
)
"""The declared schema of `toy.items`."""

NOTES_SCHEMA = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32()),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("item", pa.string(), nullable=False),
        pa.field("note", pa.string(), nullable=False),
    ]
)
"""The declared schema of `toy.notes`."""

_ROLES = {
    "_id": ColumnRole(role="key"),
    "_public_on": ColumnRole(
        role="date.public", basis="public", bound="exact", accession=True
    ),
}


class ToyDeclarations:
    """The six declarations of the toy source's adapter."""

    id = "toy"
    hosts = (HOST,)
    normalize_version = 1
    record_sets = MappingProxyType(
        {
            "toy.items": RecordSetDeclaration(
                schema=ITEMS_SCHEMA,
                roles=_ROLES,
                hashed=frozenset(ITEMS_SCHEMA.names),
                id_prefix="toy.item",
                tier="exact",
                inputs="listed",
                selected_by="item",
            ),
            "toy.notes": RecordSetDeclaration(
                schema=NOTES_SCHEMA,
                roles=_ROLES,
                hashed=frozenset(NOTES_SCHEMA.names),
                id_prefix="toy.note",
                tier="forward",
                inputs="observed",
                selected_by="item",
            ),
        }
    )
    selection = SelectionRule(
        parts=frozenset({"ids", "ids_file", "record_sets"}),
        id_pattern="^[a-z]{3}$",
        default_record_sets=frozenset({"items", "notes"}),
    )
    ceilings = Ceilings(max_requests={HOST: 10}, max_bytes=1_000_000)


RELEASES = (
    Release(release="1", date="2026-01-05"),
    Release(release="2", date="2026-02-02"),
)
"""The release listing."""

ITEMS = {
    "1": [
        {"item": "abc", "name": "Alpha", "sizes": [1, 2], "public": "2026-01-02"},
        {"item": "old", "name": "Old", "sizes": [], "public": "2026-01-03"},
    ],
    "2": [
        {"item": "abc", "name": "Alpha", "sizes": [1, 2], "public": "2026-01-02"},
        {"item": "def", "name": "Delta", "sizes": [3], "public": "2026-01-20"},
        {"item": "ghi", "name": None, "sizes": None, "public": None},
    ],
}
"""Each release's items, as its file holds them."""

REMOVED = {"1": [], "2": ["old"]}
"""The IDs that each release's index lists as removed."""

NOTES = [
    {"item": "abc", "note": "first", "public": "2026-01-02"},
    {"item": "ghi", "note": "second", "public": "2026-01-25"},
]
"""The notes, which upstream serves as they are now."""

REQUESTED = ("abc", "def", "old", "zzz")
"""The IDs that the default selection requests."""

OMITTED: Mapping[str, MissingReason] = MappingProxyType(
    {"old": "removed", "zzz": "not_found"}
)
"""The requested IDs whose record the answers leave out, with their reasons."""


def index_url(release: str | None) -> str:
    """Give the URL of a release's index.

    Args:
        release: The release.

    Returns:
        The URL.
    """
    return f"{HOST}/{release}/index.json"


def items_url(release: str | None) -> str:
    """Give the URL of a release's file of items.

    Args:
        release: The release.

    Returns:
        The URL.
    """
    return f"{HOST}/{release}/items.jsonl.gz"


def items_file(release: str) -> bytes:
    """Write a release's file of items, the same bytes every time.

    Args:
        release: The release.

    Returns:
        The gzip file of one JSON object a line.
    """
    lines = "".join(f"{json.dumps(item)}\n" for item in ITEMS[release])
    return gzip.compress(lines.encode(), mtime=0)


def answers() -> dict[str, bytes]:
    """Give the bytes that answer each of the toy source's URLs.

    Returns:
        The answers, by URL.
    """
    listing = [{"release": one.release, "date": one.date} for one in RELEASES]
    answered = {
        RELEASES_URL: json.dumps(listing).encode(),
        NOTES_URL: json.dumps(NOTES).encode(),
    }
    for release in ITEMS:
        items = items_file(release)
        index = {"removed": REMOVED[release], "size": len(items)}
        answered[index_url(release)] = json.dumps(index).encode()
        answered[items_url(release)] = items
    return answered


def toy_source(
    *,
    ids: tuple[str, ...] | None = REQUESTED,
    release: str = "2",
    record_sets: tuple[str, ...] | None = None,
) -> NormalizedSource:
    """Normalize a recipe's selection of the toy source, as a run does.

    Args:
        ids: The requested IDs, or `None` for every ID of the release.
        release: The release that the recipe states.
        record_sets: The short names of the requested record sets, or `None`
            for the default, both.

    Returns:
        The normalized source.
    """
    lines = ['name = "toy"', 'version = "1"', "[[source]]", 'id = "toy"']
    lines.append(f'release = "{release}"')
    lines.append("[source.select]")
    if ids is not None:
        lines.append(f"ids = {json.dumps(list(ids))}")
    if record_sets is not None:
        lines.append(f"record_sets = {json.dumps(list(record_sets))}")
    # The declarations alone, since the toys, which hold the methods, import
    # this module.
    return Scenario.source_from_recipe(untyped(ToyDeclarations), "\n".join(lines))


def toy_scenario(
    *,
    source: NormalizedSource | None = None,
    omitted: Mapping[str, MissingReason] = OMITTED,
) -> Scenario:
    """Give the suite a scenario of the toy source.

    Args:
        source: The normalized source, or `None` for the default selection.
        omitted: The requested IDs whose record the answers leave out,
            with the reason that the accounting must give each.

    Returns:
        The scenario, with the release listing and every answer.
    """
    return Scenario(
        source=toy_source() if source is None else source,
        releases=RELEASES,
        answers=answers(),
        omitted=omitted,
    )
