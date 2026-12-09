# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for a lock built from a run's results, `provsnap._core.assembly`.

The lock's `content`, `licensing`, and `context` come from the normalized
recipe, each source's pin, `select`, and stored tables, the registry, and
what the run records of itself (ADR 0017). The bytes are written in the file
form of the lock specification and read back through `read_lock` before the
caller places anything (ADR 0082); a lock that its own reader refuses is a
defect in provsnap. The tests write no file, and read only the lock
specification's vectors, `docs/spec/lock-v1-vectors.json`, for its example
lock.
"""

import dataclasses
import json
from collections.abc import Callable, Mapping

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped
from lock_v1_vectors import load_vectors

from provsnap._core.adapters import (
    AdapterDeclarations,
    Ceilings,
    ColumnRole,
    ContentEncoding,
    RecordSetDeclaration,
    SelectionRule,
    check_declarations,
)
from provsnap._core.assembly import (
    AssembledLock,
    PinnedInput,
    RecordSetResult,
    RunContext,
    SourceResult,
    StoredTable,
    _written,
    assemble_lock,
    normalize_derivation,
)
from provsnap._core.canonical import digest, licensing_id, snapshot_id
from provsnap._core.errors import InternalError, PluginInvalidError
from provsnap._core.licensing import Mode, compute_verdict, read_registry
from provsnap._core.lock import Adapter, Environment, Program, Retrieval
from provsnap._core.manifest import ManifestRow, manifest_bytes
from provsnap._core.merkle import data_root, license_root
from provsnap._core.model import freeze_object
from provsnap._core.planning import account_requested
from provsnap._core.recipe import (
    Bounds,
    NormalizedRecipe,
    NormalizedSource,
    resolve_pin,
)

HOST = "https://fixtures.provsnap.invalid"
ITEMS_GZ = "sha256:" + "1" * 64
OTHER_GZ = "sha256:" + "2" * 64
STARTED = "2026-12-07T10:00:00Z"
FINISHED = "2026-12-07T10:00:02Z"
UNVERIFIED = "LicenseRef-provsnap-unverified"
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
REGISTRY, REFERENCE = read_registry(
    b"""\
version = "2026.12.0"
share_alike_compatible = []

[licenses."CC0-1.0"]
redistribution = "allowed"
commercial_use = "allowed"
share_alike = "not_required"
attribution = "not_required"

[record_sets]

