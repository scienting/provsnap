# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A lock's three parts from the results of a run, and the lock's bytes.

Implements "The Lock Document" in the lock specification for a lock made from
a recipe, as ADR 0017 divides it and ADR 0082 has it written:

- `content` holds the recipe's name and version, no parent, and each source
  with its pin and its `select`. It lists the pinned artifacts that the record
  sets name as inputs, and one entry for each record set that a selection
  requests, sorted by name, an empty one included. Nothing in it depends on
  the run: no time, URL, host, path, or tool version.
- `licensing` holds the registry that assessed the records, each record set's
  license root and its counts by license, and the verdict of every license
  that a record carries, for redistribution, the one mode of the lock
  specification.
- `context` holds the time, the tool, the adapters, the environment, the
  retrieval manifest's name, row count, and SHA-256, and one retrieval for
  each source.

A record set's entry takes its tier and its inputs from its adapter's
declaration. Its transform is the adapter's normalization: the ID
`<source ID>.normalize`, the adapter's `normalize_version`, empty `params`,
no seed, and no tool; the same inputs give the same records, so `recompute`
is `exact`. `normalize_derivation` holds this rule. A record set with listed
inputs names, in `derived_from`, every pinned artifact that its records were
read from, and `content.artifacts` lists exactly those artifacts of every
record set. One with observed inputs names none: its pinned inputs, if any,
are only in the retrieval manifest.

The lock is written as the file form of "Top Level and General Rules" in the
lock specification suggests: UTF-8, two-space indentation, the member order of
the specification, characters outside ASCII as themselves, and a final
linefeed. Its bytes are then read back through `provsnap._core.reader.read_lock`
before the caller places anything. The lock is provsnap's own, so any
condition that the reader raises is a defect in provsnap, an `InternalError`
(ADR 0013), as is a table stored with another schema than its declaration
describes.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from provsnap._core.adapters import AdapterDeclarations
from provsnap._core.canonical import JsonValue, digest, licensing_id, snapshot_id
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._core.licensing import (
    Mode,
    Registry,
    RegistryReference,
    compute_verdict,
)
from provsnap._core.lock import (
    LOCK_VERSION,
    Adapter,
    Environment,
    Lock,
    Program,
    Retrieval,
)
from provsnap._core.manifest import read_manifest
from provsnap._core.planning import adapter_defect
from provsnap._core.reader import read_lock
from provsnap._core.recipe import Bounds, NormalizedRecipe, NormalizedSource

__all__ = [
    "AssembledLock",
    "PinnedInput",
    "RecordSetResult",
    "RunContext",
    "SourceResult",
    "StoredTable",
    "assemble_lock",
    "normalize_derivation",
]

