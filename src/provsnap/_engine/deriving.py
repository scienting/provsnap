# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The `derive` run: deterministic derivations producing a new verified lockfile.

Implements ADR 0027, ADR 0030, and ADR 0100, and "The Derivation Record" in
the lock specification (`docs/spec/lock-v1.md`):

1. Strictly reads `parent_lock` and validates the requested transform,
   record-set target (optional, defaulting to all parent record sets), output
   path, and transform parameters.
2. Opens the local store (`open_run`) and loads each target parent record-set
   table through `ParquetTableStore.load_verified_with_schema`, preserving the
   exact parent Arrow schema and column roles.
3. Applies one of the two exact version 1 built-in transforms:
   - `license_filter` (`provsnap.license_filter`, version 1): keeps rows whose
     `_license` is in the sorted `allowed_licenses` list, either given directly
     or resolved from `mode` (`"commercial"` or `"academic"`) against the
     shipped `LicenseTagger` registry. Records `derived_from` references of
     kinds `license_map` and `record_set`.
   - `date_window` (`provsnap.window`, version 1): validates `(since, before)`
     with `dates.parse_window`, keeps rows whose `dates.window_outcome` against
     `dates.public_interval(_public_on, Precision(_public_precision))` is
     `Outcome.PASS`, records `excluded` counts (`imprecise`, `undated`), and
     records a `derived_from` reference of kind `record_set`.
4. Preserves each surviving row's `_license`, `_license_rule`, and
   `_record_sha256` (as required by "The Derivation Record" in the lock
   specification). Writes the new sorted Parquet table via `ParquetTableStore`,
   registers it in the catalog, assembles a strictly valid `lock-v1` derived
   lockfile verified by `read_lock`, writes the snapshot to the store, and
   atomically writes `output`.