[rules]
"""
)


def declarations(
    source_id: str = "demo", *, notes: str = "observed"
) -> AdapterDeclarations:
    """Declare an adapter with a listed `items` and a `notes` record set.

    Args:
        source_id: The adapter's source ID.
        notes: Whether the inputs of `notes` are listed or observed.

    Returns:
        The checked declarations.
    """

    def declared(short: str, tier: str, inputs: str) -> RecordSetDeclaration:
        return RecordSetDeclaration(
            schema=SCHEMA,
            roles=ROLES,
            hashed=frozenset(SCHEMA.names),
            id_prefix=f"{source_id}.{short[:-1]}",
            tier=untyped(tier),
            inputs=untyped(inputs),
            selected_by="item",
        )

    attributes = {
        "id": source_id,
        "hosts": (HOST,),
        "normalize_version": 2,
        "record_sets": {
            f"{source_id}.items": declared("items", "exact", "listed"),
            f"{source_id}.notes": declared("notes", "forward", notes),
        },
        "selection": SelectionRule(
            parts=frozenset({"ids", "record_sets"}),
            id_pattern="^[a-z0-9]{4}$",
            default_record_sets=frozenset({"items", "notes"}),
        ),
        "ceilings": Ceilings(max_requests={HOST: 100}, max_bytes=1 << 20),
    }
    return check_declarations(type("Demo", (), attributes))


DEMO = declarations()
SCHEMA_SHA256 = DEMO.record_sets["demo.items"].description.sha256


def source(source_id: str = "demo") -> NormalizedSource:
    """Build a normalized source that requests three IDs and both record sets.

    Args:
        source_id: Its source ID.

    Returns:
        The source.
    """
    return NormalizedSource(
        id=source_id,
        as_of=None,
        release=None,
        ids=("a001", "b002", "c003"),
        record_sets=("items", "notes"),
        window=None,
        options=freeze_object({}),
    )


def table(records: int = 2, licenses: Mapping[str, int] | None = None) -> StoredTable:
    """Build a stored table.

    Args:
        records: Its number of records; 0 gives the roots of no record.
        licenses: Its counts by license; by default every record `CC0-1.0`.

    Returns:
        The table.
    """
    ids = [f"demo.item:{index:04}" for index in range(records)]
    return StoredTable(
        records=records,
        schema_sha256=SCHEMA_SHA256,
        root_sha256=data_root((one, ITEMS_GZ) for one in ids),
        license_root_sha256=license_root((one, "CC0-1.0") for one in ids),
        licenses=({"CC0-1.0": records} if records else {})
        if licenses is None
        else licenses,
    )


def result(
    source_id: str = "demo",
    *,
    declared: AdapterDeclarations | None = None,
    record_sets: tuple[RecordSetResult, ...] | None = None,
    adapter: str | None = None,
) -> SourceResult:
    """Build what a run made of one source.

    Args:
        source_id: The source ID.
        declared: Its adapter's declarations; by default those of the source.
        record_sets: Its record sets; by default a listed `items` of two
            records from one pinned file and an observed, empty `notes`.
        adapter: The source ID that its adapter entry names; by default the
            source's.

    Returns:
        The source's result.
    """
    selected = source(source_id)
    return SourceResult(
        source=selected,
        declarations=declared
        or (DEMO if source_id == "demo" else declarations(source_id)),
        adapter=Adapter(
            id=adapter or source_id, distribution="demo-plugin", version="1.0"
        ),
        retrieval=Retrieval(
            source=source_id,
            started_at=STARTED,
            finished_at=FINISHED,
            upstream_state="state-7",
        ),
        pin=resolve_pin(None, None, None),
        select=account_requested(selected, {"c003": "removed"}, ["a001"]),
        record_sets=record_sets
        or (
            RecordSetResult(
                name=f"{source_id}.items",
                table=table(),
                inputs=(PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),),
            ),
            RecordSetResult(name=f"{source_id}.notes", table=table(0)),
        ),
    )


ROWS = (
    ManifestRow.model_validate(
        {
            "source": "demo",
            "kind": "pinned",
            "url": f"{HOST}/items.json.gz",
            "raw_sha256": "sha256:" + "a" * 64,
            "content_sha256": ITEMS_GZ,
            "size": 40,
            "content_encoding": ContentEncoding.IDENTITY,
            "artifact": "items.json.gz",
            "started_at": STARTED,
            "finished_at": FINISHED,
        }
    ),
)


def run(
    manifest: bytes = manifest_bytes(ROWS), created_at: str = FINISHED
) -> RunContext:
    """Build what `context` records of the run itself.

    Args:
        manifest: The retrieval manifest's bytes.
        created_at: When the lock is written.

    Returns:
        The run's context.
    """
    return RunContext(
        created_at=created_at,
        tool=Program(name="provsnap", version="0.1.0"),
        environment=Environment(
            python="3.12.0", pyarrow="26.0.0", sqlite="3.54.1", platform="linux-64"
        ),
        manifest_name="retrieval-run-1.jsonl",
        manifest=manifest,
    )


def recipe(*sources: NormalizedSource) -> NormalizedRecipe:
    """Build a normalized recipe.

    Args:
        *sources: Its sources, sorted by ID; by default one `demo` source.

    Returns:
        The recipe.
    """
    return NormalizedRecipe(name="r", version="1", sources=sources or (source(),))


def assembled(
    results: tuple[SourceResult, ...] | None = None,
    *,
    context: RunContext | None = None,
    sources: tuple[NormalizedSource, ...] = (),
) -> AssembledLock:
    """Assemble a lock.

    Args:
        results: The run's results; by default one `demo` result.
        context: What the run records of itself.
        sources: The recipe's sources; by default one `demo` source.

    Returns:
        The lock.
    """
    return assemble_lock(
        recipe(*sources),
        results or (result(),),
        registry=REGISTRY,
        reference=REFERENCE,
        run=context or run(),
    )


def test_the_lock_holds_the_runs_results_in_the_specifications_order() -> None:
    """Every member, and the IDs of the parsed lock."""
    lock = assembled()
    parsed = json.loads(lock.data)
    assert list(parsed) == [
        "lock_version",
        "snapshot_id",
        "licensing_id",
        "content",
        "licensing",
        "context",
    ]
    content = parsed["content"]
    assert content == {
        "name": "r",
        "version": "1",
        "parents": [],
        "sources": [
            {
                "id": "demo",
                "pin": {"kind": "rolling", "as_of": None, "release": None},
                "select": {
                    "ids": ["a001", "b002", "c003"],
                    "missing": [
                        {"id": "b002", "reason": "not_found"},
                        {"id": "c003", "reason": "removed"},
                    ],
                    "record_sets": ["items", "notes"],
                    "window": None,
                    "options": {},
                },
            }
        ],
        "artifacts": [
            {"source": "demo", "name": "items.json.gz", "content_sha256": ITEMS_GZ}
        ],
        "record_sets": [
            {
                "name": "demo.items",
                "tier": "exact",
                "records": 2,
                "schema_sha256": SCHEMA_SHA256,
                "root_sha256": table().root_sha256,
                "inputs": "listed",
                "derived_from": [{"kind": "artifact", "digest": ITEMS_GZ}],
                "transform": {
                    "id": "demo.normalize",
                    "version": 2,
                    "params": {},
                    "seed": None,
                    "tools": [],
                },
                "recompute": "exact",
                "excluded": None,
            },
            {
                "name": "demo.notes",
                "tier": "forward",
                "records": 0,
                "schema_sha256": SCHEMA_SHA256,
                "root_sha256": data_root([]),
                "inputs": "observed",
                "derived_from": [],
                "transform": {
                    "id": "demo.normalize",
                    "version": 2,
                    "params": {},
                    "seed": None,
                    "tools": [],
                },
                "recompute": "exact",
                "excluded": None,
            },
        ],
    }
    assert list(content["record_sets"][0]) == [
        "name",
        "tier",
        "records",
        "schema_sha256",
        "root_sha256",
        "inputs",
        "derived_from",
        "transform",
        "recompute",
        "excluded",
    ]
    assert parsed["licensing"] == {
        "registry": {"version": "2026.12.0", "sha256": REFERENCE.sha256},
        "record_sets": [
            {
                "name": "demo.items",
                "license_root_sha256": table().license_root_sha256,
                "licenses": {"CC0-1.0": 2},
            },
            {
                "name": "demo.notes",
                "license_root_sha256": license_root([]),
                "licenses": {},
            },
        ],
        "verdict": compute_verdict(
            ["CC0-1.0"], REGISTRY, mode=Mode.REDISTRIBUTION
        ).model_dump(mode="json"),
    }
    assert parsed["context"] == {
        "created_at": FINISHED,
        "tool": {"name": "provsnap", "version": "0.1.0"},
        "adapters": [{"id": "demo", "distribution": "demo-plugin", "version": "1.0"}],
        "environment": {
            "python": "3.12.0",
            "pyarrow": "26.0.0",
            "sqlite": "3.54.1",
            "platform": "linux-64",
        },
        "retrieval_manifest": {
            "name": "retrieval-run-1.jsonl",
            "rows": 1,
            "sha256": digest(manifest_bytes(ROWS)),
        },
        "retrievals": [
            {
                "source": "demo",
                "started_at": STARTED,
                "finished_at": FINISHED,
                "upstream_state": "state-7",
            }
        ],
    }
    assert parsed["snapshot_id"] == snapshot_id(content)
    assert parsed["licensing_id"] == licensing_id(parsed["licensing"])
    assert lock.lock.snapshot_id == parsed["snapshot_id"]


def test_the_bytes_are_the_file_form_of_the_specification() -> None:
    """UTF-8, two-space indentation, non-ASCII as itself, and a final linefeed."""
    data = assembled().data
    parsed = json.loads(data)
    assert data == (json.dumps(parsed, indent=2, ensure_ascii=False) + "\n").encode()
    assert data.startswith(b'{\n  "lock_version": 1,\n  "snapshot_id": "sha256:')


def test_a_run_that_read_no_blob_has_no_manifest() -> None:
    """`context.retrieval_manifest` is null for an empty manifest."""
    parsed = json.loads(assembled(context=run(b"")).data)
    assert parsed["context"]["retrieval_manifest"] is None


def test_unverified_records_reach_the_verdict() -> None:
    """Every license that a record carries is in the verdict's set."""
    tables = (
        RecordSetResult(
            name="demo.items",
            table=table(3, {"CC0-1.0": 1, UNVERIFIED: 2}),
            inputs=(PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),),
        ),
        RecordSetResult(name="demo.notes", table=table(0)),
    )
    parsed = json.loads(assembled((result(record_sets=tables),)).data)
    expected = compute_verdict(
        ["CC0-1.0", UNVERIFIED], REGISTRY, mode=Mode.REDISTRIBUTION
    )
    assert parsed["licensing"]["verdict"] == expected.model_dump(mode="json")
    assert parsed["licensing"]["record_sets"][0]["licenses"] == {
        "CC0-1.0": 1,
        UNVERIFIED: 2,
    }


def test_sources_and_their_record_sets_are_sorted_whatever_the_order_given() -> None:
    """Sources by ID, record sets by name, and adapters and retrievals by source."""
    other = result("other")
    demo = result(
        record_sets=tuple(reversed(result().record_sets)),
    )
    lock = json.loads(
        assembled((other, demo), sources=(source(), source("other"))).data
    )
    content = lock["content"]
    assert [entry["id"] for entry in content["sources"]] == ["demo", "other"]
    assert [entry["name"] for entry in content["record_sets"]] == [
        "demo.items",
        "demo.notes",
        "other.items",
        "other.notes",
    ]
    assert [entry["name"] for entry in lock["licensing"]["record_sets"]] == [
        "demo.items",
        "demo.notes",
        "other.items",
        "other.notes",
    ]
    assert [entry["source"] for entry in content["artifacts"]] == ["demo", "other"]
    assert [entry["id"] for entry in lock["context"]["adapters"]] == ["demo", "other"]
    assert [entry["source"] for entry in lock["context"]["retrievals"]] == [
        "demo",
        "other",
    ]


def test_an_artifact_that_two_record_sets_read_is_listed_once() -> None:
    """`artifacts` is the set of every listed record set's inputs."""
    both = declarations(notes="listed")
    pinned = (PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),)
    extra = (*pinned, PinnedInput(name="extra.json.gz", content_sha256=OTHER_GZ))
    tables = (
        RecordSetResult(name="demo.items", table=table(), inputs=pinned),
        RecordSetResult(name="demo.notes", table=table(0), inputs=extra * 2),
    )
    content = json.loads(assembled((result(declared=both, record_sets=tables),)).data)[
        "content"
    ]
    assert content["artifacts"] == [
        {"source": "demo", "name": "extra.json.gz", "content_sha256": OTHER_GZ},
        {"source": "demo", "name": "items.json.gz", "content_sha256": ITEMS_GZ},
    ]
    assert content["record_sets"][1]["derived_from"] == [
        {"kind": "artifact", "digest": ITEMS_GZ},
        {"kind": "artifact", "digest": OTHER_GZ},
    ]


def test_the_transform_is_the_adapters_normalization() -> None:
    """Its ID is the source's, its version the declared one, and it recomputes."""
    assert normalize_derivation(declarations("fixture")) == {
        "transform": {
            "id": "fixture.normalize",
            "version": 2,
            "params": {},
            "seed": None,
            "tools": [],
        },
        "recompute": "exact",
    }


def test_results_that_are_not_one_for_each_source_are_misuse() -> None:
    """A result for each source of the recipe, and no other."""
    message = "a run's results are one for each source of the recipe"
    with raises_exactly(InternalError, message):
        assembled((result(), result("other")))
    with raises_exactly(InternalError, message):
        assembled((result(),), sources=(source(), source("other")))


@pytest.mark.parametrize(
    "changes",
    [
        {"adapter": Adapter(id="other", distribution="d", version="1")},
        {
            "retrieval": Retrieval(
                source="other",
                started_at=STARTED,
                finished_at=FINISHED,
                upstream_state=None,
            )
        },
        {"declarations": declarations("other")},
    ],
    ids=["adapter", "retrieval", "declarations"],
)
def test_a_result_holds_the_parts_of_its_own_source(changes: dict[str, object]) -> None:
    """Its adapter, its retrieval, and its declarations name its source."""
    changed = dataclasses.replace(result(), **untyped(changes))
    message = "the result of demo holds the parts of another source"
    with raises_exactly(InternalError, message):
        assembled((changed,))


@pytest.mark.parametrize(
    "names",
    [
        ("demo.items",),
        ("demo.items", "demo.notes", "demo.notes"),
        ("demo.items", "demo.other"),
    ],
    ids=["fewer", "twice", "another"],
)
def test_a_result_holds_one_table_for_each_requested_record_set(
    names: tuple[str, ...],
) -> None:
    """An empty record set is still one of them."""
    tables = tuple(
        RecordSetResult(
            name=name,
            table=table(),
            inputs=(PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),),
        )
        for name in names
    )
    message = (
        "the result of demo holds one table for each record set that its selection"
        " requests"
    )
    with raises_exactly(InternalError, message):
        assembled((result(record_sets=tables),))


def test_a_requested_record_set_that_the_adapter_does_not_declare_is_misuse() -> None:
    """The declarations give each record set's tier and inputs."""
    items = DEMO.record_sets["demo.items"]
    fewer = dataclasses.replace(DEMO, record_sets={"demo.items": items})
    message = "the adapter of demo declares no record set demo.notes"
    with raises_exactly(InternalError, message):
        assembled((result(declared=fewer),))


def test_a_table_with_another_schema_is_a_defect() -> None:
    """A table's description is the one its declaration derives."""
    other = dataclasses.replace(table(), schema_sha256="sha256:" + "9" * 64)
    tables = (
        RecordSetResult(
            name="demo.items",
            table=other,
            inputs=(PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),),
        ),
        RecordSetResult(name="demo.notes", table=table(0)),
    )
    message = (
        "the table of demo.items was stored with another schema than its"
        " declaration describes"
    )
    with raises_exactly(InternalError, message):
        assembled((result(record_sets=tables),))


def test_an_observed_record_set_is_given_no_pinned_input() -> None:
    """Its pinned inputs are only in the retrieval manifest."""
    pinned = (PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),)
    tables = (
        RecordSetResult(name="demo.items", table=table(), inputs=pinned),
        RecordSetResult(name="demo.notes", table=table(0), inputs=pinned),
    )
    message = "the record set demo.notes has observed inputs, and is given a pinned one"
    with raises_exactly(InternalError, message):
        assembled((result(record_sets=tables),))


@pytest.mark.parametrize(
    ("source_id", "error"),
    [("demo", PluginInvalidError), ("fixture", InternalError)],
)
def test_a_listed_record_set_with_no_pinned_input_is_its_adapters_defect(
    source_id: str, error: type[InternalError | PluginInvalidError]
) -> None:
    """A listed record set names every input, and has one at least."""
    tables = (
        RecordSetResult(name=f"{source_id}.items", table=table(0)),
        RecordSetResult(name=f"{source_id}.notes", table=table(0)),
    )
    message = (
        f"the record set {source_id}.items has listed inputs, and no pinned artifact"
        " is given as its input"
    )
    with raises_exactly(error, message):
        assembled(
            (result(source_id, record_sets=tables),), sources=(source(source_id),)
        )


def test_two_contents_for_one_artifact_are_misuse() -> None:
    """One pinned artifact of a source has one content."""
    inputs = (
        PinnedInput(name="items.json.gz", content_sha256=ITEMS_GZ),
        PinnedInput(name="items.json.gz", content_sha256=OTHER_GZ),
    )
    tables = (
        RecordSetResult(name="demo.items", table=table(), inputs=inputs),
        RecordSetResult(name="demo.notes", table=table(0)),
    )
    message = "two contents are given for one pinned artifact of demo"
    with raises_exactly(InternalError, message):
        assembled((result(record_sets=tables),))


def test_a_manifest_that_fails_its_reader_is_a_defect() -> None:
    """The manifest is built by provsnap, so its fault is provsnap's."""
    message = (
        "the retrieval manifest that provsnap built fails its reader: the retrieval"
        " manifest's last line does not end with a linefeed"
    )
    with raises_exactly(InternalError, message):
        assembled(context=run(manifest_bytes(ROWS)[:-1]))


@pytest.mark.parametrize(
    ("context", "record_sets", "code"),
    [
        (run(created_at="2026-12-07"), None, "lock.invalid_structure"),
        (
            None,
            (
                RecordSetResult(
                    name="demo.items",
                    table=table(),
                    inputs=(
                        PinnedInput(name="Items.gz", content_sha256=ITEMS_GZ),
                        PinnedInput(name="items.gz", content_sha256=OTHER_GZ),
                    ),
                ),
                RecordSetResult(name="demo.notes", table=table(0)),
            ),
            "lock.unsafe_name",
        ),
        (
            None,
            (
                RecordSetResult(
                    name="demo.items",
                    table=table(2, {"CC0-1.0": 1}),
                    inputs=(PinnedInput(name="items.gz", content_sha256=ITEMS_GZ),),
                ),
                RecordSetResult(name="demo.notes", table=table(0)),
            ),
            "lock.invalid_structure",
        ),
    ],
    ids=["created-at", "artifact-names", "counts"],
)
def test_a_lock_that_its_reader_refuses_is_a_defect(
    context: RunContext | None,
    record_sets: tuple[RecordSetResult, ...] | None,
    code: str,
) -> None:
    """The message names the condition only."""
    message = f"the lock that provsnap built fails its own reader: {code}"
    with raises_exactly(InternalError, message):
        assembled((result(record_sets=record_sets),), context=context)


WINDOW = {
    "role": "date.public",
    "since": "2020-01-01",
    "before": "2026-01-01",
    "closed": None,
    "excluded": {"imprecise": 0, "undated": 0},
}
CONTRADICTED_SELECT = "the select of demo contradicts what its source states"
CONTRADICTED_PIN = "the pin of demo contradicts what its source states"


def stated(
    select: Mapping[str, object] | None = None,
    pin: Mapping[str, object] | None = None,
    changes: Mapping[str, object] | None = None,
) -> SourceResult:
    """Build the `demo` result of a source changed, with its select or pin.

    Args:
        select: The members of `select` to change.
        pin: The pin, in place of a rolling one.
        changes: The fields of the normalized source to change.

    Returns:
        The result.
    """
    base = result()
    return dataclasses.replace(
        base,
        source=base.source.model_copy(update=changes),
        select={**base.select, **untyped(select or {})},
        pin=untyped(pin) if pin is not None else base.pin,
    )


def assembled_from(changed: SourceResult) -> AssembledLock:
    """Assemble a lock from one result, its source the recipe's.

    Args:
        changed: The result.

    Returns:
        The lock.
    """
    return assembled((changed,), sources=(changed.source,))


@pytest.mark.parametrize(
    "select",
    [
        {"ids": ["a001"]},
        {"ids": None},
        {"record_sets": ["items"]},
        {"window": WINDOW},
        {"options": {"queries": []}},
        {"options": None},
    ],
    ids=["fewer-ids", "no-ids", "record-sets", "window", "options", "no-options"],
)
def test_a_select_that_contradicts_its_source_is_a_defect(
    select: dict[str, object],
) -> None:
    """The IDs, record sets, window, and options are the source's."""
    with raises_exactly(InternalError, CONTRADICTED_SELECT):
        assembled_from(stated(select))


@pytest.mark.parametrize(
    "window",
    [
        None,
        "2020-01-01",
        WINDOW | {"since": "2020-01-02"},
        WINDOW | {"before": None},
    ],
    ids=["none", "not-an-object", "since", "before"],
)
def test_a_window_that_contradicts_its_sources_is_a_defect(window: object) -> None:
    """A window's bounds are the ones that the source states."""
    bounds = Bounds(since="2020-01-01", before="2026-01-01")
    with raises_exactly(InternalError, CONTRADICTED_SELECT):
        assembled_from(stated({"window": window}, changes={"window": bounds}))