NORMALIZE = "normalize"
"""The last part of the ID of an adapter's normalization: `<source ID>.normalize`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredTable:
    """One record set's stored table, with the count of each license it carries.

    Attributes:
        records: The number of records.
        schema_sha256: The schema hash of the table's description.
        root_sha256: The data root.
        license_root_sha256: The license root.
        licenses: Each license ID that a record carries, with the number of
            records that carry it; empty for an empty table.
    """

    records: int
    schema_sha256: str
    root_sha256: str
    license_root_sha256: str
    licenses: Mapping[str, int]

    __hash__ = None
    """Not hashable: it holds a mapping, which is not."""

    def __post_init__(self) -> None:
        """Keep a read-only copy of the counts."""
        object.__setattr__(self, "licenses", MappingProxyType(dict(self.licenses)))


@dataclass(frozen=True, slots=True, kw_only=True)
class PinnedInput:
    """A pinned artifact that a record set's records were read from.

    Attributes:
        name: The artifact's filename, as its planned request names it.
        content_sha256: The digest of its content.
    """

    name: str
    content_sha256: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordSetResult:
    """One requested record set, as the run stored it.

    Attributes:
        name: The record set's full name, `<source ID>.<short name>`.
        table: Its stored table.
        inputs: The pinned artifacts that its records were read from, for a
            record set with listed inputs; empty for one with observed
            inputs.
    """

    name: str
    table: StoredTable
    inputs: tuple[PinnedInput, ...] = ()

    __hash__ = None
    """Not hashable: its table holds a mapping, which is not."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceResult:
    """What a run made of one source.

    Attributes:
        source: The normalized source.
        declarations: Its adapter's checked declarations.
        adapter: The adapter's entry in `context.adapters`: the source ID,
            and the distribution and version that supplied it.
        retrieval: The source's entry in `context.retrievals`.
        pin: The source's pin, from `provsnap._core.recipe.resolve_pin`.
        select: The source's `select`, from
            `provsnap._core.planning.account_requested`.
        record_sets: One result for each record set that the selection
            requests, in any order.
    """

    source: NormalizedSource
    declarations: AdapterDeclarations
    adapter: Adapter
    retrieval: Retrieval
    pin: Mapping[str, JsonValue]
    select: Mapping[str, JsonValue]
    record_sets: tuple[RecordSetResult, ...]

    __hash__ = None
    """Not hashable: it holds mappings, which are not."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RunContext:
    """What a lock's `context` records of the run itself.

    Attributes:
        created_at: When the lock is written, as a timestamp string.
        tool: The program that writes it: `provsnap` and its version.
        environment: The environment of the run.
        manifest_name: The retrieval manifest's filename.
        manifest: The retrieval manifest's bytes, from
            `provsnap._core.manifest.manifest_bytes`; empty when the run read
            no blob, and `context.retrieval_manifest` is then null.
    """

    created_at: str
    tool: Program
    environment: Environment
    manifest_name: str
    manifest: bytes


@dataclass(frozen=True, slots=True)
class AssembledLock:
    """A lock that provsnap built, and read back.

    Attributes:
        data: The lockfile's bytes, as the snapshot writer and the user's
            output file take them.
        lock: The lock's model, as `read_lock` read it from `data`.
    """

    data: bytes
    lock: Lock


def normalize_derivation(declarations: AdapterDeclarations) -> dict[str, JsonValue]:
    """Return how the records that an adapter's `normalize` yields are derived.

    This is the one place of the rule: each record set that an adapter
    normalizes takes these two members of its entry in `content`.

    Args:
        declarations: The adapter's checked declarations.

    Returns:
        The entry's `transform`, which is `<source ID>.normalize`, the
        adapter's `normalize_version`, empty `params`, a null seed, and no
        tool; and its `recompute`, which is `exact`.

    Examples:
        >>> from types import SimpleNamespace
        >>> from typing import cast
        >>> fixture = cast(
        ...     "AdapterDeclarations",
        ...     SimpleNamespace(id="fixture", normalize_version=1),
        ... )
        >>> derivation = normalize_derivation(fixture)
        >>> derivation["transform"]["id"], derivation["recompute"]
        ('fixture.normalize', 'exact')
    """
    return {
        "transform": {
            "id": f"{declarations.id}.{NORMALIZE}",
            "version": declarations.normalize_version,
            "params": {},
            "seed": None,
            "tools": [],
        },
        "recompute": "exact",
    }


def assemble_lock(
    recipe: NormalizedRecipe,
    results: Sequence[SourceResult],
    *,
    registry: Registry,
    reference: RegistryReference,
    run: RunContext,
) -> AssembledLock:
    """Build a lock from the results of a run, write it, and read it back.

    Args:
        recipe: The normalized recipe.
        results: One result for each source of the recipe, in any order.
        registry: The license registry that assessed the records.
        reference: The registry's version and the SHA-256 of its file.
        run: What `context` records of the run itself.

    Returns:
        The lock's bytes, and the lock that `read_lock` read from them.

    Raises:
        PluginInvalidError: If a plugin's record set has listed inputs and
            no pinned artifact is given as its input.
        InternalError: If the results are not one for each source, or hold
            not one table for each requested record set, or a result's
            `select` or `pin` contradicts what its source states. If a table
            was stored with another schema than its declaration describes. If
            a record set with observed inputs is given a pinned one, or one
            artifact is given two contents. Or if a built-in adapter's record
            set lacks its inputs, the manifest fails its reader, or the lock
            fails `read_lock`: provsnap built both.
    """
    ordered = sorted(results, key=lambda result: result.source.id)
    if tuple(result.source for result in ordered) != recipe.sources:
        msg = "a run's results are one for each source of the recipe"
        raise InternalError(msg)
    sources: list[JsonValue] = []
    artifacts: dict[tuple[str, str], str] = {}
    # Each record set's entries in `content` and in `licensing`, by name.
    entries: dict[str, tuple[dict[str, JsonValue], dict[str, JsonValue]]] = {}
    for result in ordered:
        _check_result(result)
        sources.append(
            {
                "id": result.source.id,
                "pin": dict(result.pin),
                "select": dict(result.select),
            }
        )
        for record_set in result.record_sets:
            entries[record_set.name] = _record_set(result, record_set, artifacts)
    named = [entries[name] for name in sorted(entries)]
    content: dict[str, JsonValue] = {
        "name": recipe.name,
        "version": recipe.version,
        "parents": [],
        "sources": sources,
        "artifacts": [
            {"source": source_id, "name": name, "content_sha256": content_digest}
            for (source_id, name), content_digest in sorted(artifacts.items())
        ],
        "record_sets": [entry for entry, _ in named],
    }
    licensing: dict[str, JsonValue] = {
        "registry": reference.model_dump(),
        "record_sets": [entry for _, entry in named],
        "verdict": compute_verdict(
            [
                license_id
                for result in ordered
                for record_set in result.record_sets
                for license_id in record_set.table.licenses
            ],
            registry,
            mode=Mode.REDISTRIBUTION,
        ).model_dump(mode="json"),
    }
    context: dict[str, JsonValue] = {
        "created_at": run.created_at,
        "tool": run.tool.model_dump(),
        "adapters": [result.adapter.model_dump() for result in ordered],
        "environment": run.environment.model_dump(),
        "retrieval_manifest": _manifest(run.manifest_name, run.manifest),
        "retrievals": [result.retrieval.model_dump() for result in ordered],
    }
    return _written(content, licensing, context)


def _check_result(result: SourceResult) -> None:
    # A result's parts name its source, and its tables are those that its
    # selection requests, each once.
    source_id = result.source.id
    named = (result.declarations.id, result.adapter.id, result.retrieval.source)
    if any(other != source_id for other in named):
        msg = f"the result of {source_id} holds the parts of another source"
        raise InternalError(msg)
    names = [record_set.name for record_set in result.record_sets]
    requested = [f"{source_id}.{short}" for short in result.source.record_sets]
    if sorted(names) != requested:
        msg = (
            f"the result of {source_id} holds one table for each record set that"
            " its selection requests"
        )
        raise InternalError(msg)
    _check_stated(result)


def _check_stated(result: SourceResult) -> None:
    # A result's `select` and `pin` hold what its normalized source states.
    # What the run found, such as the missing IDs, a window's counts, or the
    # release that an as-of date resolves to, comes from the accounting and
    # from resolving the pin, and is not checked here.
    source = result.source
    select = result.select
    options = select.get("options")
    if (
        select.get("ids") != (None if source.ids is None else list(source.ids))
        or select.get("record_sets") != list(source.record_sets)
        or not _same_window(select.get("window"), source.window)
        or not isinstance(options, Mapping)
        or set(options) != set(source.options)
    ):
        msg = f"the select of {source.id} contradicts what its source states"
        raise InternalError(msg)
    pin = result.pin
    if pin.get("as_of") != source.as_of or (
        source.release is not None and pin.get("release") != source.release
    ):
        msg = f"the pin of {source.id} contradicts what its source states"
        raise InternalError(msg)


def _same_window(window: JsonValue, stated: Bounds | None) -> bool:
    # A window's bounds are the source's; its role, `closed`, and counts are
    # the run's.
    if stated is None:
        return window is None
    return (
        isinstance(window, dict)
        and window.get("since") == stated.since
        and window.get("before") == stated.before
    )


def _record_set(
    result: SourceResult,
    record_set: RecordSetResult,
    artifacts: dict[tuple[str, str], str],
) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
    # One record set's entries in `content` and in `licensing`. Its pinned
    # inputs join `artifacts`, by source and name.
    source_id = result.source.id
    name = record_set.name
    declaration = result.declarations.record_sets.get(name)
    if declaration is None:
        msg = f"the adapter of {source_id} declares no record set {name}"
        raise InternalError(msg)
    table = record_set.table
    if table.schema_sha256 != declaration.description.sha256:
        msg = (
            f"the table of {name} was stored with another schema than its"
            " declaration describes"
        )
        raise InternalError(msg)
    if declaration.inputs == "observed" and record_set.inputs:
        msg = f"the record set {name} has observed inputs, and is given a pinned one"
        raise InternalError(msg)
    if declaration.inputs == "listed" and not record_set.inputs:
        msg = (
            f"the record set {name} has listed inputs, and no pinned artifact is"
            " given as its input"
        )
        raise adapter_defect(msg, source_id)
    for pinned in record_set.inputs:
        known = artifacts.setdefault((source_id, pinned.name), pinned.content_sha256)
        if known != pinned.content_sha256:
            msg = f"two contents are given for one pinned artifact of {source_id}"
            raise InternalError(msg)
    derived = sorted({pinned.content_sha256 for pinned in record_set.inputs})
    entry: dict[str, JsonValue] = {
        "name": name,
        "tier": declaration.tier,
        "records": table.records,
        "schema_sha256": table.schema_sha256,
        "root_sha256": table.root_sha256,
        "inputs": declaration.inputs,
        "derived_from": [{"kind": "artifact", "digest": one} for one in derived],
        **normalize_derivation(result.declarations),
        "excluded": None,
    }
    licensing: dict[str, JsonValue] = {
        "name": name,
        "license_root_sha256": table.license_root_sha256,
        "licenses": dict(sorted(table.licenses.items())),
    }
    return entry, licensing


def _manifest(name: str, data: bytes) -> JsonValue:
    # `context.retrieval_manifest`: null when the run read no blob.
    if not data:
        return None
    try:
        rows = read_manifest(data)
    except ProvsnapError as error:
        msg = f"the retrieval manifest that provsnap built fails its reader: {error}"
        raise InternalError(msg) from None
    return {"name": name, "rows": len(rows), "sha256": digest(data)}


def _written(
    content: dict[str, JsonValue],
    licensing: dict[str, JsonValue],
    context: dict[str, JsonValue],
) -> AssembledLock:
    # The lock's bytes, read back. A condition that the IDs or the reader
    # raise is provsnap's defect; its message names the condition only, since
    # a lock's values may hold the IDs of a user's file.
    try:
        lock: dict[str, JsonValue] = {
            "lock_version": LOCK_VERSION,
            "snapshot_id": snapshot_id(content),
            "licensing_id": licensing_id(licensing),
            "content": content,
            "licensing": licensing,
            "context": context,
        }
        data = (json.dumps(lock, indent=2, ensure_ascii=False) + "\n").encode()
        return AssembledLock(data, read_lock(data))
    except ProvsnapError as error:
        msg = f"the lock that provsnap built fails its own reader: {error.code}"
        raise InternalError(msg) from None