"""

import errno
import json
import os
import random
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC
from importlib.metadata import version
from pathlib import Path
from typing import Final, Literal

import pyarrow as pa
from anyio import to_thread

from provsnap._clock import SystemClock
from provsnap._core import dates
from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import JsonValue, licensing_id, snapshot_id
from provsnap._core.derivation import (
    LICENSE_FILTER_TRANSFORM,
    WINDOW_TRANSFORM,
    RecordSet,
    weakest_tier,
)
from provsnap._core.errors import (
    InternalError,
    InvalidRegistryError,
    Origin,
    ProvsnapError,
    UsageError,
    VerifyAbsentError,
)
from provsnap._core.license_ids import is_license_id
from provsnap._core.licensing import (
    Mode,
    Permission,
    RecordSetLicensing,
    Registry,
    compute_verdict,
)
from provsnap._core.lock import LOCK_VERSION, Lock, Program
from provsnap._core.merkle import record_set_digest
from provsnap._core.pubchem_parsers import (
    CHEMBL_PUBCHEM_DEDUP_TRANSFORM,
    PUBCHEM_MERGE_COMPOUNDS_TRANSFORM,
    PUBCHEM_PARSE_ANNOTATIONS_TRANSFORM,
    flag_chembl_duplicates,
    merge_annotations_by_compound,
    parse_annotation_value,
)
from provsnap._core.reader import read_lock
from provsnap._core.records import record_sha256
from provsnap._core.schema import Schema
from provsnap._core.values import date32_string
from provsnap._engine.groups import one_error
from provsnap._engine.inputs import read_lock_file, read_tree_file, user_input
from provsnap._engine.locking import (
    PROGRAM,
    LockResult,
    _environment,
    _sync_directory,
)
from provsnap._engine.settings import read_settings
from provsnap._engine.tagging import LicenseTagger
from provsnap._engine.upkeep import resolve_home_if_needed
from provsnap._ports import TableRecord
from provsnap._store.disk import Access
from provsnap._store.store import RunOptions, RunStore, open_run
from provsnap._store.tables import RESERVED_FIELDS, SORT_LIMIT, ParquetTableStore

__all__ = [
    "DeriveTransform",
    "derive_run",
]

type DeriveTransform = Literal[
    "license_filter",
    "date_window",
    "pubchem_parse_annotations",
    "pubchem_merge_compounds",
    "chembl_pubchem_dedup",
]
"""The built-in derivation transform names accepted by `derive`."""

_ALL_TRANSFORMS: Final = frozenset(
    {
        "license_filter",
        "date_window",
        "pubchem_parse_annotations",
        "pubchem_merge_compounds",
        "chembl_pubchem_dedup",
    }
)
_PUBCHEM_TRANSFORMS: Final = frozenset(
    {
        "pubchem_parse_annotations",
        "pubchem_merge_compounds",
        "chembl_pubchem_dedup",
    }
)
_DEDUP_KEYS: Final = frozenset({"chembl_aids"})

_DERIVED_PARSED_NAME: Final = "derived.pubchem_parsed_annotations"
_DERIVED_MERGED_NAME: Final = "derived.pubchem_merged_compounds"
_DERIVED_DEDUP_NAME: Final = "derived.chembl_pubchem_dedup"

_PARSED_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("annotation_id", pa.string(), nullable=False),
        pa.field("anid", pa.int64(), nullable=False),
        pa.field("heading", pa.string(), nullable=False),
        pa.field("heading_type", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("value_text", pa.string(), nullable=False),
        pa.field("parsed_value", pa.float64(), nullable=True),
        pa.field("parsed_unit", pa.string(), nullable=True),
        pa.field("parsed_relation", pa.string(), nullable=True),
        pa.field("temperature_c", pa.float64(), nullable=True),
        pa.field("parser_rule", pa.string(), nullable=False),
        pa.field("parsed_value_high", pa.float64(), nullable=True),
        pa.field("parsed_text", pa.string(), nullable=True),
        pa.field("endpoint", pa.string(), nullable=True),
        pa.field("item_count", pa.int64(), nullable=False),
    ]
)

_MERGED_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=False),
        pa.field("heading", pa.string(), nullable=False),
        pa.field("heading_type", pa.string(), nullable=False),
        pa.field("annotation_count", pa.int64(), nullable=False),
        pa.field("complete_preferred", pa.bool_(), nullable=False),
        pa.field("anids_json", pa.string(), nullable=False),
        pa.field("source_dsns_json", pa.string(), nullable=False),
        pa.field("value_texts_json", pa.string(), nullable=False),
    ]
)

_DEDUP_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("bioactivity_id", pa.string(), nullable=False),
        pa.field("aid", pa.string(), nullable=False),
        pa.field("sid", pa.string(), nullable=False),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("activity_outcome", pa.string(), nullable=True),
        pa.field("is_chembl_duplicate", pa.bool_(), nullable=False),
        pa.field("duplicate_reason", pa.string(), nullable=True),
    ]
)

type Notice = Callable[[str], object]
"""What a run hands each notice to, as it happens."""

_PACKAGE: Final = Path(__file__).resolve().parent.parent
_LICENSES_DIR: Final = _PACKAGE / "licenses"
_REGISTRY_FILE: Final = "registry.toml"
_TIMESTAMP: Final = "%Y-%m-%dT%H:%M:%SZ"
_TEMP_BITS: Final = 64
_LICENSE_FILTER_KEYS: Final = frozenset({"allowed_licenses", "mode"})
_DATE_WINDOW_KEYS: Final = frozenset({"since", "before"})


@dataclass(frozen=True, slots=True, kw_only=True)
class _LicenseFilterSpec:
    allowed: frozenset[str]
    transform_obj: dict[str, JsonValue]


@dataclass(frozen=True, slots=True, kw_only=True)
class _DateWindowSpec:
    window: dates.Window
    transform_obj: dict[str, JsonValue]


def _parse_derive_options(
    transform: DeriveTransform,
    record_set: str | None,
    params: Mapping[str, object] | None,
    registry: Registry,
) -> tuple[_LicenseFilterSpec | _DateWindowSpec | None, tuple[str, ...]]:
    if transform not in _ALL_TRANSFORMS:
        msg = (
            f"unknown derivation transform {transform!r}; expected one of "
            + ", ".join(sorted(_ALL_TRANSFORMS))
        )
        raise UsageError(msg)
    if record_set is not None and type(record_set) is not str:
        msg = "record_set must be a string or None"
        raise UsageError(msg)
    if params is not None and not isinstance(params, Mapping):
        msg = "params must be a mapping"
        raise UsageError(msg)
    if transform == "license_filter":
        return _parse_license_filter(params or {}, registry), ()
    if transform == "date_window":
        return _parse_date_window(params or {}), ()
    if transform == "chembl_pubchem_dedup":
        return None, _parse_dedup_params(params or {})
    if params is not None and bool(params):
        msg = f"{transform} takes no parameters"
        raise UsageError(msg)
    return None, ()


async def derive_run(  # noqa: PLR0913 - explicit derivation options
    parent_lock: Path,
    *,
    transform: DeriveTransform,
    output: Path,
    record_set: str | None = None,
    params: Mapping[str, object] | None = None,
    environ: Mapping[str, str],
    run_options: RunOptions | None = None,
    sort_limit: int = SORT_LIMIT,
    notice: Notice | None = None,
) -> LockResult:
    """Derive a new deterministic snapshot lockfile from a verified parent lock.

    Args:
        parent_lock: Path to the parent snapshot lockfile.
        transform: Built-in transform, `"license_filter"` or `"date_window"`.
        output: Destination path for the derived lockfile.
        record_set: Optional single record-set name to derive; when `None`,
            every record set of `parent_lock` is derived.
        params: Transform parameters (`allowed_licenses` or `mode` for
            `license_filter`; `since` and/or `before` for `date_window`).
        environ: Process environment supplying settings and store location.
        run_options: Optional store open overrides for tests.
        sort_limit: In-memory sort byte limit for `ParquetTableStore`.
        notice: Optional callback receiving store waiting notices.

    Returns:
        The `LockResult` for the newly derived snapshot.

    Raises:
        UsageError: If arguments, output path, `record_set`, or `params` are
            invalid.
        InputFileRefusedError: If `parent_lock` cannot be read safely.
        VerifyAbsentError: If the local store lacks a parent record-set table.
        IntegrityError: If a parent table fails verification.
        StoreError: If the store cannot be read or written.
    """
    _check_output(output)
    tagger = await _load_tagger()
    spec, dedup_aids = _parse_derive_options(
        transform, record_set, params, tagger.registry
    )

    with user_input():
        parent_bytes = await read_lock_file(parent_lock)
        parent = await to_thread.run_sync(lambda: read_lock(parent_bytes))

    selected = (
        []
        if transform in _PUBCHEM_TRANSFORMS
        else _select_record_sets(parent, record_set)
    )
    settings = read_settings(environ)
    clock = SystemClock()
    source_rng = random.SystemRandom()
    notices: list[str] = []

    def hand_on(text: str) -> None:
        notices.append(text)
        if notice is not None:
            notice(text)

    try:
        async with open_run(
            environ,
            platform=sys.platform,
            home=resolve_home_if_needed(environ, platform=sys.platform),
            access=Access(user=os.geteuid(), shared=settings.store_shared),
            clock=clock,
            source=source_rng,
            notice=hand_on,
            options=run_options,
        ) as store:
            tables = ParquetTableStore(store.files, sort_limit=sort_limit)
            content_entries: list[dict[str, JsonValue]] = []
            licensing_entries: list[dict[str, JsonValue]] = []
            remaining_licenses: set[str] = set()

            if transform in _PUBCHEM_TRANSFORMS:
                c_entry, l_entry, lics = await _derive_pubchem_transform(
                    transform=transform,
                    parent=parent,
                    dedup_aids=dedup_aids,
                    store=store,
                    tables=tables,
                )
                content_entries.append(c_entry)
                licensing_entries.append(l_entry)
                remaining_licenses.update(lics)
            elif spec is None:  # pragma: no cover - unreachable
                msg = f"missing filter spec for transform {transform!r}"
                raise InternalError(msg)
            else:
                for parent_entry, parent_licensed in selected:
                    (
                        content_entry,
                        licensing_entry,
                        licenses_kept,
                    ) = await _derive_record_set(
                        store=store,
                        tables=tables,
                        parent_entry=parent_entry,
                        parent_licensed=parent_licensed,
                        spec=spec,
                    )
                    content_entries.append(content_entry)
                    licensing_entries.append(licensing_entry)
                    remaining_licenses.update(licenses_kept)

            data, derived_lock = await to_thread.run_sync(
                lambda: _assemble_derived_lock(
                    parent=parent,
                    content_entries=content_entries,
                    licensing_entries=licensing_entries,
                    remaining_licenses=sorted(remaining_licenses),
                    registry=tagger.registry,
                    created_at=clock.wall().astimezone(UTC).strftime(_TIMESTAMP),
                )
            )
            written = await store.write_snapshot(data, manifest=None)
    except BaseExceptionGroup as group:
        raise one_error(group) from None

    await to_thread.run_sync(lambda: _write_lock_atomically(output, data, source_rng))
    verdict = derived_lock.licensing.verdict
    return LockResult(
        snapshot_id=written.snapshot_id,
        output=output,
        verdict=verdict.verdict.value,
        reason_codes=tuple(code.value for code in verdict.reason_codes),
        healed=(),
        notices=tuple(notices),
    )


async def _derive_record_set(
    *,
    store: RunStore,
    tables: ParquetTableStore,
    parent_entry: RecordSet,
    parent_licensed: RecordSetLicensing,
    spec: _LicenseFilterSpec | _DateWindowSpec,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    rs_digest = record_set_digest(
        parent_entry.root_sha256,
        parent_entry.schema_sha256,
        parent_licensed.license_root_sha256,
    )
    expected = TableRecord(
        digest=rs_digest,
        name=parent_entry.name,
        records=parent_entry.records,
        schema_sha256=parent_entry.schema_sha256,
        root_sha256=parent_entry.root_sha256,
        license_root_sha256=parent_licensed.license_root_sha256,
    )
    loaded = await tables.load_verified_with_schema(rs_digest, expected=expected)
    if loaded is None:
        msg = (
            f"the store at {store.location} lacks the table of"
            f" {parent_entry.name}, so it cannot be derived"
        )
        raise VerifyAbsentError(msg)
    description, table = loaded

    derived_from: list[JsonValue]
    if isinstance(spec, _LicenseFilterSpec):
        keep_mask = _license_mask(table, spec.allowed)
        excluded_obj: JsonValue = None
        derived_from = [
            {
                "kind": "license_map",
                "digest": parent_licensed.license_root_sha256,
            },
            {"kind": "record_set", "digest": parent_entry.root_sha256},
        ]
    else:
        keep_mask, excluded_obj = _window_mask(table, spec.window)
        derived_from = [{"kind": "record_set", "digest": parent_entry.root_sha256}]

    filtered = table.filter(pa.array(keep_mask, type=pa.bool_()))
    async with tables.open_table(parent_entry.name, description) as writer:
        for batch in filtered.to_batches():
            if batch.num_rows > 0:
                await writer.add(batch)
        new_record = await writer.finish()
    await store.catalog.add_record_set(new_record)

    counts = Counter(str(v) for v in filtered.column("_license").to_pylist())
    transform_val: JsonValue = spec.transform_obj
    content_entry: dict[str, JsonValue] = {
        "name": parent_entry.name,
        "tier": weakest_tier([parent_entry.tier]),
        "records": new_record.records,
        "schema_sha256": new_record.schema_sha256,
        "root_sha256": new_record.root_sha256,
        "inputs": "listed",
        "derived_from": derived_from,
        "transform": transform_val,
        "recompute": "exact",
        "excluded": excluded_obj,
    }
    licensing_entry: dict[str, JsonValue] = {
        "name": parent_entry.name,
        "license_root_sha256": new_record.license_root_sha256,
        "licenses": dict(sorted(counts.items())),
    }
    return content_entry, licensing_entry, set(counts.keys())


def _parse_dedup_params(params: Mapping[str, object]) -> tuple[str, ...]:
    unknown = sorted(set(params) - _DEDUP_KEYS)
    if unknown:
        msg = (
            f"chembl_pubchem_dedup received unknown parameter(s): {', '.join(unknown)}"
        )
        raise UsageError(msg)
    raw = params.get("chembl_aids")
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple):
        msg = "chembl_aids must be a sequence of AID strings"
        raise UsageError(msg)
    out: list[str] = []
    for item in raw:
        if type(item) is not str or not item.isascii() or not item.isdigit():
            msg = f"invalid AID in chembl_aids: {item!r}"
            raise UsageError(msg)
        out.append(str(int(item)))
    return tuple(sorted(set(out)))


async def _load_parent_table(
    parent: Lock,
    name: str,
    *,
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[RecordSet, RecordSetLicensing, pa.Table]:
    pairs = {
        rs.name: (rs, lic)
        for rs, lic in zip(
            parent.content.record_sets, parent.licensing.record_sets, strict=True
        )
    }
    found = pairs.get(name)
    if found is None:
        msg = f"parent lock lacks required record set {name!r}"
        raise UsageError(msg)
    entry, licensed = found
    rs_digest = record_set_digest(
        entry.root_sha256, entry.schema_sha256, licensed.license_root_sha256
    )
    expected = TableRecord(
        digest=rs_digest,
        name=entry.name,
        records=entry.records,
        schema_sha256=entry.schema_sha256,
        root_sha256=entry.root_sha256,
        license_root_sha256=licensed.license_root_sha256,
    )
    loaded = await tables.load_verified_with_schema(rs_digest, expected=expected)
    if loaded is None:
        msg = (
            f"the store at {store.location} lacks the table of {name},"
            " so it cannot be derived"
        )
        raise VerifyAbsentError(msg)
    _, table = loaded
    return entry, licensed, table


def _derived_description(schema: pa.Schema, basis: str) -> Schema:
    roles: dict[str, dict[str, JsonValue]] = {
        "_id": {"role": "key"},
        "_public_on": {
            "role": "date.public",
            "basis": basis,
            "bound": "lower_bound",
            "accession": False,
        },
    }
    return describe_schema(schema, roles, frozenset(schema.names))


def _build_derived_batch(
    rows: list[dict[str, object]],
    schema: pa.Schema,
    description: Schema,
    *,
    parent_snapshot_id: str,
) -> pa.RecordBatch:
    full_schema = pa.schema([*schema, *RESERVED_FIELDS])
    columns: dict[str, list[object]] = {field.name: [] for field in full_schema}
    for row in rows:
        data_row = {field.name: row[field.name] for field in schema}
        row_hash = record_sha256(description, data_row)
        for field in schema:
            columns[field.name].append(data_row[field.name])
        columns["_source"].append("derived")
        columns["_release"].append(None)
        columns["_artifact"].append(parent_snapshot_id)
        columns["_license"].append(str(row["_license"]))
        raw_rules = row.get("_license_rule")
        rules_list = (
            [str(x) for x in raw_rules] if isinstance(raw_rules, list | tuple) else []
        )
        columns["_license_rule"].append(rules_list)
        columns["_record_sha256"].append(row_hash)
    return pa.RecordBatch.from_pydict(columns, schema=full_schema)


async def _write_derived_rows(  # noqa: PLR0913 - derived table metadata
    *,
    name: str,
    schema: pa.Schema,
    description: Schema,
    rows: list[dict[str, object]],
    tiers: list[str],
    derived_from: list[dict[str, str]],
    transform_obj: dict[str, JsonValue],
    parent_snapshot_id: str,
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    batch = _build_derived_batch(
        rows, schema, description, parent_snapshot_id=parent_snapshot_id
    )
    async with tables.open_table(name, description) as writer:
        if batch.num_rows > 0:
            await writer.add(batch)
        new_record = await writer.finish()
    await store.catalog.add_record_set(new_record)

    counts = Counter(str(r["_license"]) for r in rows)
    refs_sorted = sorted({(ref["kind"], ref["digest"]) for ref in derived_from})
    content_entry: dict[str, JsonValue] = {
        "name": name,
        "tier": weakest_tier(tiers),  # type: ignore[arg-type]
        "records": new_record.records,
        "schema_sha256": new_record.schema_sha256,
        "root_sha256": new_record.root_sha256,
        "inputs": "listed",
        "derived_from": [{"kind": kind, "digest": dig} for kind, dig in refs_sorted],
        "transform": transform_obj,
        "recompute": "exact",
        "excluded": None,
    }
    licensing_entry: dict[str, JsonValue] = {
        "name": name,
        "license_root_sha256": new_record.license_root_sha256,
        "licenses": dict(sorted(counts.items())),
    }
    return content_entry, licensing_entry, set(counts.keys())


async def _derive_pubchem_transform(
    *,
    transform: str,
    parent: Lock,
    dedup_aids: tuple[str, ...],
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    if transform == "pubchem_parse_annotations":
        ann_entry, _, ann_table = await _load_parent_table(
            parent, "pubchem.annotations", store=store, tables=tables
        )
        rows: list[dict[str, object]] = []
        for src_row in ann_table.to_pylist():
            raw_dsn = src_row["source_dsn"]
            parsed = parse_annotation_value(
                str(src_row["heading"]),
                str(src_row["value_text"]),
                source_dsn=None if raw_dsn is None else str(raw_dsn),
            )
            raw_id = str(src_row["_id"])
            local = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
            rows.append(
                {
                    "_id": f"derived.pubchem_parsed_annotation:{local}",
                    "_public_on": src_row["_public_on"],
                    "_public_precision": str(src_row["_public_precision"]),
                    "annotation_id": raw_id,
                    "anid": int(src_row["anid"]),
                    "heading": str(src_row["heading"]),
                    "heading_type": str(src_row["heading_type"]),
                    "source_dsn": raw_dsn,
                    "value_text": str(src_row["value_text"]),
                    "parsed_value": parsed.value,
                    "parsed_unit": parsed.unit,
                    "parsed_relation": parsed.relation,
                    "temperature_c": parsed.temperature_c,
                    "parser_rule": parsed.parser_rule,
                    "parsed_value_high": parsed.value_high,
                    "parsed_text": parsed.text_value,
                    "endpoint": parsed.endpoint,
                    "item_count": parsed.item_count,
                    "_license": str(src_row["_license"]),
                    "_license_rule": src_row["_license_rule"],
                }
            )
        desc = _derived_description(_PARSED_SCHEMA, "none")
        return await _write_derived_rows(
            name=_DERIVED_PARSED_NAME,
            schema=_PARSED_SCHEMA,
            description=desc,
            rows=rows,
            tiers=[ann_entry.tier],
            derived_from=[{"kind": "record_set", "digest": ann_entry.root_sha256}],
            transform_obj={
                "id": PUBCHEM_PARSE_ANNOTATIONS_TRANSFORM,
                "version": 2,
                "params": {},
                "seed": None,
                "tools": [],
            },
            parent_snapshot_id=parent.snapshot_id,
            store=store,
            tables=tables,
        )

    if transform == "pubchem_merge_compounds":
        ann_entry, ann_lic, ann_table = await _load_parent_table(
            parent, "pubchem.annotations", store=store, tables=tables
        )
        link_entry, link_lic, link_table = await _load_parent_table(
            parent, "pubchem.annotation_compound_links", store=store, tables=tables
        )
        merged = merge_annotations_by_compound(
            ann_table.to_pylist(), link_table.to_pylist()
        )
        desc = _derived_description(_MERGED_SCHEMA, "none")
        return await _write_derived_rows(
            name=_DERIVED_MERGED_NAME,
            schema=_MERGED_SCHEMA,
            description=desc,
            rows=merged,
            tiers=[ann_entry.tier, link_entry.tier],
            derived_from=[
                {"kind": "license_map", "digest": ann_lic.license_root_sha256},
                {"kind": "license_map", "digest": link_lic.license_root_sha256},
                {"kind": "record_set", "digest": ann_entry.root_sha256},
                {"kind": "record_set", "digest": link_entry.root_sha256},
            ],
            transform_obj={
                "id": PUBCHEM_MERGE_COMPOUNDS_TRANSFORM,
                "version": 1,
                "params": {},
                "seed": None,
                "tools": [],
            },
            parent_snapshot_id=parent.snapshot_id,
            store=store,
            tables=tables,
        )

    bio_entry, _, bio_table = await _load_parent_table(
        parent, "pubchem.bioactivities", store=store, tables=tables
    )
    flagged = flag_chembl_duplicates(
        bio_table.to_pylist(), chembl_aids=frozenset(dedup_aids)
    )
    desc = _derived_description(_DEDUP_SCHEMA, "last_data_change")
    return await _write_derived_rows(
        name=_DERIVED_DEDUP_NAME,
        schema=_DEDUP_SCHEMA,
        description=desc,
        rows=flagged,
        tiers=[bio_entry.tier],
        derived_from=[{"kind": "record_set", "digest": bio_entry.root_sha256}],
        transform_obj={
            "id": CHEMBL_PUBCHEM_DEDUP_TRANSFORM,
            "version": 1,
            "params": {"chembl_aids": list[JsonValue](dedup_aids)},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )


async def _load_tagger() -> LicenseTagger:
    data = await read_tree_file(_LICENSES_DIR, _REGISTRY_FILE)
    if data is None:  # pragma: no cover - shipped inside package
        msg = "the shipped license registry is missing"
        raise InvalidRegistryError(msg).attach_origin(Origin.DECLARATION)
    return await to_thread.run_sync(lambda: LicenseTagger(data))


def _check_output(path: Path) -> None:
    if path.name in {"", ".", ".."}:
        msg = f"the lock output path {str(path)!r} names no file"
        raise UsageError(msg)
    if path.exists() and path.is_dir():
        msg = f"the lock output path {str(path)!r} is a directory"
        raise UsageError(msg)
    if not path.parent.exists():
        msg = f"the lock output directory {str(path.parent)!r} does not exist"
        raise UsageError(msg)


def _parse_license_filter(
    params: Mapping[str, object], registry: Registry
) -> _LicenseFilterSpec:
    unknown = sorted(set(params) - _LICENSE_FILTER_KEYS)
    if unknown:
        msg = f"license_filter received unknown parameter(s): {', '.join(unknown)}"
        raise UsageError(msg)
    has_licenses = params.get("allowed_licenses") is not None
    has_mode = params.get("mode") is not None
    if has_licenses == has_mode:
        msg = "license_filter requires exactly one of allowed_licenses or mode"
        raise UsageError(msg)
    if has_licenses:
        raw = params["allowed_licenses"]
        if not isinstance(raw, list | tuple) or not raw:
            msg = "allowed_licenses must be a non-empty sequence of license IDs"
            raise UsageError(msg)
        checked: list[str] = []
        for item in raw:
            if type(item) is not str or not is_license_id(item):
                msg = f"invalid license ID in allowed_licenses: {item!r}"
                raise UsageError(msg)
            checked.append(item)
        ordered = sorted(set(checked))
    else:
        mode = params["mode"]
        if mode == "commercial":
            ordered = sorted(
                lic
                for lic, facts in registry.licenses.items()
                if facts.redistribution is Permission.ALLOWED
                and facts.commercial_use is Permission.ALLOWED
            )
        elif mode == "academic":
            ordered = sorted(
                lic
                for lic, facts in registry.licenses.items()
                if facts.redistribution is Permission.ALLOWED
            )
        else:
            msg = (
                f"invalid license_filter mode {mode!r}; expected 'commercial'"
                " or 'academic'"
            )
            raise UsageError(msg)
    transform_obj: dict[str, JsonValue] = {
        "id": LICENSE_FILTER_TRANSFORM,
        "version": 1,
        "params": {"licenses": list[JsonValue](ordered)},
        "seed": None,
        "tools": [],
    }
    return _LicenseFilterSpec(allowed=frozenset(ordered), transform_obj=transform_obj)


def _parse_date_window(params: Mapping[str, object]) -> _DateWindowSpec:
    unknown = sorted(set(params) - _DATE_WINDOW_KEYS)
    if unknown:
        msg = f"date_window received unknown parameter(s): {', '.join(unknown)}"
        raise UsageError(msg)
    since = params.get("since")
    before = params.get("before")
    if since is not None and type(since) is not str:
        msg = "date_window 'since' must be a YYYY-MM-DD string or None"
        raise UsageError(msg)
    if before is not None and type(before) is not str:
        msg = "date_window 'before' must be a YYYY-MM-DD string or None"
        raise UsageError(msg)
    with user_input():
        window = dates.parse_window(since, before)
    since_str = None if window.since is None else date32_string(window.since)
    before_str = None if window.before is None else date32_string(window.before)
    transform_obj: dict[str, JsonValue] = {
        "id": WINDOW_TRANSFORM,
        "version": 1,
        "params": {
            "role": dates.WINDOW_ROLE,
            "since": since_str,
            "before": before_str,
        },
        "seed": None,
        "tools": [],
    }
    return _DateWindowSpec(window=window, transform_obj=transform_obj)


def _select_record_sets(
    parent: Lock, record_set: str | None
) -> list[tuple[RecordSet, RecordSetLicensing]]:
    pairs = list(
        zip(parent.content.record_sets, parent.licensing.record_sets, strict=True)
    )
    if record_set is None:
        return pairs
    matched = [pair for pair in pairs if pair[0].name == record_set]
    if not matched:
        msg = f"parent lock has no record set named {record_set!r}"
        raise UsageError(msg)
    return matched


def _license_mask(table: pa.Table, allowed: frozenset[str]) -> list[bool]:
    return [str(lic) in allowed for lic in table.column("_license").to_pylist()]


def _window_mask(table: pa.Table, window: dates.Window) -> tuple[list[bool], JsonValue]:
    public_on = table.column("_public_on").to_pylist()
    precisions = table.column("_public_precision").to_pylist()
    mask: list[bool] = []
    imprecise = 0
    undated = 0
    for day, precision in zip(public_on, precisions, strict=True):
        interval = dates.public_interval(day, dates.Precision(str(precision)))
        outcome = dates.window_outcome(interval, window)
        if outcome is dates.Outcome.PASS:
            mask.append(True)
        else:
            mask.append(False)
            if outcome is dates.Outcome.IMPRECISE:
                imprecise += 1
            elif outcome is dates.Outcome.UNDATED:
                undated += 1
    return mask, {"imprecise": imprecise, "undated": undated}


def _assemble_derived_lock(  # noqa: PLR0913 - distinct lock assembly sections
    *,
    parent: Lock,
    content_entries: list[dict[str, JsonValue]],
    licensing_entries: list[dict[str, JsonValue]],
    remaining_licenses: list[str],
    registry: Registry,
    created_at: str,
) -> tuple[bytes, Lock]:
    content: dict[str, JsonValue] = {
        "name": parent.content.name,
        "version": parent.content.version,
        "parents": [parent.snapshot_id],
        "sources": [],
        "artifacts": [],
        "record_sets": list[JsonValue](content_entries),
    }
    licensing: dict[str, JsonValue] = {
        "registry": parent.licensing.registry.model_dump(),
        "record_sets": list[JsonValue](licensing_entries),
        "verdict": compute_verdict(
            remaining_licenses, registry, mode=Mode.REDISTRIBUTION
        ).model_dump(mode="json"),
    }
    context: dict[str, JsonValue] = {
        "created_at": created_at,
        "tool": Program(name=PROGRAM, version=version(PROGRAM)).model_dump(),
        "adapters": [],
        "environment": _environment().model_dump(),
        "retrieval_manifest": None,
        "retrievals": [],
    }
    try:
        doc: dict[str, JsonValue] = {
            "lock_version": LOCK_VERSION,
            "snapshot_id": snapshot_id(content),
            "licensing_id": licensing_id(licensing),
            "content": content,
            "licensing": licensing,
            "context": context,
        }
        data = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        return data, read_lock(data)
    except ProvsnapError as error:  # pragma: no cover - provsnap built a valid lock
        msg = f"the derived lock that provsnap built fails its own reader: {error.code}"
        raise InternalError(msg) from None


def _write_lock_atomically(
    output: Path, data: bytes, source: random.SystemRandom
) -> None:
    parent = output.parent
    token = f"{source.getrandbits(_TEMP_BITS):016x}"
    temp_path = parent / f".provsnap-derive-{token}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(temp_path, flags, 0o644)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "OSError")
        msg = f"cannot create temporary lock file beside {str(output)!r} ({code})"
        raise UsageError(msg) from None
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(output)
        _sync_directory(parent)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise
