# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""PubChem-specific deterministic derivation transforms for `derive_run`.

Implements the five PubChem derivation transforms (ADR 0027, ADR 0035,
ADR 0057, ADR 0103, ADR 0104):

- `pubchem_parse_annotations` (`provsnap.pubchem_parse_annotations`, version 2)
- `pubchem_merge_compounds` (`provsnap.pubchem_merge_compounds`, version 1)
- `chembl_pubchem_dedup` (`provsnap.chembl_pubchem_dedup`, version 1)
- `pubchem_compound_annotations` (`provsnap.pubchem_compound_annotations`, version 1)
- `pubchem_bioaffinity_table` (`provsnap.pubchem_bioaffinity_table`, version 1)
"""

from collections import Counter
from collections.abc import Mapping
from typing import Final

import pyarrow as pa

from provsnap._core.arrow_types import describe_schema
from provsnap._core.canonical import JsonValue
from provsnap._core.derivation import RecordSet, weakest_tier
from provsnap._core.errors import UsageError, VerifyAbsentError
from provsnap._core.licensing import RecordSetLicensing
from provsnap._core.lock import Lock
from provsnap._core.merkle import record_set_digest
from provsnap._core.pubchem_analysis import (
    PUBCHEM_BIOAFFINITY_TABLE_TRANSFORM,
    PUBCHEM_COMPOUND_ANNOTATIONS_TRANSFORM,
    build_bioaffinity_rows,
    build_compound_annotation_rows,
)
from provsnap._core.pubchem_parsers import (
    CHEMBL_PUBCHEM_DEDUP_TRANSFORM,
    PUBCHEM_MERGE_COMPOUNDS_TRANSFORM,
    PUBCHEM_PARSE_ANNOTATIONS_TRANSFORM,
    flag_chembl_duplicates,
    merge_annotations_by_compound,
    parse_annotation_value,
)
from provsnap._core.records import record_sha256
from provsnap._core.schema import Schema
from provsnap._ports import TableRecord
from provsnap._store.store import RunStore
from provsnap._store.tables import RESERVED_FIELDS, ParquetTableStore

__all__ = [
    "PUBCHEM_TRANSFORMS",
    "derive_pubchem_transform",
]

PUBCHEM_TRANSFORMS: Final = frozenset(
    {
        "pubchem_parse_annotations",
        "pubchem_merge_compounds",
        "chembl_pubchem_dedup",
        "pubchem_compound_annotations",
        "pubchem_bioaffinity_table",
    }
)

_DERIVED_PARSED_NAME: Final = "derived.pubchem_parsed_annotations"
_DERIVED_MERGED_NAME: Final = "derived.pubchem_merged_compounds"
_DERIVED_DEDUP_NAME: Final = "derived.chembl_pubchem_dedup"
_DERIVED_COMPOUND_ANN_NAME: Final = "derived.pubchem_compound_annotations"
_DERIVED_BIOAFFINITY_NAME: Final = "derived.pubchem_bioaffinity"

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

_COMPOUND_ANN_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=False),
        pa.field("annotation_id", pa.string(), nullable=False),
        pa.field("anid", pa.int64(), nullable=False),
        pa.field("heading", pa.string(), nullable=False),
        pa.field("base_heading", pa.string(), nullable=False),
        pa.field("heading_type", pa.string(), nullable=False),
        pa.field("is_complete_variant", pa.bool_(), nullable=False),
        pa.field("has_complete_sibling", pa.bool_(), nullable=False),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("source_id", pa.string(), nullable=True),
        pa.field("annotation_name", pa.string(), nullable=True),
        pa.field("url", pa.string(), nullable=True),
        pa.field("external_table_name", pa.string(), nullable=True),
        pa.field("is_pointer", pa.bool_(), nullable=False),
        pa.field("endpoint", pa.string(), nullable=True),
        pa.field("parsed_value", pa.float64(), nullable=True),
        pa.field("parsed_value_high", pa.float64(), nullable=True),
        pa.field("parsed_unit", pa.string(), nullable=True),
        pa.field("parsed_relation", pa.string(), nullable=True),
        pa.field("temperature_c", pa.float64(), nullable=True),
        pa.field("parsed_text", pa.string(), nullable=True),
        pa.field("item_count", pa.int64(), nullable=False),
        pa.field("parser_rule", pa.string(), nullable=False),
        pa.field("value_text", pa.string(), nullable=False),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("connectivity_smiles", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("molecular_formula", pa.string(), nullable=True),
        pa.field("molecular_weight", pa.string(), nullable=True),
        pa.field("exact_mass", pa.string(), nullable=True),
        pa.field("xlogp", pa.float64(), nullable=True),
        pa.field("tpsa", pa.float64(), nullable=True),
        pa.field("complexity", pa.float64(), nullable=True),
        pa.field("charge", pa.int64(), nullable=True),
        pa.field("h_bond_donor_count", pa.int64(), nullable=True),
        pa.field("h_bond_acceptor_count", pa.int64(), nullable=True),
        pa.field("rotatable_bond_count", pa.int64(), nullable=True),
        pa.field("heavy_atom_count", pa.int64(), nullable=True),
        pa.field("covalent_unit_count", pa.int64(), nullable=True),
    ]
)

_BIOAFFINITY_SCHEMA: Final = pa.schema(
    [
        pa.field("_id", pa.string(), nullable=False),
        pa.field("_public_on", pa.date32(), nullable=True),
        pa.field("_public_precision", pa.string(), nullable=False),
        pa.field("record_origin", pa.string(), nullable=False),
        pa.field("bioactivity_id", pa.string(), nullable=False),
        pa.field("aid", pa.string(), nullable=False),
        pa.field("version", pa.int64(), nullable=True),
        pa.field("revision", pa.int64(), nullable=True),
        pa.field("result_tag", pa.int64(), nullable=False),
        pa.field("sid", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=True),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("assay_name", pa.string(), nullable=True),
        pa.field("assay_source_id", pa.string(), nullable=True),
        pa.field("assay_method", pa.string(), nullable=True),
        pa.field("assay_description", pa.string(), nullable=True),
        pa.field("assay_protocol", pa.string(), nullable=True),
        pa.field("assay_comment", pa.string(), nullable=True),
        pa.field("activity_outcome", pa.string(), nullable=True),
        pa.field("activity_score", pa.int64(), nullable=True),
        pa.field("activity_type", pa.string(), nullable=True),
        pa.field("activity_relation", pa.string(), nullable=True),
        pa.field("activity_value", pa.float64(), nullable=True),
        pa.field("activity_unit", pa.string(), nullable=True),
        pa.field("activity_value_um", pa.float64(), nullable=True),
        pa.field("p_activity", pa.float64(), nullable=True),
        pa.field("target_accession", pa.string(), nullable=True),
        pa.field("target_name", pa.string(), nullable=True),
        pa.field("target_gene_id", pa.string(), nullable=True),
        pa.field("target_tax_id", pa.string(), nullable=True),
        pa.field("target_chembl_id", pa.string(), nullable=True),
        pa.field("target_type", pa.string(), nullable=True),
        pa.field("target_confidence", pa.string(), nullable=True),
        pa.field("target_count", pa.int64(), nullable=False),
        pa.field("target_resolution", pa.string(), nullable=False),
        pa.field("pmid", pa.string(), nullable=True),
        pa.field("pdb_id", pa.string(), nullable=True),
        pa.field("data_validity_comment", pa.string(), nullable=True),
        pa.field("comment", pa.string(), nullable=True),
        pa.field("activity_url", pa.string(), nullable=True),
        pa.field("depositor_smiles", pa.string(), nullable=True),
        pa.field("is_chembl_duplicate", pa.bool_(), nullable=False),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("connectivity_smiles", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("molecular_formula", pa.string(), nullable=True),
        pa.field("molecular_weight", pa.string(), nullable=True),
        pa.field("xlogp", pa.float64(), nullable=True),
        pa.field("tpsa", pa.float64(), nullable=True),
    ]
)


def _parent_pairs(parent: Lock) -> dict[str, tuple[RecordSet, RecordSetLicensing]]:
    return {
        rs.name: (rs, lic)
        for rs, lic in zip(
            parent.content.record_sets, parent.licensing.record_sets, strict=True
        )
    }


async def _load_parent_table(
    parent: Lock,
    name: str,
    *,
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[RecordSet, RecordSetLicensing, pa.Table]:
    found = _parent_pairs(parent).get(name)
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


async def _load_optional_parent_table(
    parent: Lock,
    name: str,
    *,
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[RecordSet, RecordSetLicensing, pa.Table] | None:
    if name not in _parent_pairs(parent):
        return None
    return await _load_parent_table(parent, name, store=store, tables=tables)


def _derived_description(
    schema: pa.Schema,
    basis: str,
    *,
    extra_roles: Mapping[str, dict[str, JsonValue]] | None = None,
) -> Schema:
    roles: dict[str, dict[str, JsonValue]] = {
        "_id": {"role": "key"},
        "_public_on": {
            "role": "date.public",
            "basis": basis,
            "bound": "lower_bound",
            "accession": False,
        },
    }
    if extra_roles is not None:
        roles.update(extra_roles)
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


async def derive_pubchem_transform(
    *,
    transform: str,
    parent: Lock,
    dedup_aids: tuple[str, ...],
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    """Execute one built-in PubChem derivation transform on a verified parent lock."""
    if transform == "pubchem_parse_annotations":
        return await _derive_parse_annotations(parent, store=store, tables=tables)
    if transform == "pubchem_merge_compounds":
        return await _derive_merge_compounds(parent, store=store, tables=tables)
    if transform == "pubchem_compound_annotations":
        return await _derive_compound_annotations(parent, store=store, tables=tables)
    if transform == "pubchem_bioaffinity_table":
        return await _derive_bioaffinity_table(
            parent, dedup_aids=dedup_aids, store=store, tables=tables
        )
    return await _derive_chembl_dedup(
        parent, dedup_aids=dedup_aids, store=store, tables=tables
    )


async def _derive_parse_annotations(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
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


async def _derive_merge_compounds(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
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


async def _derive_chembl_dedup(
    parent: Lock,
    *,
    dedup_aids: tuple[str, ...],
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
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


async def _derive_compound_annotations(
    parent: Lock, *, store: RunStore, tables: ParquetTableStore
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    ann_entry, _, ann_table = await _load_parent_table(
        parent, "pubchem.annotations", store=store, tables=tables
    )
    link_entry, _, link_table = await _load_parent_table(
        parent, "pubchem.annotation_compound_links", store=store, tables=tables
    )
    comp_loaded = await _load_optional_parent_table(
        parent, "pubchem.compounds", store=store, tables=tables
    )
    tiers = [ann_entry.tier, link_entry.tier]
    derived_from = [
        {"kind": "record_set", "digest": ann_entry.root_sha256},
        {"kind": "record_set", "digest": link_entry.root_sha256},
    ]
    comp_rows = None
    if comp_loaded is not None:
        comp_entry, _, comp_table = comp_loaded
        tiers.append(comp_entry.tier)
        derived_from.append({"kind": "record_set", "digest": comp_entry.root_sha256})
        comp_rows = comp_table.to_pylist()

    rows = build_compound_annotation_rows(
        ann_table.to_pylist(), link_table.to_pylist(), compounds=comp_rows
    )
    desc = _derived_description(
        _COMPOUND_ANN_SCHEMA,
        "none",
        extra_roles={
            "smiles": {"role": "molecule.smiles"},
            "connectivity_smiles": {"role": "molecule.smiles"},
            "inchikey": {"role": "molecule.inchikey"},
            "xlogp": {
                "role": "property",
                "unit": "log10_partition_ratio",
                "method": "XLogP3",
            },
            "tpsa": {
                "role": "property",
                "unit": "square_angstrom",
                "method": "Cactvs",
            },
            "complexity": {
                "role": "property",
                "unit": "dimensionless",
                "method": "Bertz_Hendrickson_Ihlenfeldt",
            },
        },
    )
    return await _write_derived_rows(
        name=_DERIVED_COMPOUND_ANN_NAME,
        schema=_COMPOUND_ANN_SCHEMA,
        description=desc,
        rows=rows,
        tiers=tiers,
        derived_from=derived_from,
        transform_obj={
            "id": PUBCHEM_COMPOUND_ANNOTATIONS_TRANSFORM,
            "version": 1,
            "params": {},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )


async def _derive_bioaffinity_table(
    parent: Lock,
    *,
    dedup_aids: tuple[str, ...],
    store: RunStore,
    tables: ParquetTableStore,
) -> tuple[dict[str, JsonValue], dict[str, JsonValue], set[str]]:
    bio_loaded = await _load_optional_parent_table(
        parent, "pubchem.bioactivities", store=store, tables=tables
    )
    sum_loaded = await _load_optional_parent_table(
        parent, "pubchem.bioactivity_summaries", store=store, tables=tables
    )
    if bio_loaded is None and sum_loaded is None:
        msg = (
            "parent lock lacks 'pubchem.bioactivities' and"
            " 'pubchem.bioactivity_summaries'"
        )
        raise UsageError(msg)

    link_loaded = await _load_optional_parent_table(
        parent, "pubchem.bioactivity_compound_links", store=store, tables=tables
    )
    target_loaded = await _load_optional_parent_table(
        parent, "pubchem.bioactivity_target_links", store=store, tables=tables
    )
    comp_loaded = await _load_optional_parent_table(
        parent, "pubchem.compounds", store=store, tables=tables
    )

    tiers: list[str] = []
    derived_from: list[dict[str, str]] = []
    for loaded in (bio_loaded, sum_loaded, link_loaded, target_loaded, comp_loaded):
        if loaded is not None:
            entry, _, _ = loaded
            tiers.append(entry.tier)
            derived_from.append({"kind": "record_set", "digest": entry.root_sha256})

    rows = build_bioaffinity_rows(
        bioactivities=None if bio_loaded is None else bio_loaded[2].to_pylist(),
        compound_links=None if link_loaded is None else link_loaded[2].to_pylist(),
        target_links=None if target_loaded is None else target_loaded[2].to_pylist(),
        bioactivity_summaries=None if sum_loaded is None else sum_loaded[2].to_pylist(),
        compounds=None if comp_loaded is None else comp_loaded[2].to_pylist(),
        chembl_aids=frozenset(dedup_aids),
    )
    desc = _derived_description(
        _BIOAFFINITY_SCHEMA,
        "last_data_change",
        extra_roles={
            "depositor_smiles": {"role": "molecule.smiles"},
            "smiles": {"role": "molecule.smiles"},
            "connectivity_smiles": {"role": "molecule.smiles"},
            "inchikey": {"role": "molecule.inchikey"},
            "activity_value_um": {
                "role": "property",
                "unit": "micromolar",
                "method": "PubChem_BioAssay",
            },
            "p_activity": {
                "role": "property",
                "unit": "negative_log10_molar",
                "method": "minus_log10_molar",
            },
            "xlogp": {
                "role": "property",
                "unit": "log10_partition_ratio",
                "method": "XLogP3",
            },
            "tpsa": {
                "role": "property",
                "unit": "square_angstrom",
                "method": "Cactvs",
            },
        },
    )
    return await _write_derived_rows(
        name=_DERIVED_BIOAFFINITY_NAME,
        schema=_BIOAFFINITY_SCHEMA,
        description=desc,
        rows=rows,
        tiers=tiers,
        derived_from=derived_from,
        transform_obj={
            "id": PUBCHEM_BIOAFFINITY_TABLE_TRANSFORM,
            "version": 1,
            "params": {"chembl_aids": list[JsonValue](dedup_aids)},
            "seed": None,
            "tools": [],
        },
        parent_snapshot_id=parent.snapshot_id,
        store=store,
        tables=tables,
    )