def test_a_windows_closed_and_counts_are_the_runs() -> None:
    """Only the bounds of a window are compared with the source's."""
    bounds = Bounds(since="2020-01-01", before="2026-01-01")
    select = {
        "missing": [
            {"id": "b002", "reason": "outside_window"},
            {"id": "c003", "reason": "removed"},
        ],
        "window": WINDOW | {"excluded": {"imprecise": 1, "undated": 0}},
    }
    lock = assembled_from(stated(select, changes={"window": bounds})).lock
    assert lock.content.sources[0].select.model_dump(mode="json") == {
        "ids": ["a001", "b002", "c003"],
        **select,
        "record_sets": ["items", "notes"],
        "options": {},
    }


def test_a_selection_with_null_ids_assembles_cleanly() -> None:
    """A source with no ID list assembles with `ids: None` and empty `missing`."""
    lock = assembled_from(
        stated({"ids": None, "missing": []}, changes={"ids": None})
    ).lock
    assert lock.content.sources[0].select.ids is None
    assert lock.content.sources[0].select.missing == ()


@pytest.mark.parametrize(
    ("changes", "pin"),
    [
        ({"as_of": "2026-01-15"}, None),
        ({}, {"kind": "as_of", "as_of": "2026-01-15", "release": "r2"}),
        ({"release": "r2"}, {"kind": "release", "as_of": None, "release": "r1"}),
    ],
    ids=["as-of-dropped", "as-of-added", "another-release"],
)
def test_a_pin_that_contradicts_its_source_is_a_defect(
    changes: dict[str, object], pin: dict[str, object] | None
) -> None:
    """The as-of date and a stated release are the source's."""
    with raises_exactly(InternalError, CONTRADICTED_PIN):
        assembled_from(stated(pin=pin, changes=changes))


@pytest.mark.parametrize(
    ("changes", "pin"),
    [
        (
            {"as_of": "2026-01-15"},
            {"kind": "as_of", "as_of": "2026-01-15", "release": "r2"},
        ),
        ({"release": "r2"}, {"kind": "release", "as_of": None, "release": "r2"}),
    ],
    ids=["as-of", "release"],
)
def test_a_pin_holds_what_its_source_states_and_what_was_resolved(
    changes: dict[str, object], pin: dict[str, object]
) -> None:
    """The release that an as-of date resolves to is not checked here."""
    lock = assembled_from(stated(pin=pin, changes=changes)).lock
    assert lock.content.sources[0].pin.model_dump(mode="json") == pin


def test_a_value_that_is_not_json_is_a_defect() -> None:
    """The IDs are computed over exact JSON types."""
    odd = dataclasses.replace(
        result(), pin={"kind": "rolling", "as_of": None, "release": ()}
    )
    message = (
        "the lock that provsnap built fails its own reader: canonical.type_mismatch"
    )
    with raises_exactly(InternalError, message):
        assembled((odd,))


def test_a_stored_tables_counts_cannot_change() -> None:
    """The table keeps a read-only copy of the counts it was given."""
    counts = {"CC0-1.0": 2}
    stored = table(2, counts)
    counts["CC0-1.0"] = 3
    assert dict(stored.licenses) == {"CC0-1.0": 2}
    with pytest.raises(TypeError):
        untyped(stored.licenses)["CC0-1.0"] = 4


def test_the_example_lock_is_written_with_its_characters_as_themselves() -> None:
    """The specification's example lock holds a query with a character outside ASCII."""
    vectors = {vector["id"]: vector for vector in load_vectors()}
    example = vectors["lock-snapshot-id"]["input"]["lock"]
    written = _written(example["content"], example["licensing"], example["context"])
    assert json.loads(written.data) == example
    assert "character: \u00b5".encode() in written.data
    assert written.lock.snapshot_id == example["snapshot_id"]


@pytest.mark.parametrize(
    "make",
    [table, result, lambda: result().record_sets[0]],
    ids=["table", "source-result", "record-set-result"],
)
def test_a_result_that_holds_a_mapping_is_not_hashable(
    make: Callable[[], object],
) -> None:
    """It says so, rather than raising from a hash over its mapping."""
    value = make()
    assert type(value).__hash__ is None
    with pytest.raises(TypeError):
        hash(value)
    assert value == make()
