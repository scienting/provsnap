# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Arrow schemas, declarations, and batch builders for PubChem record sets.

Fixes the seven `lock-v1` PubChem record-set schemas and record-batch builders
for `PubchemAdapter` (ADR 0096, ADR 0102, ADR 0104).
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final
from urllib.parse import quote

import pyarrow as pa

from provsnap._core.pubchem import annotation_dsn
from provsnap.sources import ColumnRole, RecordSetDeclaration
from provsnap.sources.pubchem.bulk import BioactivitySummaryRow
from provsnap.sources.pubchem.responses import (
    AssaySummary,
    BioactivityCompoundLink,
    BioactivityRow,
    CompoundRow,
    RawAnnotation,
)

__all__ = [
    "ANNOTATIONS",
    "ANNOTATIONS_SCHEMA",
    "ANNOTATION_COMPOUND_LINKS",
    "ANNOTATION_COMPOUND_LINKS_SCHEMA",
    "BIOACTIVITIES",
    "BIOACTIVITIES_SCHEMA",
    "BIOACTIVITY_COMPOUND_LINKS",
    "BIOACTIVITY_COMPOUND_LINKS_SCHEMA",
    "BIOACTIVITY_SUMMARIES",
    "BIOACTIVITY_SUMMARIES_SCHEMA",
    "BIOACTIVITY_TARGET_LINKS",
    "BIOACTIVITY_TARGET_LINKS_SCHEMA",
    "COMPOUNDS",
    "COMPOUNDS_SCHEMA",
    "RECORD_SET_DECLARATIONS",
    "annotation_links_batch",
    "annotations_batch",
    "bioactivities_batch",
    "bioactivity_compound_links_batch",
    "bioactivity_summaries_batch",
    "bioactivity_target_links_batch",
    "compounds_batch",
    "encode_id_part",
]

COMPOUNDS: Final = "pubchem.compounds"
ANNOTATIONS: Final = "pubchem.annotations"
ANNOTATION_COMPOUND_LINKS: Final = "pubchem.annotation_compound_links"
BIOACTIVITIES: Final = "pubchem.bioactivities"
BIOACTIVITY_COMPOUND_LINKS: Final = "pubchem.bioactivity_compound_links"
BIOACTIVITY_SUMMARIES: Final = "pubchem.bioactivity_summaries"
BIOACTIVITY_TARGET_LINKS: Final = "pubchem.bioactivity_target_links"

_RESERVED = (
    pa.field("_id", pa.string(), nullable=False),
    pa.field("_public_on", pa.date32(), nullable=True),
    pa.field("_public_precision", pa.string(), nullable=False),
)

_COMPOUND_PUBLIC = ColumnRole(
    role="date.public",
    basis="creation_date",
    bound="lower_bound",
    accession=True,
)
_UNDATED_PUBLIC = ColumnRole(
    role="date.public",
    basis="none",
    bound="lower_bound",
    accession=False,
)
_ASSAY_PUBLIC = ColumnRole(
    role="date.public",
    basis="last_data_change",
    bound="lower_bound",
    accession=False,
)

COMPOUNDS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("cid", pa.string(), nullable=False),
        pa.field("molecular_formula", pa.string(), nullable=True),
        pa.field("molecular_weight", pa.string(), nullable=True),
        pa.field("smiles", pa.string(), nullable=True),
        pa.field("connectivity_smiles", pa.string(), nullable=True),
        pa.field("inchi", pa.string(), nullable=True),
        pa.field("inchikey", pa.string(), nullable=True),
        pa.field("exact_mass", pa.string(), nullable=True),
        pa.field("xlogp", pa.float64(), nullable=True),
        pa.field("tpsa", pa.float64(), nullable=True),
        pa.field("complexity", pa.float64(), nullable=True),
        pa.field("charge", pa.int64(), nullable=True),
        pa.field("h_bond_donor_count", pa.int64(), nullable=True),
        pa.field("h_bond_acceptor_count", pa.int64(), nullable=True),
        pa.field("rotatable_bond_count", pa.int64(), nullable=True),
        pa.field("heavy_atom_count", pa.int64(), nullable=True),
        pa.field("iupac_name", pa.string(), nullable=True),
        pa.field("monoisotopic_mass", pa.string(), nullable=True),
        pa.field("isotope_atom_count", pa.int64(), nullable=True),
        pa.field("defined_atom_stereo_count", pa.int64(), nullable=True),
        pa.field("undefined_atom_stereo_count", pa.int64(), nullable=True),
        pa.field("defined_bond_stereo_count", pa.int64(), nullable=True),
        pa.field("undefined_bond_stereo_count", pa.int64(), nullable=True),
        pa.field("covalent_unit_count", pa.int64(), nullable=True),
        pa.field("fingerprint_2d", pa.string(), nullable=True),
    ]
)

ANNOTATIONS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("anid", pa.int64(), nullable=False),
        pa.field("heading", pa.string(), nullable=False),
        pa.field("heading_type", pa.string(), nullable=False),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("source_id", pa.string(), nullable=True),
        pa.field("name", pa.string(), nullable=True),
        pa.field("url", pa.string(), nullable=True),
        pa.field("value_text", pa.string(), nullable=False),
        pa.field("external_table_name", pa.string(), nullable=True),
        pa.field("is_pointer", pa.bool_(), nullable=False),
        pa.field("repaired", pa.bool_(), nullable=False),
    ]
)

ANNOTATION_COMPOUND_LINKS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("annotation_id", pa.string(), nullable=False),
        pa.field("anid", pa.int64(), nullable=False),
        pa.field("heading", pa.string(), nullable=False),
        pa.field("heading_type", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
    ]
)

BIOACTIVITIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("aid", pa.string(), nullable=False),
        pa.field("version", pa.int64(), nullable=False),
        pa.field("revision", pa.int64(), nullable=False),
        pa.field("result_tag", pa.int64(), nullable=False),
        pa.field("sid", pa.string(), nullable=False),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("assay_method", pa.string(), nullable=True),
        pa.field("activity_outcome", pa.string(), nullable=True),
        pa.field("activity_score", pa.int64(), nullable=True),
        pa.field("comment", pa.string(), nullable=True),
        pa.field("result_values", pa.string(), nullable=False),
        pa.field("assay_name", pa.string(), nullable=True),
        pa.field("assay_source_id", pa.string(), nullable=True),
        pa.field("assay_description", pa.string(), nullable=True),
        pa.field("assay_protocol", pa.string(), nullable=True),
        pa.field("assay_comment", pa.string(), nullable=True),
        pa.field("depositor_smiles", pa.string(), nullable=True),
        pa.field("activity_url", pa.string(), nullable=True),
        pa.field("result_metadata", pa.string(), nullable=False),
    ]
)

BIOACTIVITY_COMPOUND_LINKS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("bioactivity_id", pa.string(), nullable=False),
        pa.field("aid", pa.string(), nullable=False),
        pa.field("version", pa.int64(), nullable=False),
        pa.field("revision", pa.int64(), nullable=False),
        pa.field("result_tag", pa.int64(), nullable=False),
        pa.field("sid", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
    ]
)

BIOACTIVITY_TARGET_LINKS_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("aid", pa.string(), nullable=False),
        pa.field("version", pa.int64(), nullable=False),
        pa.field("revision", pa.int64(), nullable=False),
        pa.field("target_accession", pa.string(), nullable=False),
        pa.field("target_name", pa.string(), nullable=True),
        pa.field("source_dsn", pa.string(), nullable=True),
    ]
)

BIOACTIVITY_SUMMARIES_SCHEMA = pa.schema(
    [
        *_RESERVED,
        pa.field("aid", pa.string(), nullable=False),
        pa.field("sid", pa.string(), nullable=False),
        pa.field("cid", pa.string(), nullable=True),
        pa.field("row_index", pa.int64(), nullable=False),
        pa.field("source_name", pa.string(), nullable=False),
        pa.field("source_dsn", pa.string(), nullable=True),
        pa.field("activity_outcome", pa.string(), nullable=True),
        pa.field("activity_name", pa.string(), nullable=True),
        pa.field("activity_qualifier", pa.string(), nullable=True),
        pa.field("activity_value_um", pa.float64(), nullable=True),
        pa.field("target_accession", pa.string(), nullable=True),
        pa.field("target_gene_id", pa.string(), nullable=True),
        pa.field("tax_id", pa.string(), nullable=True),
        pa.field("sid_group", pa.string(), nullable=True),
        pa.field("activity_unit", pa.string(), nullable=True),
        pa.field("pmid", pa.string(), nullable=True),
        pa.field("assay_name", pa.string(), nullable=True),
        pa.field("assay_source_id", pa.string(), nullable=True),
        pa.field("assay_method", pa.string(), nullable=True),
        pa.field("assay_description", pa.string(), nullable=True),
        pa.field("assay_protocol", pa.string(), nullable=True),
        pa.field("assay_comment", pa.string(), nullable=True),
    ]
)

_COMPOUNDS_DECLARATION = RecordSetDeclaration(
    schema=COMPOUNDS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _COMPOUND_PUBLIC,
        "smiles": ColumnRole(role="molecule.smiles"),
        "connectivity_smiles": ColumnRole(role="molecule.smiles"),
        "inchi": ColumnRole(role="molecule.inchi"),
        "inchikey": ColumnRole(role="molecule.inchikey"),
        "xlogp": ColumnRole(
            role="property", unit="log10_partition_ratio", method="XLogP3"
        ),
        "tpsa": ColumnRole(role="property", unit="square_angstrom", method="Cactvs"),
        "complexity": ColumnRole(
            role="property", unit="dimensionless", method="Bertz_Hendrickson_Ihlenfeldt"
        ),
    },
    hashed=frozenset(COMPOUNDS_SCHEMA.names),
    id_prefix="pubchem.compound",
    tier="forward",
    inputs="observed",
    selected_by="cid",
)

_ANNOTATIONS_DECLARATION = RecordSetDeclaration(
    schema=ANNOTATIONS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _UNDATED_PUBLIC,
    },
    hashed=frozenset(ANNOTATIONS_SCHEMA.names),
    id_prefix="pubchem.annotation",
    tier="forward",
    inputs="observed",
    selected_by=None,
)

_ANNOTATION_LINKS_DECLARATION = RecordSetDeclaration(
    schema=ANNOTATION_COMPOUND_LINKS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _UNDATED_PUBLIC,
        "annotation_id": ColumnRole(role="ref", ref_to=ANNOTATIONS),
    },
    hashed=frozenset(ANNOTATION_COMPOUND_LINKS_SCHEMA.names),
    id_prefix="pubchem.annotation_compound_link",
    tier="forward",
    inputs="observed",
    selected_by=None,
)

_BIOACTIVITIES_DECLARATION = RecordSetDeclaration(
    schema=BIOACTIVITIES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _ASSAY_PUBLIC,
        "depositor_smiles": ColumnRole(role="molecule.smiles"),
    },
    hashed=frozenset(BIOACTIVITIES_SCHEMA.names),
    id_prefix="pubchem.bioactivity",
    tier="exact",
    inputs="observed",
    selected_by=None,
)

_BIOACTIVITY_COMPOUND_LINKS_DECLARATION = RecordSetDeclaration(
    schema=BIOACTIVITY_COMPOUND_LINKS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _ASSAY_PUBLIC,
        "bioactivity_id": ColumnRole(role="ref", ref_to=BIOACTIVITIES),
    },
    hashed=frozenset(BIOACTIVITY_COMPOUND_LINKS_SCHEMA.names),
    id_prefix="pubchem.bioactivity_compound_link",
    tier="forward",
    inputs="observed",
    selected_by=None,
)

_BIOACTIVITY_TARGET_LINKS_DECLARATION = RecordSetDeclaration(
    schema=BIOACTIVITY_TARGET_LINKS_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _ASSAY_PUBLIC,
    },
    hashed=frozenset(BIOACTIVITY_TARGET_LINKS_SCHEMA.names),
    id_prefix="pubchem.bioactivity_target_link",
    tier="forward",
    inputs="observed",
    selected_by=None,
)

_BIOACTIVITY_SUMMARIES_DECLARATION = RecordSetDeclaration(
    schema=BIOACTIVITY_SUMMARIES_SCHEMA,
    roles={
        "_id": ColumnRole(role="key"),
        "_public_on": _ASSAY_PUBLIC,
    },
    hashed=frozenset(BIOACTIVITY_SUMMARIES_SCHEMA.names),
    id_prefix="pubchem.bioactivity_summary",
    tier="dated",
    inputs="observed",
    selected_by=None,
)

RECORD_SET_DECLARATIONS: Final[Mapping[str, RecordSetDeclaration]] = MappingProxyType(
    {
        COMPOUNDS: _COMPOUNDS_DECLARATION,
        ANNOTATIONS: _ANNOTATIONS_DECLARATION,
        ANNOTATION_COMPOUND_LINKS: _ANNOTATION_LINKS_DECLARATION,
        BIOACTIVITIES: _BIOACTIVITIES_DECLARATION,
        BIOACTIVITY_COMPOUND_LINKS: _BIOACTIVITY_COMPOUND_LINKS_DECLARATION,
        BIOACTIVITY_TARGET_LINKS: _BIOACTIVITY_TARGET_LINKS_DECLARATION,
        BIOACTIVITY_SUMMARIES: _BIOACTIVITY_SUMMARIES_DECLARATION,
    }
)


def encode_id_part(text: str) -> str:
    """Percent-encode a heading or target accession for a lock-v1 `_id` segment.

    Args:
        text: Raw heading or accession string.

    Returns:
        ASCII string using only RFC 3986 unreserved characters and `%XX`.
    """
    return quote(text, safe="-._~")


def compounds_batch(
    rows: Sequence[CompoundRow], dates: Mapping[str, dt.date | None]
) -> pa.RecordBatch:
    """Build a `pubchem.compounds` Arrow batch."""
    public_on: list[dt.date | None] = []
    public_precision: list[str] = []
    for row in rows:
        created = dates.get(row.cid)
        public_on.append(created)
        public_precision.append("day" if created is not None else "unknown")
    columns = {
        "_id": [f"pubchem.compound:{r.cid}" for r in rows],
        "_public_on": public_on,
        "_public_precision": public_precision,
        "cid": [r.cid for r in rows],
        "molecular_formula": [r.molecular_formula for r in rows],
        "molecular_weight": [r.molecular_weight for r in rows],
        "smiles": [r.smiles for r in rows],
        "connectivity_smiles": [r.connectivity_smiles for r in rows],
        "inchi": [r.inchi for r in rows],
        "inchikey": [r.inchikey for r in rows],
        "exact_mass": [r.exact_mass for r in rows],
        "xlogp": [r.xlogp for r in rows],
        "tpsa": [r.tpsa for r in rows],
        "complexity": [r.complexity for r in rows],
        "charge": [r.charge for r in rows],
        "h_bond_donor_count": [r.h_bond_donor_count for r in rows],
        "h_bond_acceptor_count": [r.h_bond_acceptor_count for r in rows],
        "rotatable_bond_count": [r.rotatable_bond_count for r in rows],
        "heavy_atom_count": [r.heavy_atom_count for r in rows],
        "iupac_name": [r.iupac_name for r in rows],
        "monoisotopic_mass": [r.monoisotopic_mass for r in rows],
        "isotope_atom_count": [r.isotope_atom_count for r in rows],
        "defined_atom_stereo_count": [r.defined_atom_stereo_count for r in rows],
        "undefined_atom_stereo_count": [r.undefined_atom_stereo_count for r in rows],
        "defined_bond_stereo_count": [r.defined_bond_stereo_count for r in rows],
        "undefined_bond_stereo_count": [r.undefined_bond_stereo_count for r in rows],
        "covalent_unit_count": [r.covalent_unit_count for r in rows],
        "fingerprint_2d": [r.fingerprint_2d for r in rows],
    }
    return pa.RecordBatch.from_pydict(columns, schema=COMPOUNDS_SCHEMA)


def _annotation_id(raw: RawAnnotation) -> str:
    return (
        f"pubchem.annotation:{raw.anid}:{raw.heading_type}:"
        f"{encode_id_part(raw.heading)}"
    )


def annotations_batch(
    rows: Sequence[tuple[RawAnnotation, str | None]],
) -> pa.RecordBatch:
    """Build a `pubchem.annotations` Arrow batch."""
    count = len(rows)
    columns = {
        "_id": [_annotation_id(r) for r, _ in rows],
        "_public_on": [None] * count,
        "_public_precision": ["unknown"] * count,
        "anid": [r.anid for r, _ in rows],
        "heading": [r.heading for r, _ in rows],
        "heading_type": [r.heading_type for r, _ in rows],
        "source_name": [r.source_name for r, _ in rows],
        "source_dsn": [dsn for _, dsn in rows],
        "source_id": [r.source_id for r, _ in rows],
        "name": [r.name for r, _ in rows],
        "url": [r.url for r, _ in rows],
        "value_text": [r.value_text for r, _ in rows],
        "external_table_name": [r.external_table_name for r, _ in rows],
        "is_pointer": [r.is_pointer for r, _ in rows],
        "repaired": [r.repaired for r, _ in rows],
    }
    return pa.RecordBatch.from_pydict(columns, schema=ANNOTATIONS_SCHEMA)


def annotation_links_batch(
    rows: Sequence[tuple[RawAnnotation, str, str | None]],
) -> pa.RecordBatch:
    """Build a `pubchem.annotation_compound_links` Arrow batch."""
    count = len(rows)
    columns = {
        "_id": [
            f"pubchem.annotation_compound_link:{r.anid}:{r.heading_type}:"
            f"{encode_id_part(r.heading)}:{cid}"
            for r, cid, _ in rows
        ],
        "_public_on": [None] * count,
        "_public_precision": ["unknown"] * count,
        "annotation_id": [_annotation_id(r) for r, _, _ in rows],
        "anid": [r.anid for r, _, _ in rows],
        "heading": [r.heading for r, _, _ in rows],
        "heading_type": [r.heading_type for r, _, _ in rows],
        "cid": [cid for _, cid, _ in rows],
        "source_dsn": [dsn for _, _, dsn in rows],
    }
    return pa.RecordBatch.from_pydict(columns, schema=ANNOTATION_COMPOUND_LINKS_SCHEMA)


def _bioactivity_id(aid: str, version: int, revision: int, result_tag: int) -> str:
    return f"pubchem.bioactivity:{aid}:{version}.{revision}:{result_tag}"


def bioactivities_batch(
    rows: Sequence[BioactivityRow], summary: AssaySummary, dsn: str | None
) -> pa.RecordBatch:
    """Build a `pubchem.bioactivities` Arrow batch with assay experimental metadata."""
    count = len(rows)
    pub_date = summary.last_data_change
    precision = "day" if pub_date is not None else "unknown"
    columns = {
        "_id": [
            _bioactivity_id(r.aid, r.version, r.revision, r.result_tag) for r in rows
        ],
        "_public_on": [pub_date] * count,
        "_public_precision": [precision] * count,
        "aid": [r.aid for r in rows],
        "version": [r.version for r in rows],
        "revision": [r.revision for r in rows],
        "result_tag": [r.result_tag for r in rows],
        "sid": [r.sid for r in rows],
        "source_name": [summary.source_name] * count,
        "source_dsn": [dsn] * count,
        "assay_method": [summary.method] * count,
        "activity_outcome": [r.activity_outcome for r in rows],
        "activity_score": [r.activity_score for r in rows],
        "comment": [r.comment for r in rows],
        "result_values": [r.result_values for r in rows],
        "assay_name": [summary.name] * count,
        "assay_source_id": [summary.source_id] * count,
        "assay_description": [summary.description] * count,
        "assay_protocol": [summary.protocol] * count,
        "assay_comment": [summary.comment] * count,
        "depositor_smiles": [r.depositor_smiles for r in rows],
        "activity_url": [r.activity_url for r in rows],
        "result_metadata": [r.result_metadata for r in rows],
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITIES_SCHEMA)


def bioactivity_compound_links_batch(
    rows: Sequence[BioactivityCompoundLink], summary: AssaySummary, dsn: str | None
) -> pa.RecordBatch:
    """Build a `pubchem.bioactivity_compound_links` Arrow batch."""
    count = len(rows)
    pub_date = summary.last_data_change
    precision = "day" if pub_date is not None else "unknown"
    columns = {
        "_id": [
            f"pubchem.bioactivity_compound_link:{r.aid}:{r.version}.{r.revision}:"
            f"{r.result_tag}:{r.cid}"
            for r in rows
        ],
        "_public_on": [pub_date] * count,
        "_public_precision": [precision] * count,
        "bioactivity_id": [
            _bioactivity_id(r.aid, r.version, r.revision, r.result_tag) for r in rows
        ],
        "aid": [r.aid for r in rows],
        "version": [r.version for r in rows],
        "revision": [r.revision for r in rows],
        "result_tag": [r.result_tag for r in rows],
        "sid": [r.sid for r in rows],
        "cid": [r.cid for r in rows],
        "source_dsn": [dsn] * count,
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITY_COMPOUND_LINKS_SCHEMA)


def bioactivity_target_links_batch(
    aid: str,
    version: int,
    revision: int,
    summary: AssaySummary,
    dsn: str | None,
) -> pa.RecordBatch:
    """Build a `pubchem.bioactivity_target_links` Arrow batch."""
    targets = summary.targets
    count = len(targets)
    pub_date = summary.last_data_change
    precision = "day" if pub_date is not None else "unknown"
    columns = {
        "_id": [
            f"pubchem.bioactivity_target_link:{aid}:{version}.{revision}:"
            f"{encode_id_part(t.accession)}"
            for t in targets
        ],
        "_public_on": [pub_date] * count,
        "_public_precision": [precision] * count,
        "aid": [aid] * count,
        "version": [version] * count,
        "revision": [revision] * count,
        "target_accession": [t.accession for t in targets],
        "target_name": [t.name for t in targets],
        "source_dsn": [dsn] * count,
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITY_TARGET_LINKS_SCHEMA)


def bioactivity_summaries_batch(
    rows: Sequence[BioactivitySummaryRow],
    summaries: Mapping[str, AssaySummary],
    dsns: Mapping[str, str],
    *,
    known_dsns: frozenset[str] = frozenset(),
) -> pa.RecordBatch:
    """Build a `pubchem.bioactivity_summaries` Arrow batch with assay metadata."""
    public_on: list[dt.date | None] = []
    public_precision: list[str] = []
    source_names: list[str] = []
    source_dsns: list[str | None] = []
    assay_names: list[str | None] = []
    assay_source_ids: list[str | None] = []
    assay_methods: list[str | None] = []
    assay_descriptions: list[str | None] = []
    assay_protocols: list[str | None] = []
    assay_comments: list[str | None] = []
    for row in rows:
        summary = summaries.get(row.aid)
        pub_date = None if summary is None else summary.last_data_change
        public_on.append(pub_date)
        public_precision.append("day" if pub_date is not None else "unknown")
        src_name = "" if summary is None else summary.source_name
        source_names.append(src_name)
        dsn = annotation_dsn(src_name, dsns) if src_name else None
        if dsn is None and src_name in known_dsns:
            dsn = src_name
        source_dsns.append(dsn)
        assay_names.append(None if summary is None else summary.name)
        assay_source_ids.append(None if summary is None else summary.source_id)
        assay_methods.append(None if summary is None else summary.method)
        assay_descriptions.append(None if summary is None else summary.description)
        assay_protocols.append(None if summary is None else summary.protocol)
        assay_comments.append(None if summary is None else summary.comment)
    columns = {
        "_id": [
            f"pubchem.bioactivity_summary:{r.aid}:{r.sid}:{r.row_index}" for r in rows
        ],
        "_public_on": public_on,
        "_public_precision": public_precision,
        "aid": [r.aid for r in rows],
        "sid": [r.sid for r in rows],
        "cid": [r.cid for r in rows],
        "row_index": [r.row_index for r in rows],
        "source_name": source_names,
        "source_dsn": source_dsns,
        "activity_outcome": [r.activity_outcome for r in rows],
        "activity_name": [r.activity_name for r in rows],
        "activity_qualifier": [r.activity_qualifier for r in rows],
        "activity_value_um": [r.activity_value_um for r in rows],
        "target_accession": [r.target_accession for r in rows],
        "target_gene_id": [r.target_gene_id for r in rows],
        "tax_id": [r.tax_id for r in rows],
        "sid_group": [r.sid_group for r in rows],
        "activity_unit": [r.activity_unit for r in rows],
        "pmid": [r.pmid for r in rows],
        "assay_name": assay_names,
        "assay_source_id": assay_source_ids,
        "assay_method": assay_methods,
        "assay_description": assay_descriptions,
        "assay_protocol": assay_protocols,
        "assay_comment": assay_comments,
    }
    return pa.RecordBatch.from_pydict(columns, schema=BIOACTIVITY_SUMMARIES_SCHEMA)
